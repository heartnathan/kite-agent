"""Kite collaboration hub: multi-agent group chat, task assignment, collaboration across instances / with external agents.

Enabled only in server mode (database). Core concepts:

  Peer (connection)  another callable agent endpoint:
                   kite    another Kite instance deployed for the same project (/api/hub/v1, Bearer = its KITE_HUB_TOKEN)
                   a2a     any agent speaking the A2A protocol (JSON-RPC message/send)
                   openai  any OpenAI-compatible Chat Completions endpoint (a plain LLM member)
                   webhook any HTTP endpoint (POST JSON, returns {"reply": "..."})
  Room           a chat room with several members; speaking modes:
                   mention    mention-based: replies only when @named (a room with a single agent replies automatically)
                   roundrobin round robin: for each user message, every agent speaks in turn (seeing earlier replies)
                   parallel   parallel: all agents answer at the same time, independently
                   moderated  moderated: a moderator agent picks the next speaker until END or the limit
                 In every mode, an @name in an agent's reply makes that member speak next (bounded by max_turns).
  Member         local (a local agent), peer (an agent on a Peer), external (an external agent that joins with a member token,
                 reading / writing messages and claiming tasks over MCP or REST)
  Task           work assigned to a member / agent; supports dependencies (depends_on) and goal breakdown (a coordinator plans subtasks and merges the results).

External protocols (this instance can be called by others too):
  /api/hub/v1/*       Kite instance interconnect + REST for external agents
  /mcp/hub            MCP server (Streamable HTTP, JSON responses): any MCP-capable agent can join a room
  /a2a + /.well-known/agent-card.json   A2A protocol
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

import agent as agent_mod
import llm as llm_mod
import netguard
import tools as tools_mod
import wsfs
from runctl import RUNS, ApprovalGate, Cancelled, CancelToken, RunLog

# ---------------------------------------------------------------- settings


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


HUB_TOKEN = os.environ.get("KITE_HUB_TOKEN", "").strip()
HUB_NAME = os.environ.get("KITE_HUB_NAME", "").strip()
PUBLIC_URL = os.environ.get("KITE_PUBLIC_URL", "").strip().rstrip("/")
MAX_DEPTH = _env_int("KITE_HUB_MAX_DEPTH", 3)
CONTEXT_MSGS = _env_int("KITE_HUB_CONTEXT_MSGS", 30)
CONTEXT_CHARS = _env_int("KITE_HUB_CONTEXT_CHARS", 60000)
TASK_WORKERS = _env_int("KITE_HUB_TASK_WORKERS", 4)
DEFAULT_MAX_TURNS = _env_int("KITE_HUB_MAX_TURNS", 6)
JOB_TTL = 3600
PEER_HTTP_TIMEOUT = float(os.environ.get("KITE_HUB_PEER_TIMEOUT_SEC", "60") or 60)


def _env_secs(name, default):
    try:
        v = float(os.environ.get(name, "") or default)
    except ValueError:
        v = float(default)
    return v if v > 0 else None       # 0 / negative = no limit


# Overall limit for one outbound collaboration call (another Kite instance, A2A agent, OpenAI-compatible
# endpoint), including the time spent polling a long-running remote job. Also bounds how long an inbound
# blocking call (MCP hub_ask_agent, A2A message/send) waits for the local agent. 0 = no limit.
CALL_TIMEOUT = _env_secs("KITE_HUB_CALL_TIMEOUT_SEC", 1800)
# Permission mode when remote callers (other instances / A2A / MCP) call a local agent; nobody can approve in real time, so smart mode refuses high-risk actions
INBOUND_MODE = (os.environ.get("KITE_HUB_INBOUND_MODE", "smart").strip().lower() or "smart")
if INBOUND_MODE not in ("readonly", "smart", "root"):
    INBOUND_MODE = "smart"
# Root members: a local agent run by the hub (room member, task, hub_ask_agent, inbound call) whose own
# setting is "root" (member permission_mode or the agent's default) is capped at "smart" unless the admin
# sets KITE_HUB_ALLOW_ROOT=1. Root runs skip every approval, and in the hub nobody may be watching.
# KITE_HUB_INBOUND_MODE=root is itself an explicit admin choice and applies to inbound calls as before.
ALLOW_ROOT = os.environ.get("KITE_HUB_ALLOW_ROOT", "").strip().lower() in ("1", "true", "yes", "on")
# Local agents remote callers may use (ids or names, comma separated; empty = all)
EXPOSED_AGENTS = [x.strip() for x in (os.environ.get("KITE_HUB_AGENTS") or "").split(",") if x.strip()]
DEFAULT_AGENT = os.environ.get("KITE_HUB_DEFAULT_AGENT", "").strip() or "builtin"

ROOM_MODES = ("mention", "roundrobin", "parallel", "moderated")
PEER_KINDS = ("kite", "a2a", "openai", "webhook")
MEMBER_KINDS = ("local", "peer", "external")
TASK_STATUSES = ("pending", "running", "waiting", "done", "failed", "cancelled")
PASS_RE = re.compile(r"^\s*\[?\s*PASS\s*\]?\s*[。.]?\s*$", re.I)
# Mention everyone: @all / @everyone (primary); the Chinese aliases from older versions still work.
ALL_RE = re.compile(r"@(all|everyone|所有人|全體|大家)(?![\w])", re.I)
COLLAB_DIR = tools_mod.COLLAB_DIR    # room folders: /projects/collab/<room>·<id8> (legacy name migrated by tools.py)

SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_peers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, url TEXT NOT NULL,
    token TEXT DEFAULT '', config TEXT DEFAULT '{}', enabled INTEGER DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_rooms (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, topic TEXT DEFAULT '', mode TEXT DEFAULT 'mention',
    max_turns INTEGER DEFAULT 6, config TEXT DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_members (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT DEFAULT '',
    peer_id TEXT DEFAULT '', name TEXT NOT NULL, avatar TEXT DEFAULT '', role TEXT DEFAULT '',
    config TEXT DEFAULT '{}', token_hash TEXT DEFAULT '', position INTEGER DEFAULT 0, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_hub_members_room ON hub_members(room_id);
CREATE TABLE IF NOT EXISTS hub_messages (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, seq INTEGER NOT NULL, sender_id TEXT DEFAULT '',
    sender_name TEXT NOT NULL, sender_kind TEXT DEFAULT 'user', content TEXT NOT NULL,
    mentions TEXT DEFAULT '[]', task_id TEXT DEFAULT '', status TEXT DEFAULT 'ok', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_hub_messages_room ON hub_messages(room_id, seq);
CREATE TABLE IF NOT EXISTS hub_tasks (
    id TEXT PRIMARY KEY, room_id TEXT DEFAULT '', parent_id TEXT DEFAULT '', title TEXT NOT NULL,
    description TEXT DEFAULT '', assignee TEXT DEFAULT '', assignee_name TEXT DEFAULT '',
    status TEXT DEFAULT 'pending', result TEXT DEFAULT '', depends_on TEXT DEFAULT '[]',
    created_by TEXT DEFAULT '', run_id TEXT DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    max_mode TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_hub_tasks_room ON hub_tasks(room_id);
"""


_MODE_RANK = {"readonly": 0, "smart": 1, "root": 2}


def cap_mode(mode, cap):
    """Permission cap: returns the lower of mode and cap (empty cap = no limit). A callee can never have more permission than its caller."""
    mode = mode if mode in _MODE_RANK else "smart"
    if not cap or cap not in _MODE_RANK:
        return mode
    return mode if _MODE_RANK[mode] <= _MODE_RANK[cap] else cap


def hub_run_mode(mode, max_mode=None, root_opt_in: bool = False) -> tuple[str, bool]:
    """Permission mode for a local agent run started by the hub. Returns (mode, root_capped).
    Applies the caller's cap (max_mode), then caps "root" at "smart" unless KITE_HUB_ALLOW_ROOT=1
    or the caller explicitly opted in (KITE_HUB_INBOUND_MODE=root for inbound calls)."""
    mode = cap_mode(mode, max_mode)
    if mode == "root" and not (ALLOW_ROOT or root_opt_in):
        return "smart", True
    return mode, False


def hub_ip_check(hub=None):
    """IP-level check for hub outbound connections (peers, A2A, OpenAI-compatible members, webhooks).

    Uses the .ip_check attached to the hub's url_check (web.py's outbound_check: same rules as the URL check,
    so KITE_ALLOW_PRIVATE_URLS / server mode / KITE_PASSWORD still allow LAN and loopback peers).
    Without one, falls back to blocking only cloud metadata / link-local addresses."""
    ipc = getattr(getattr(hub, "url_check", None), "ip_check", None)
    if callable(ipc):
        return ipc
    return lambda ip: netguard.check_ip(ip, allow_private=True)


def hub_transport(hub=None, **kwargs):
    """httpx transport with the connection IP pinned and checked (see netguard.PinnedBackend)."""
    return netguard.pinned_transport(ip_check=hub_ip_check(hub), trust_env=True, **kwargs)   # trust_env: cert settings only


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _j(v, default):
    if isinstance(v, (dict, list)):
        return v
    try:
        out = json.loads(v or "")
        return out if isinstance(out, type(default)) else default
    except (TypeError, ValueError):
        return default


def hash_token(tok: str) -> str:
    return hashlib.sha256(("kite-hub:" + (tok or "")).encode()).hexdigest()


def mask(tok: str) -> str:
    tok = tok or ""
    return "" if not tok else ("••••" if len(tok) < 12 else tok[:4] + "…" + tok[-4:])


def _clip(text: str, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + f"… (truncated; original length {len(text)} chars)"


def extract_json(text: str):
    """Extract the first JSON array / object from model output (tolerates ```json fences and surrounding text)."""
    text = text or ""
    m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    cands = [m.group(1)] if m else []
    cands.append(text)
    for c in cands:
        for opener, closer in (("[", "]"), ("{", "}")):
            i, k = c.find(opener), c.rfind(closer)
            if i != -1 and k > i:
                try:
                    return json.loads(c[i:k + 1])
                except ValueError:
                    continue
    return None


class DenyGate:
    """When nobody can approve in real time (remote calls / background tasks): smart mode refuses high-risk actions outright."""

    def __init__(self, emit):
        self.emit = emit

    def is_remembered(self, category):
        return False

    def request(self, call_id, tool, arguments, reason, category, **extra):
        self.emit({"type": "notice", "level": "warn",
                   "text": f"Nobody can approve in real time during a collaboration task, so a high-risk operation was denied automatically: {tool} ({reason})"})
        return False

    def resolve(self, *a, **k):
        return False

    def pending(self):
        return []


class HubStore(agent_mod.Store):
    """Collaboration turn: messages are not persisted (room messages are stored separately); long-term memory and the database are shared."""

    def __init__(self, db, emit, url_check=None):
        super().__init__(emit)
        self.db = db
        self.url_check = url_check

    def list_memories(self):
        return self.db.list_memories()

    def search_memories(self, query, limit=10):
        import memsearch
        return memsearch.Retriever(self.db, self.url_check).search(query, limit)

    def search_config(self):
        return self.db.get_search_config()

    def save_memory(self, content, tags=""):
        import memsearch
        m = self.db.add_memory(content, tags)
        memsearch.Retriever(self.db, self.url_check).index_memory(m)
        self.emit({"type": "memory_saved", "memory": m})
        return m

    def delete_memory(self, mid):
        ok = self.db.delete_memory(mid)
        if ok:
            self.emit({"type": "memory_deleted", "id": mid})
        return ok


class HubError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- Hub


class Hub:
    def __init__(self, db, *, workspace, disabled, url_check, folder_skills=None,
                 file_url=None, version=""):
        self.db = db
        self.workspace = workspace
        self.disabled = dict(disabled or {})
        self.url_check = url_check
        self.folder_skills = folder_skills or []
        self.file_url = file_url
        self.version = version
        self.token = HUB_TOKEN
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._ver = 0
        self._seq_lock = threading.Lock()
        self._queues: dict[str, list] = {}       # room_id -> pending trigger messages
        self._workers: set[str] = set()          # rooms with a running worker
        self._room_cancel: dict[str, CancelToken] = {}
        self.activity: dict[str, dict] = {}      # room_id -> {member_id: {...}}
        self._task_cancel: dict[str, CancelToken] = {}
        self._task_sem = threading.Semaphore(max(1, TASK_WORKERS))
        self.jobs: dict[str, dict] = {}          # jobs where remote callers invoke a local agent
        self._peer_cards: dict[str, dict] = {}
        self._init_schema()
        self._recover()

    # ---------- basics ----------
    def _init_schema(self):
        for stmt in [s.strip() for s in SCHEMA.split(";") if s.strip()]:
            self.db.execute(stmt)
        try:      # upgrade old tables: the task's permission cap (its creator's permission; no escalation)
            self.db.execute("ALTER TABLE hub_tasks ADD COLUMN max_mode TEXT DEFAULT ''")
        except Exception:  # noqa: BLE001  column already exists
            pass

    def _recover(self):
        """After a restart: running tasks were interrupted, so mark them failed (retryable)."""
        self.db.execute("UPDATE hub_tasks SET status='failed', result=?, updated_at=? WHERE status='running'",
                        ("(the server restarted and the task was interrupted; you can retry it)", _now()))

    def bump(self):
        with self._cv:
            self._ver += 1
            self._cv.notify_all()

    @property
    def version_counter(self) -> int:
        return self._ver

    def wait_change(self, since: int, timeout: float) -> int:
        deadline = time.time() + max(0.0, timeout)
        with self._cv:
            while self._ver <= since:
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cv.wait(min(left, 5.0))
            return self._ver

    def public_name(self) -> str:
        return HUB_NAME or "Kite"

    # ---------- Peers ----------
    @staticmethod
    def _peer_row(r):
        r = dict(r)
        r["config"] = _j(r.get("config"), {})
        r["enabled"] = bool(r.get("enabled", 1))
        return r

    def public_peer(self, p):
        out = {k: v for k, v in p.items() if k != "token"}
        out["token_masked"] = mask(p.get("token"))
        out["has_token"] = bool(p.get("token"))
        card = self._peer_cards.get(p["id"])
        if card:
            out["card"] = card
        return out

    def list_peers(self):
        return [self._peer_row(r) for r in self.db.query("SELECT * FROM hub_peers ORDER BY created_at")]

    def get_peer(self, pid):
        rows = self.db.query("SELECT * FROM hub_peers WHERE id = ? OR name = ?", (pid, pid))
        return self._peer_row(rows[0]) if rows else None

    def save_peer(self, data: dict, pid: str | None = None):
        kind = str(data.get("kind") or (self.get_peer(pid) or {}).get("kind") or "kite").strip()
        if kind not in PEER_KINDS:
            raise HubError(f"Unsupported type: {kind} (available: {', '.join(PEER_KINDS)})")
        now = _now()
        if pid:
            cur = self.get_peer(pid)
            if not cur:
                raise HubError("Connection not found", 404)
            name = str(data.get("name") or cur["name"]).strip()[:64]
            url = str(data.get("url") or cur["url"]).strip()
            token = cur["token"]
            if data.get("clear_token"):
                token = ""
            elif data.get("token"):
                token = str(data["token"]).strip()
            cfg = {**cur["config"], **(data.get("config") or {})}
            enabled = cur["enabled"] if data.get("enabled") is None else bool(data["enabled"])
            self._check_url(url)
            self.db.execute("UPDATE hub_peers SET name=?, kind=?, url=?, token=?, config=?, enabled=?, updated_at=? "
                            "WHERE id=?", (name, kind, url, token, json.dumps(cfg, ensure_ascii=False),
                                           int(enabled), now, cur["id"]))
            self._peer_cards.pop(cur["id"], None)
            pid = cur["id"]
        else:
            name = str(data.get("name") or "").strip()[:64]
            url = str(data.get("url") or "").strip()
            if not name or not url:
                raise HubError("Name and URL are both required")
            if self.get_peer(name):
                raise HubError("Name already exists")
            self._check_url(url)
            pid = _id("peer")
            self.db.execute("INSERT INTO hub_peers (id, name, kind, url, token, config, enabled, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (pid, name, kind, url, str(data.get("token") or "").strip(),
                             json.dumps(data.get("config") or {}, ensure_ascii=False), 1, now, now))
        self.bump()
        return self.get_peer(pid)

    def delete_peer(self, pid):
        p = self.get_peer(pid)
        if not p:
            return False
        self.db.execute("DELETE FROM hub_peers WHERE id = ?", (p["id"],))
        self.db.execute("DELETE FROM hub_members WHERE peer_id = ?", (p["id"],))
        self.bump()
        return True

    def _check_url(self, url):
        if not re.match(r"^https?://", url or "", re.I):
            raise HubError("URL must start with http(s)://")
        if self.url_check:
            try:
                self.url_check(url)
            except Exception as exc:  # noqa: BLE001
                raise HubError(f"URL blocked: {exc}")

    def _client(self, timeout=None):
        # Pinned-IP transport (against DNS rebinding): the host is resolved once per connection, the resolved IP
        # is checked with the same rules as url_check, and that exact IP is dialed. Host header / TLS SNI stay the
        # original host name. Proxy env vars are ignored (trust_env=False), as before.
        return httpx.Client(timeout=httpx.Timeout(timeout or PEER_HTTP_TIMEOUT, connect=15.0),
                            follow_redirects=False, trust_env=False,
                            transport=hub_transport(self),
                            headers={"User-Agent": f"KiteHub/{self.version}"})

    def test_peer(self, pid) -> dict:
        p = self.get_peer(pid)
        if not p:
            raise HubError("Connection not found", 404)
        kind, url = p["kind"], p["url"].rstrip("/")
        self._check_url(url)
        try:
            with self._client(30) as c:
                if kind == "kite":
                    r = c.get(url + "/api/hub/v1/card", headers=self._peer_headers(p))
                    if r.status_code != 200:
                        raise HubError(f"HTTP {r.status_code}: {r.text[:200]}")
                    card = r.json()
                elif kind == "a2a":
                    card = self._a2a_card(c, p)
                elif kind == "openai":
                    models = llm_mod.list_models({"base_url": url, "api_key": p["token"]}, timeout=30,
                                                  ip_check=hub_ip_check(self))
                    card = {"name": p["name"], "models": models[:200],
                            "agents": [{"id": p["config"].get("model") or "", "name": p["config"].get("model") or "(no model set)"}]}
                else:
                    card = {"name": p["name"], "agents": [{"id": "", "name": p["name"]}]}
        except HubError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HubError(f"Connection failed: {exc}", 502)
        self._peer_cards[p["id"]] = card
        self.bump()
        return card

    def _peer_headers(self, p, depth: int = 0) -> dict:
        h = {"Content-Type": "application/json", "X-Kite-Hub-Depth": str(depth),
             "X-Kite-Hub-From": self.public_name()}
        if p.get("token"):
            h["Authorization"] = "Bearer " + p["token"]
        for k, v in (p["config"].get("headers") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and k.lower() not in ("host", "content-length"):
                h[k] = v
        return h

    def _a2a_card(self, c, p) -> dict:
        url = p["url"].rstrip("/")
        cands = [url] if url.endswith(".json") else [url + "/.well-known/agent-card.json",
                                                      url + "/.well-known/agent.json"]
        last = ""
        for u in cands:
            self._check_url(u)
            r = c.get(u, headers={k: v for k, v in self._peer_headers(p).items() if k == "Authorization"})
            if r.status_code == 200:
                try:
                    card = r.json()
                except ValueError:
                    last = "agent card is not JSON"
                    continue
                rpc = card.get("url") or url
                cfg = dict(p["config"])
                if cfg.get("rpc_url") != rpc:
                    cfg["rpc_url"] = rpc
                    self.db.execute("UPDATE hub_peers SET config=? WHERE id=?",
                                    (json.dumps(cfg, ensure_ascii=False), p["id"]))
                skills = card.get("skills") or []
                card["agents"] = [{"id": s.get("id", ""), "name": s.get("name") or s.get("id", ""),
                                   "description": s.get("description", "")} for s in skills] or \
                                 [{"id": "", "name": card.get("name") or p["name"]}]
                return card
            last = f"HTTP {r.status_code}"
        raise HubError(f"A2A agent card not found ({last})")

    # ---------- callable targets ----------
    def local_agents(self, exposed_only=False):
        out = []
        for a in self.db.list_agents():
            if exposed_only and not self.agent_exposed(a):
                continue
            out.append({"id": a["id"], "name": a["name"], "avatar": a.get("avatar") or "🤖",
                        "description": a.get("description") or ""})
        return out

    def agent_exposed(self, a) -> bool:
        return not EXPOSED_AGENTS or a["id"] in EXPOSED_AGENTS or a["name"] in EXPOSED_AGENTS

    def targets(self) -> dict:
        peers = []
        for p in self.list_peers():
            pp = self.public_peer(p)
            pp["agents"] = (self._peer_cards.get(p["id"]) or {}).get("agents") or []
            peers.append(pp)
        return {"local": self.local_agents(), "peers": peers}

    def resolve_target(self, spec: str, room_id: str = "") -> dict:
        """Resolve a "name", "agent@connection" or member id into a callable target."""
        spec = str(spec or "").strip().lstrip("@")
        if not spec:
            raise HubError("No target specified")
        if room_id:
            for m in self.members(room_id):
                if spec in (m["id"], m["name"]):
                    return {"kind": "member", "member": m, "name": m["name"]}
        a = self.db.find_agent(spec)
        if a:
            return {"kind": "local", "agent_ref": a["id"], "name": a["name"]}
        if "@" in spec:
            ag, _, pname = spec.rpartition("@")
            p = self.get_peer(pname)
            if p:
                return {"kind": "peer", "peer": p, "ref": ag, "name": f"{ag or p['name']}@{p['name']}"}
        p = self.get_peer(spec)
        if p:
            return {"kind": "peer", "peer": p, "ref": p["config"].get("agent") or "", "name": p["name"]}
        raise HubError(f"Target not found: {spec} (use a local agent name, a room member name, or agent@connection-name)", 404)

    # ---------- calling ----------
    def run_local(self, agent_ref: str, prompt: str, *, cancel: CancelToken | None = None,
                  extra_system: str = "", permission_mode: str | None = None,
                  interactive: bool = False, depth: int = 0, room_id: str = "",
                  member_id: str = "", on_run=None, no_tools: bool = False,
                  model: str = "", provider_id: str = "", max_mode: str | None = None,
                  root_opt_in: bool = False) -> dict:
        a = self.db.find_agent(agent_ref or "builtin")
        if not a:
            return {"ok": False, "content": f"Local agent not found: {agent_ref}", "status": "error"}
        a = dict(a)
        if extra_system:
            a["system_prompt"] = (a.get("system_prompt") or "").rstrip() + "\n\n" + extra_system.strip()
        if no_tools:
            a["enabled_tools"] = []
            a["max_iterations"] = 1
        provider, mdl = agent_mod.resolve_default(self.db)
        if provider_id:
            provider = self.db.get_provider(provider_id) or provider
        if model:
            mdl = model
        cancel = cancel or CancelToken()
        mode, root_capped = hub_run_mode(permission_mode or a.get("default_permission_mode") or "smart",
                                         max_mode, root_opt_in)
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        log = RunLog(run_id, None)
        log.append({"type": "run_started", "run_id": run_id, "hub": True, "agent": a["name"],
                    "model": mdl or "", "permission_mode": mode, "room_id": room_id})
        if root_capped:
            log.append({"type": "notice", "level": "warn", "run_id": run_id,
                        "text": "Root permission is capped at smart for hub runs (set KITE_HUB_ALLOW_ROOT=1 to allow)"})
        if mode == "smart":
            gate = ApprovalGate(run_id, log.append, cancel) if interactive else DenyGate(log.append)
        else:
            gate = None
        RUNS.add(run_id, cancel, gate if isinstance(gate, ApprovalGate) else None, log)
        RUNS.start_reaper()
        if on_run:
            try:
                on_run(run_id)
            except Exception:  # noqa: BLE001
                pass
        cwd = self.room_dir(room_id) if room_id else ""
        try:
            skills = {s["name"]: s for s in self.folder_skills}
            for s in self.db.list_skills():
                skills[s["name"]] = s
            res = agent_mod.run_agent(
                provider=provider, model=mdl, agent=a, history=[], user_message=prompt,
                store=HubStore(self.db, log.append, self.url_check), emit=log.append, cancel=cancel,
                skills=list(skills.values()), mcp_servers=[] if no_tools else self.db.list_mcp(),
                workspace=self.workspace, disabled=self.disabled, find_agent=self.db.find_agent,
                file_url=self.file_url, url_check=self.url_check, permission_mode=mode,
                approval_gate=gate, workspace_cwd=cwd,
                hub_ctx={"hub": self, "room_id": room_id, "member_id": member_id, "depth": depth})
        except Cancelled:
            res = {"ok": False, "content": "(stopped)", "status": "cancelled"}
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "content": f"Internal error: {exc}", "status": "error"}
        finally:
            RUNS.remove(run_id)
            log.append({"type": "stream_end", "run_id": run_id})
            log.finish()
        res["run_id"] = run_id
        if cancel.is_set():
            res["status"] = "cancelled"
            res["ok"] = False
        return res

    def call_peer(self, p: dict, ref: str, prompt: str, *, instructions: str = "",
                  cancel: CancelToken | None = None, depth: int = 0, sender: str = "",
                  room_name: str = "") -> dict:
        if not p.get("enabled", True):
            return {"ok": False, "content": f"Connection \"{p['name']}\" is disabled", "status": "error"}
        if depth + 1 > MAX_DEPTH:
            return {"ok": False, "content": f"Collaboration call depth limit reached ({MAX_DEPTH})", "status": "error"}
        cancel = cancel or CancelToken()
        try:
            self._check_url(p["url"])
            kind = p["kind"]
            if kind == "kite":
                return self._call_kite(p, ref, prompt, instructions, cancel, depth, sender, room_name)
            if kind == "a2a":
                return self._call_a2a(p, ref, prompt, instructions, cancel, depth)
            if kind == "openai":
                return self._call_openai(p, ref, prompt, instructions, cancel)
            return self._call_webhook(p, ref, prompt, instructions, depth, sender, room_name)
        except Cancelled:
            return {"ok": False, "content": "(stopped)", "status": "cancelled"}
        except HubError as exc:
            return {"ok": False, "content": str(exc), "status": "error"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "content": f"Calling \"{p['name']}\" failed: {exc}", "status": "error"}

    @staticmethod
    def _deadline():
        return (time.time() + CALL_TIMEOUT) if CALL_TIMEOUT else None

    @staticmethod
    def _timed_out(deadline) -> bool:
        return deadline is not None and time.time() >= deadline

    def _call_kite(self, p, ref, prompt, instructions, cancel, depth, sender, room_name):
        base = p["url"].rstrip("/")
        h = self._peer_headers(p, depth + 1)
        deadline = self._deadline()
        with self._client() as c:
            r = c.post(base + "/api/hub/v1/invoke?wait=20", headers=h,
                       json={"agent": ref or "", "message": prompt, "instructions": instructions,
                             "sender": sender, "room": room_name, "depth": depth + 1})
            if r.status_code != 200:
                raise HubError(f"\"{p['name']}\" responded HTTP {r.status_code}: {r.text[:300]}")
            job = r.json()
            jid = job.get("job_id")
            while job.get("status") in ("queued", "running"):
                if cancel.is_set() or self._timed_out(deadline):
                    try:
                        c.post(f"{base}/api/hub/v1/jobs/{jid}/cancel", headers=h)
                    except httpx.HTTPError:
                        pass
                    if cancel.is_set():
                        raise Cancelled()
                    raise HubError(f"\"{p['name']}\" did not finish within {CALL_TIMEOUT:g}s "
                                   "(KITE_HUB_CALL_TIMEOUT_SEC); the remote job was cancelled")
                try:
                    r = c.get(f"{base}/api/hub/v1/jobs/{jid}?wait=20", headers=h)
                except httpx.TimeoutException:
                    continue
                if r.status_code != 200:
                    raise HubError(f"Failed to query job on \"{p['name']}\": HTTP {r.status_code}")
                job = r.json()
        ok = job.get("status") == "done"
        return {"ok": ok, "content": job.get("reply") or job.get("error") or "", "status": "ok" if ok else "error",
                "agent": job.get("agent", "")}

    def _call_openai(self, p, ref, prompt, instructions, cancel):
        model = ref or p["config"].get("model") or ""
        if not model:
            raise HubError(f"Connection \"{p['name']}\" has no model set")
        msgs = []
        sysmsg = "\n\n".join(x for x in (p["config"].get("system_prompt") or "", instructions) if x)
        if sysmsg:
            msgs.append({"role": "system", "content": sysmsg})
        msgs.append({"role": "user", "content": prompt})
        text = ""
        call = CancelToken(cancel)          # cancelled with the caller, or by the timer below
        timer = threading.Timer(CALL_TIMEOUT, call.cancel) if CALL_TIMEOUT else None
        if timer:
            timer.daemon = True
            timer.start()
        try:
            for ev in llm_mod.chat_stream({"base_url": p["url"], "api_key": p["token"]}, model, msgs,
                                          temperature=p["config"].get("temperature"), cancel=call,
                                          ip_check=hub_ip_check(self)):   # pinned IP (DNS rebinding)
                if ev["type"] == "delta":
                    text += ev["content"]
                if call.is_set():
                    raise Cancelled()
        except Cancelled:
            if cancel.is_set():
                raise
            raise HubError(f"\"{p['name']}\" did not answer within {CALL_TIMEOUT:g}s (KITE_HUB_CALL_TIMEOUT_SEC)")
        finally:
            if timer:
                timer.cancel()
        return {"ok": True, "content": text, "status": "ok"}

    def _call_webhook(self, p, ref, prompt, instructions, depth, sender, room_name):
        with self._client() as c:
            r = c.post(p["url"], headers=self._peer_headers(p, depth + 1),
                       json={"agent": ref, "message": prompt, "instructions": instructions,
                             "sender": sender, "room": room_name, "depth": depth + 1})
        if r.status_code >= 400:
            raise HubError(f"Webhook responded HTTP {r.status_code}: {r.text[:300]}")
        try:
            data = r.json()
        except ValueError:
            return {"ok": True, "content": r.text, "status": "ok"}
        if isinstance(data, dict):
            for k in ("reply", "content", "text", "output", "message"):
                if isinstance(data.get(k), str):
                    return {"ok": True, "content": data[k], "status": "ok"}
        return {"ok": True, "content": json.dumps(data, ensure_ascii=False), "status": "ok"}

    @staticmethod
    def a2a_text(obj) -> str:
        """Extract the text from an A2A Message / Task."""
        if not isinstance(obj, dict):
            return ""

        def parts_text(parts):
            out = []
            for pt in parts or []:
                if not isinstance(pt, dict):
                    continue
                if pt.get("kind", pt.get("type")) in ("text", None) and isinstance(pt.get("text"), str):
                    out.append(pt["text"])
                elif pt.get("kind") == "data" and pt.get("data") is not None:
                    out.append(json.dumps(pt["data"], ensure_ascii=False))
            return "\n".join(out)

        if obj.get("kind") == "message" or "parts" in obj:
            return parts_text(obj.get("parts"))
        texts = [parts_text(a.get("parts")) for a in obj.get("artifacts") or [] if isinstance(a, dict)]
        texts = [t for t in texts if t]
        if texts:
            return "\n\n".join(texts)
        st = (obj.get("status") or {}).get("message")
        return parts_text((st or {}).get("parts")) if isinstance(st, dict) else ""

    def _call_a2a(self, p, ref, prompt, instructions, cancel, depth):
        rpc = p["config"].get("rpc_url")
        with self._client() as c:
            if not rpc:
                rpc = self._a2a_card(c, p).get("url") or p["url"]
            self._check_url(rpc)
            h = self._peer_headers(p, depth + 1)
            text = (instructions + "\n\n" + prompt) if instructions else prompt
            msg = {"role": "user", "kind": "message", "messageId": uuid.uuid4().hex,
                   "parts": [{"kind": "text", "text": text}]}
            if ref:
                msg["metadata"] = {"skill": ref, "agent": ref}
            body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
                    "params": {"message": msg, "configuration": {"blocking": True,
                                                                  "acceptedOutputModes": ["text/plain", "text"]}}}
            deadline = self._deadline()
            r = c.post(rpc, headers=h, json=body, timeout=httpx.Timeout(CALL_TIMEOUT, connect=15.0))
            data = r.json()
            if data.get("error"):
                raise HubError(f"A2A error: {data['error'].get('message')}")
            res = data.get("result") or {}
            while res.get("kind") == "task" and (res.get("status") or {}).get("state") in (
                    "submitted", "working", "unknown"):
                if cancel.wait(2.0) or self._timed_out(deadline):
                    try:
                        c.post(rpc, headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tasks/cancel",
                                                     "params": {"id": res.get("id")}})
                    except httpx.HTTPError:
                        pass
                    if cancel.is_set():
                        raise Cancelled()
                    raise HubError(f"A2A task on \"{p['name']}\" did not finish within {CALL_TIMEOUT:g}s "
                                   "(KITE_HUB_CALL_TIMEOUT_SEC); it was cancelled")
                r = c.post(rpc, headers=h, json={"jsonrpc": "2.0", "id": uuid.uuid4().hex,
                                                 "method": "tasks/get", "params": {"id": res.get("id")}})
                res = r.json().get("result") or res
            state = (res.get("status") or {}).get("state", "completed") if res.get("kind") == "task" else "completed"
            text = self.a2a_text(res)
            ok = state in ("completed", "input-required")
            return {"ok": ok, "content": text or f"(A2A task state: {state})", "status": "ok" if ok else "error"}

    def invoke(self, target: dict, prompt: str, *, cancel=None, depth=0, room_id="",
               interactive=False, on_run=None, sender="", extra_role="", max_mode=None) -> dict:
        """Call a resolved target (the result of resolve_target)."""
        if depth > MAX_DEPTH:
            return {"ok": False, "content": f"Collaboration call depth limit reached ({MAX_DEPTH})", "status": "error"}
        kind = target["kind"]
        if kind == "member":
            m = target["member"]
            role = "\n\n".join(x for x in (m.get("role") or "", extra_role) if x)
            cfg = m.get("config") or {}
            if m["kind"] == "local":
                return self.run_local(m["ref"], prompt, cancel=cancel, extra_system=self._role_block(m, role),
                                      permission_mode=cfg.get("permission_mode") or None,
                                      interactive=interactive, depth=depth, room_id=m["room_id"],
                                      member_id=m["id"], on_run=on_run, model=cfg.get("model") or "",
                                      provider_id=cfg.get("provider_id") or "", max_mode=max_mode)
            if m["kind"] == "peer":
                p = self.get_peer(m["peer_id"])
                if not p:
                    return {"ok": False, "content": "This member's connection has been deleted", "status": "error"}
                room = self.get_room(m["room_id"]) or {}
                return self.call_peer(p, m["ref"], prompt, instructions=self._role_block(m, role),
                                      cancel=cancel, depth=depth, sender=sender, room_name=room.get("name", ""))
            return {"ok": False, "content": f"{m['name']} is an external member and must reply on its own via MCP / REST",
                    "status": "external"}
        if kind == "local":
            return self.run_local(target["agent_ref"], prompt, cancel=cancel, extra_system=extra_role,
                                  interactive=interactive, depth=depth, room_id=room_id, on_run=on_run,
                                  max_mode=max_mode)
        return self.call_peer(target["peer"], target.get("ref", ""), prompt, instructions=extra_role,
                              cancel=cancel, depth=depth, sender=sender)

    @staticmethod
    def _role_block(m, role) -> str:
        return f"## Your role in the collaboration room\nYour name is \"{m['name']}\"." + (f"\n{role}" if role else "")

    # ---------- Rooms ----------
    @staticmethod
    def _room_row(r):
        r = dict(r)
        r["config"] = _j(r.get("config"), {})
        return r

    def list_rooms(self):
        rooms = [self._room_row(r) for r in self.db.query("SELECT * FROM hub_rooms ORDER BY updated_at DESC")]
        counts = {r["room_id"]: r["n"] for r in self.db.query(
            "SELECT room_id, COUNT(*) AS n FROM hub_members GROUP BY room_id")}
        for r in rooms:
            r["member_count"] = counts.get(r["id"], 0)
            r["busy"] = r["id"] in self._workers
        return rooms

    def get_room(self, rid):
        rows = self.db.query("SELECT * FROM hub_rooms WHERE id = ?", (rid,))
        return self._room_row(rows[0]) if rows else None

    def find_room(self, ref):
        r = self.get_room(ref)
        if r:
            return r
        rows = self.db.query("SELECT * FROM hub_rooms WHERE name = ? ORDER BY created_at LIMIT 1", (ref,))
        return self._room_row(rows[0]) if rows else None

    def save_room(self, data: dict, rid: str | None = None):
        now = _now()
        mode = data.get("mode")
        if mode is not None and mode not in ROOM_MODES:
            raise HubError(f"Speaking mode must be one of: {', '.join(ROOM_MODES)}")
        mt = data.get("max_turns")
        if mt is not None:
            mt = max(1, min(int(mt), 50))
        if rid:
            cur = self.get_room(rid)
            if not cur:
                raise HubError("Room not found", 404)
            cfg = {**cur["config"], **(data.get("config") or {})}
            self.db.execute("UPDATE hub_rooms SET name=?, topic=?, mode=?, max_turns=?, config=?, updated_at=? WHERE id=?",
                            (str(data.get("name") or cur["name"])[:80],
                             cur["topic"] if data.get("topic") is None else str(data["topic"])[:4000],
                             mode or cur["mode"], mt or cur["max_turns"],
                             json.dumps(cfg, ensure_ascii=False), now, rid))
        else:
            name = str(data.get("name") or "").strip()[:80]
            if not name:
                raise HubError("Room name is required")
            rid = _id("room")
            self.db.execute("INSERT INTO hub_rooms (id, name, topic, mode, max_turns, config, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (rid, name, str(data.get("topic") or "")[:4000], mode or "mention",
                             mt or DEFAULT_MAX_TURNS, json.dumps(data.get("config") or {}, ensure_ascii=False),
                             now, now))
            for a in data.get("agents") or []:
                try:
                    self.add_member(rid, {"kind": "local", "ref": a})
                except HubError:
                    pass
        self.bump()
        return self.get_room(rid)

    def delete_room(self, rid):
        self.stop_room(rid)
        for t in ("hub_members", "hub_messages"):
            self.db.execute(f"DELETE FROM {t} WHERE room_id = ?", (rid,))
        self.db.execute("DELETE FROM hub_tasks WHERE room_id = ?", (rid,))
        n = self.db.execute("DELETE FROM hub_rooms WHERE id = ?", (rid,))
        self.bump()
        return bool(n)

    def room_dir(self, rid) -> str:
        room = self.get_room(rid)
        if not room or not self.workspace:
            return ""
        name = tools_mod.clean_folder_name(room["name"], "room")
        tools_mod.ensure_workspace(self.workspace)
        rel = tools_mod.canonical_rel(self.workspace, f"{tools_mod.PROJ_DIR}/{COLLAB_DIR}/{name}·{rid[-8:]}")
        try:
            wsfs.fs_for(self.workspace).makedirs(os.path.join(self.workspace, rel), exist_ok=True)
        except OSError:
            return ""
        return rel

    # ---------- Members ----------
    @staticmethod
    def _member_row(r):
        r = dict(r)
        r["config"] = _j(r.get("config"), {})
        r["has_token"] = bool(r.pop("token_hash", ""))
        return r

    def members(self, rid):
        return [self._member_row(r) for r in self.db.query(
            "SELECT * FROM hub_members WHERE room_id = ? ORDER BY position, created_at", (rid,))]

    def get_member(self, mid):
        rows = self.db.query("SELECT * FROM hub_members WHERE id = ?", (mid,))
        return self._member_row(rows[0]) if rows else None

    def member_by_token(self, tok: str):
        if not tok:
            return None
        rows = self.db.query("SELECT * FROM hub_members WHERE token_hash = ?", (hash_token(tok),))
        return self._member_row(rows[0]) if rows else None

    def add_member(self, rid, data: dict) -> dict:
        room = self.get_room(rid)
        if not room:
            raise HubError("Room not found", 404)
        kind = str(data.get("kind") or "local")
        if kind not in MEMBER_KINDS:
            raise HubError(f"Member type must be one of: {', '.join(MEMBER_KINDS)}")
        ref, peer_id = str(data.get("ref") or "").strip(), ""
        name, avatar = str(data.get("name") or "").strip()[:48], str(data.get("avatar") or "")[:8]
        if kind == "local":
            a = self.db.find_agent(ref or "builtin")
            if not a:
                raise HubError(f"Local agent not found: {ref}", 404)
            ref, name, avatar = a["id"], name or a["name"], avatar or a.get("avatar") or "🤖"
        elif kind == "peer":
            p = self.get_peer(str(data.get("peer_id") or ""))
            if not p:
                raise HubError("Please choose a connection", 404)
            peer_id = p["id"]
            label = ref or p["config"].get("model") or ""
            for ag in (self._peer_cards.get(p["id"]) or {}).get("agents") or []:
                if ref and ref in (ag.get("id"), ag.get("name")):
                    label = ag.get("name") or ref
            name = name or (f"{label}@{p['name']}" if label else p["name"])
            avatar = avatar or {"kite": "🪁", "a2a": "🛰️", "openai": "🧠", "webhook": "🔗"}.get(p["kind"], "🤝")
        else:
            if not name:
                raise HubError("External members need a name")
            avatar = avatar or "🧩"
        name = re.sub(r"[\s@]+", "_", name).strip("_") or "member"
        existing = {m["name"] for m in self.members(rid)}
        base, n = name, 2
        while name in existing:
            name = f"{base}{n}"
            n += 1
        mid = _id("mem")
        token = ""
        token_hash = ""
        if kind == "external":
            token = "kmt_" + secrets.token_urlsafe(24)
            token_hash = hash_token(token)
        pos = len(existing)
        self.db.execute("INSERT INTO hub_members (id, room_id, kind, ref, peer_id, name, avatar, role, config, "
                        "token_hash, position, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (mid, rid, kind, ref, peer_id, name, avatar, str(data.get("role") or "")[:4000],
                         json.dumps(data.get("config") or {}, ensure_ascii=False), token_hash, pos, _now()))
        self.bump()
        out = self.get_member(mid)
        if token:
            out["token"] = token
        return out

    def update_member(self, mid, data: dict):
        m = self.get_member(mid)
        if not m:
            raise HubError("Member not found", 404)
        cfg = {**m["config"], **(data.get("config") or {})}
        name = m["name"]
        if data.get("name"):
            name = re.sub(r"[\s@]+", "_", str(data["name"]).strip())[:48] or name
            if name != m["name"] and name in {x["name"] for x in self.members(m["room_id"])}:
                raise HubError("Duplicate name")
        self.db.execute("UPDATE hub_members SET name=?, avatar=?, role=?, config=?, position=? WHERE id=?",
                        (name, str(data.get("avatar") or m["avatar"])[:8],
                         m["role"] if data.get("role") is None else str(data["role"])[:4000],
                         json.dumps(cfg, ensure_ascii=False),
                         int(data["position"]) if data.get("position") is not None else m["position"], mid))
        self.bump()
        return self.get_member(mid)

    def regenerate_token(self, mid) -> str:
        m = self.get_member(mid)
        if not m or m["kind"] != "external":
            raise HubError("Only external members have a token", 400)
        token = "kmt_" + secrets.token_urlsafe(24)
        self.db.execute("UPDATE hub_members SET token_hash=? WHERE id=?", (hash_token(token), mid))
        return token

    def remove_member(self, mid):
        n = self.db.execute("DELETE FROM hub_members WHERE id = ?", (mid,))
        self.bump()
        return bool(n)

    @staticmethod
    def invokable(m) -> bool:
        return m["kind"] in ("local", "peer")

    # ---------- Messages ----------
    @staticmethod
    def _msg_row(r):
        r = dict(r)
        r["mentions"] = _j(r.get("mentions"), [])
        return r

    def messages(self, rid, after: int = 0, limit: int = 200):
        rows = self.db.query("SELECT * FROM hub_messages WHERE room_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                             (rid, int(after or 0), max(1, min(int(limit), 1000))))
        return [self._msg_row(r) for r in rows]

    def recent(self, rid, n: int):
        rows = self.db.query("SELECT * FROM hub_messages WHERE room_id = ? ORDER BY seq DESC LIMIT ?", (rid, n))
        return [self._msg_row(r) for r in reversed(rows)]

    def parse_mentions(self, text: str, members: list[dict], exclude: str = "") -> list[str]:
        text = text or ""
        if ALL_RE.search(text):
            return [m["id"] for m in members if m["id"] != exclude]
        found, rest = [], text
        for m in sorted(members, key=lambda x: -len(x["name"])):
            tag = "@" + m["name"]
            if tag in rest:
                rest = rest.replace(tag, " ")
                if m["id"] != exclude:
                    found.append(m["id"])
        order = {m["id"]: i for i, m in enumerate(members)}
        return sorted(found, key=lambda x: order.get(x, 0))

    def post_message(self, rid, content: str, *, sender_id="", sender_name="User", sender_kind="user",
                     task_id="", status="ok", trigger=True, max_mode: str | None = None) -> dict:
        room = self.get_room(rid)
        if not room:
            raise HubError("Room not found", 404)
        content = str(content or "").strip()
        if not content:
            raise HubError("Message cannot be empty")
        content = _clip(content, 100000)
        mem = self.members(rid)
        mentions = self.parse_mentions(content, mem, exclude=sender_id)
        with self._seq_lock:
            rows = self.db.query("SELECT MAX(seq) AS s FROM hub_messages WHERE room_id = ?", (rid,))
            seq = int((rows[0]["s"] if rows else 0) or 0) + 1
            mid = _id("msg")
            self.db.execute("INSERT INTO hub_messages (id, room_id, seq, sender_id, sender_name, sender_kind, content, "
                            "mentions, task_id, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (mid, rid, seq, sender_id, sender_name[:64], sender_kind, content,
                             json.dumps(mentions), task_id, status, _now()))
        self.db.execute("UPDATE hub_rooms SET updated_at=? WHERE id=?", (_now(), rid))
        msg = {"id": mid, "room_id": rid, "seq": seq, "sender_id": sender_id, "sender_name": sender_name,
               "sender_kind": sender_kind, "content": content, "mentions": mentions, "task_id": task_id,
               "status": status}
        self.bump()
        self._notify_external(room, msg, mem)
        if trigger and status == "ok":
            # chains triggered externally (member token / instance token) are capped at KITE_HUB_INBOUND_MODE; chains from an agent at its own permission
            cap = max_mode or (INBOUND_MODE if sender_kind == "external" else None)
            self._enqueue(rid, {**msg, "max_mode": cap} if cap else msg)
        return msg

    def clear_messages(self, rid):
        self.db.execute("DELETE FROM hub_messages WHERE room_id = ?", (rid,))
        self.bump()

    def _notify_external(self, room, msg, mem):
        """When an external member is mentioned and has a notify_url, notify it by webhook (without waiting for a reply)."""
        for m in mem:
            url = (m.get("config") or {}).get("notify_url")
            if m["kind"] != "external" or not url or m["id"] == msg["sender_id"] or m["id"] not in msg["mentions"]:
                continue

            def go(u=url, mm=m):
                try:
                    self._check_url(u)
                    with self._client(15) as c:
                        c.post(u, json={"event": "mention", "room": {"id": room["id"], "name": room["name"]},
                                        "member": {"id": mm["id"], "name": mm["name"]}, "message": msg})
                except Exception:  # noqa: BLE001
                    pass
            threading.Thread(target=go, daemon=True).start()

    # ---------- room collaboration (speaker scheduling) ----------
    def _enqueue(self, rid, msg):
        with self._lock:
            self._queues.setdefault(rid, []).append(msg)
            if rid in self._workers:
                return
            self._workers.add(rid)
            self._room_cancel[rid] = CancelToken()
        threading.Thread(target=self._room_worker, args=(rid,), daemon=True, name=f"hub-{rid}").start()

    def stop_room(self, rid) -> bool:
        with self._lock:
            self._queues.pop(rid, None)
            tok = self._room_cancel.get(rid)
        if tok:
            tok.cancel()
        self.bump()
        return tok is not None

    def _room_worker(self, rid):
        try:
            while True:
                with self._lock:
                    q = self._queues.get(rid) or []
                    if not q:
                        self._workers.discard(rid)
                        self._room_cancel.pop(rid, None)
                        break
                    msg = q.pop(0)
                    cancel = self._room_cancel.get(rid)
                    if cancel is None or cancel.is_set():
                        cancel = CancelToken()
                        self._room_cancel[rid] = cancel
                try:
                    self._process(rid, msg, cancel)
                except Exception as exc:  # noqa: BLE001
                    try:
                        self.post_message(rid, f"⚠️ Collaboration scheduling error: {exc}", sender_name="System",
                                          sender_kind="system", status="error", trigger=False)
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            with self._lock:
                self._workers.discard(rid)
            self.bump()

    def _select(self, room, msg, members) -> list[dict]:
        agents = [m for m in members if self.invokable(m)]
        by_id = {m["id"]: m for m in members}
        if msg["mentions"]:
            return [by_id[i] for i in msg["mentions"] if i in by_id and self.invokable(by_id[i])]
        if msg["sender_kind"] not in ("user", "external"):
            return []          # the agent mentioned nobody → this discussion chain ends
        mode = room["mode"]
        if mode in ("roundrobin", "parallel"):
            return [m for m in agents if m["id"] != msg["sender_id"]]
        if mode == "mention" and len(agents) == 1 and agents[0]["id"] != msg["sender_id"]:
            return agents
        return []

    def _process(self, rid, trigger, cancel: CancelToken):
        room = self.get_room(rid)
        if not room:
            return
        budget = int(room.get("max_turns") or DEFAULT_MAX_TURNS)
        cap = trigger.get("max_mode")      # permission cap of the whole chain
        pending = [trigger]
        spoken = 0
        while pending and spoken < budget and not cancel.is_set():
            msg = pending.pop(0)
            members = self.members(rid)
            responders = self._select(room, msg, members)
            if room["mode"] == "moderated" and not msg["mentions"]:
                responders = []
                nxt = self._moderate(room, members, cancel)
                if nxt:
                    responders = [nxt]
            if not responders:
                continue
            responders = responders[:max(1, budget - spoken)]
            if room["mode"] == "parallel" and msg["sender_kind"] in ("user", "external") and len(responders) > 1:
                with ThreadPoolExecutor(max_workers=min(8, len(responders))) as pool:
                    results = list(pool.map(lambda m: self._turn(room, m, msg, cancel, cap), responders))
            else:
                results = []
                for m in responders:
                    if cancel.is_set() or spoken + len(results) >= budget:
                        break
                    results.append(self._turn(room, m, msg, cancel, cap))
            for reply in results:
                if reply is None:
                    continue
                spoken += 1
                if reply["mentions"] or room["mode"] == "moderated":
                    pending.append(reply)
        if spoken >= budget and not cancel.is_set() and (pending or room["mode"] == "moderated"):
            self.post_message(rid, f"(This round reached its limit of {budget} replies and paused. Send another message to continue.)",
                              sender_name="System", sender_kind="system", trigger=False)

    def _moderate(self, room, members, cancel) -> dict | None:
        agents = [m for m in members if self.invokable(m)]
        if not agents:
            return None
        mod_id = room["config"].get("moderator_id")
        mod = next((m for m in members if m["id"] == mod_id), None) or next(
            (m for m in agents if m["kind"] == "local"), None)
        if not mod or mod["kind"] != "local":
            return agents[0]
        names = [m["name"] for m in agents]
        prompt = (self.transcript(room, members, mod, None) +
                  "\n\nYou are the moderator of this room. Based on the discussion so far, decide which member should speak next to move the discussion toward the topic. "
                  "If the discussion has reached a conclusion, or should wait for the user's reply, answer END.\n"
                  f"Members to choose from: {', '.join(names)}\nAnswer with exactly one member name or END, and nothing else.")
        res = self.run_local(mod["ref"], prompt, cancel=cancel, no_tools=True, room_id=room["id"],
                             max_mode="readonly")
        ans = (res.get("content") or "").strip().strip("@「」\"'` ")
        if not res.get("ok") or ans.upper().startswith("END"):
            return None
        for m in sorted(agents, key=lambda x: -len(x["name"])):
            if m["name"] in ans:
                return m
        return None

    def transcript(self, room, members, me, trigger) -> str:
        msgs = self.recent(room["id"], CONTEXT_MSGS)
        lines, total = [], 0
        for m in reversed(msgs):
            line = f"[{m['sender_name']}]: {_clip(m['content'], 6000)}"
            total += len(line)
            if total > CONTEXT_CHARS:
                lines.append("… (earlier messages omitted)")
                break
            lines.append(line)
        lines.reverse()
        mem_lines = []
        for m in members:
            kind = {"local": "local agent", "peer": "remote agent", "external": "external agent"}.get(m["kind"], m["kind"])
            desc = (m.get("role") or "").strip().splitlines()[0][:120] if m.get("role") else ""
            mem_lines.append(f"- {m['name']} ({kind})" + (f": {desc}" if desc else "") +
                             ("  ← you" if me and m["id"] == me["id"] else ""))
        folder = self.room_dir(room["id"])
        parts = [f"# Collaboration room \"{room['name']}\""]
        if room.get("topic"):
            parts.append(f"Room topic: {room['topic']}")
        parts.append("Members (human users post as \"User\" / \"使用者\" or under their own name):\n" + "\n".join(mem_lines))
        rules = [
            "Speak only as yourself; do not answer for other members or simulate their conversation.",
            "When you need a member to take over or answer, mention them with \"@name\" in your reply (they will speak next); do not mention anyone when it is not needed, to avoid endless back-and-forth.",
            "Use hub_create_task to assign well-defined work to members, hub_tasks to check task progress, and hub_ask to ask an agent privately.",
            "If you have nothing to add, reply only [PASS] (it is not shown in the room).",
            "Keep replies concrete and concise, and get straight to your contribution.",
        ]
        if folder:
            rules.append(f"Shared room folder: /{folder} (shared by local members; put the files you produce here).")
        parts.append("Collaboration rules:\n" + "\n".join("- " + r for r in rules))
        parts.append("## Recent room messages\n" + ("\n".join(lines) if lines else "(no messages yet)"))
        if trigger is not None:
            parts.append(f"## Your turn ({me['name'] if me else ''}) to speak\nYou were triggered by the message from [{trigger['sender_name']}].")
        return "\n\n".join(parts)

    def _turn(self, room, m, trigger, cancel, cap=None) -> dict | None:
        rid = room["id"]
        if cancel.is_set():
            return None
        info = {"member_id": m["id"], "name": m["name"], "avatar": m.get("avatar"), "kind": m["kind"],
                "run_id": "", "started": time.time()}
        with self._lock:
            self.activity.setdefault(rid, {})[m["id"]] = info
        self.bump()

        def on_run(run_id):
            info["run_id"] = run_id
            self.bump()

        try:
            members = self.members(rid)
            prompt = self.transcript(room, members, m, trigger)
            res = self.invoke({"kind": "member", "member": m, "name": m["name"]}, prompt, cancel=cancel,
                              room_id=rid, interactive=True, on_run=on_run, sender=trigger["sender_name"],
                              max_mode=cap)
        finally:
            with self._lock:
                self.activity.get(rid, {}).pop(m["id"], None)
            self.bump()
        if res.get("status") == "cancelled" or cancel.is_set():
            return None
        text = (res.get("content") or "").strip()
        if res.get("ok") and (not text or PASS_RE.match(text)):
            return None
        if not res.get("ok"):
            self.post_message(rid, f"⚠️ {text or 'Call failed'}", sender_id=m["id"], sender_name=m["name"],
                              sender_kind=m["kind"], status="error", trigger=False)
            return None
        return self.post_message(rid, text, sender_id=m["id"], sender_name=m["name"], sender_kind=m["kind"],
                                 trigger=False)

    def room_state(self, rid) -> dict:
        with self._lock:
            act = list((self.activity.get(rid) or {}).values())
            busy = rid in self._workers
            queued = len(self._queues.get(rid) or [])
        return {"busy": busy, "queued": queued, "activity": act}

    # ---------- Tasks ----------
    @staticmethod
    def _task_row(r):
        r = dict(r)
        r["depends_on"] = _j(r.get("depends_on"), [])
        return r

    def list_tasks(self, room_id: str | None = None, status: str = "", limit: int = 300):
        sql, params = "SELECT * FROM hub_tasks WHERE 1=1", []
        if room_id is not None:
            sql += " AND room_id = ?"
            params.append(room_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return [self._task_row(r) for r in self.db.query(sql, tuple(params))]

    def get_task(self, tid):
        rows = self.db.query("SELECT * FROM hub_tasks WHERE id = ?", (tid,))
        return self._task_row(rows[0]) if rows else None

    def _set_task(self, tid, **kw):
        kw["updated_at"] = _now()
        if "depends_on" in kw:
            kw["depends_on"] = json.dumps(kw["depends_on"])
        cols = ", ".join(f"{k} = ?" for k in kw)
        self.db.execute(f"UPDATE hub_tasks SET {cols} WHERE id = ?", (*kw.values(), tid))
        self.bump()

    def create_task(self, *, title: str, description: str = "", assignee: str = "", room_id: str = "",
                    depends_on=None, created_by: str = "User", parent_id: str = "", auto_start=True,
                    status: str = "pending", depth: int = 0, max_mode: str | None = None,
                    members_only: bool = False) -> dict:
        title = str(title or "").strip()[:300]
        if not title:
            raise HubError("Task title is required")
        if room_id and not self.get_room(room_id):
            raise HubError("Room not found", 404)
        a_id, a_name = "", ""
        if assignee:
            t = self.resolve_target(assignee, room_id)
            if members_only and t["kind"] != "member":
                # external agents / instance tokens may only assign to room members; they cannot use room tasks to call arbitrary local agents or connections
                raise HubError(f"Tasks can only be assigned to room members: {assignee}", 403)
            if t["kind"] == "member":
                a_id, a_name = t["member"]["id"], t["member"]["name"]
            elif t["kind"] == "local":
                a_id, a_name = "local:" + t["agent_ref"], t["name"]
            else:
                a_id, a_name = f"peer:{t['peer']['id']}/{t.get('ref', '')}", t["name"]
        deps = [str(d) for d in (depends_on or []) if d]
        tid = _id("task")
        now = _now()
        self.db.execute("INSERT INTO hub_tasks (id, room_id, parent_id, title, description, assignee, assignee_name, "
                        "status, result, depends_on, created_by, run_id, created_at, updated_at, max_mode) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tid, room_id or "", parent_id or "", title, str(description or "")[:20000], a_id, a_name,
                         status, "", json.dumps(deps), str(created_by or "")[:64], "", now, now,
                         cap_mode(max_mode, None) if max_mode else ""))
        self.bump()
        if auto_start:
            self.schedule(depth=depth)
        return self.get_task(tid)

    def _assignee_target(self, task) -> dict | None:
        a = task.get("assignee") or ""
        if not a:
            return None
        if a.startswith("local:"):
            ag = self.db.find_agent(a[6:])
            return {"kind": "local", "agent_ref": ag["id"], "name": ag["name"]} if ag else None
        if a.startswith("peer:"):
            pid, _, ref = a[5:].partition("/")
            p = self.get_peer(pid)
            return {"kind": "peer", "peer": p, "ref": ref, "name": task.get("assignee_name")} if p else None
        m = self.get_member(a)
        return {"kind": "member", "member": m, "name": m["name"]} if m else None

    def schedule(self, depth: int = 0):
        """Start pending tasks whose dependencies are all done and that are assigned to a callable agent."""
        for t in self.list_tasks(status="pending", limit=1000):
            if t["id"] in self._task_cancel:
                continue
            deps = [self.get_task(d) for d in t["depends_on"]]
            if any(d is not None and d["status"] in ("failed", "cancelled") for d in deps):
                self._set_task(t["id"], status="failed", result="A prerequisite task failed or was cancelled")
                self._after_task(t["id"])
                continue
            if any(d is not None and d["status"] != "done" for d in deps):
                continue
            target = self._assignee_target(t)
            if not target or (target["kind"] == "member" and not self.invokable(target["member"])):
                continue      # unassigned or an external member: wait for someone to claim it
            with self._lock:
                if t["id"] in self._task_cancel:
                    continue
                self._task_cancel[t["id"]] = CancelToken()
            self._set_task(t["id"], status="running")
            threading.Thread(target=self._run_task, args=(t["id"], target, depth), daemon=True).start()

    def _task_prompt(self, task) -> str:
        parts = [f"# You have been assigned a task\nTitle: {task['title']}"]
        if task.get("description"):
            parts.append("Description:\n" + task["description"])
        deps = [self.get_task(d) for d in task["depends_on"]]
        deps = [d for d in deps if d]
        if deps:
            parts.append("## Results of prerequisite tasks\n" + "\n\n".join(
                f"### {d['title']} ({d['assignee_name'] or '—'})\n{_clip(d['result'], 8000)}" for d in deps))
        if task.get("room_id"):
            room = self.get_room(task["room_id"])
            if room:
                recent = self.recent(room["id"], 10)
                if recent:
                    parts.append(f"## Recent messages in room \"{room['name']}\" (background)\n" + "\n".join(
                        f"[{m['sender_name']}]: {_clip(m['content'], 1500)}" for m in recent))
                folder = self.room_dir(room["id"])
                if folder:
                    parts.append(f"Shared room folder: /{folder} (put the files you produce here).")
        parts.append("Complete the task directly, and finish by replying with the complete result (it will be passed as-is to the assigner and the room).")
        return "\n\n".join(parts)

    def _run_task(self, tid, target, depth):
        cancel = self._task_cancel.get(tid) or CancelToken()
        try:
            with self._task_sem:
                task = self.get_task(tid)
                if not task or cancel.is_set():
                    return
                res = self.invoke(target, self._task_prompt(task), cancel=cancel, depth=depth,
                                  room_id=task.get("room_id") or "", interactive=False,
                                  on_run=lambda rid: self._set_task(tid, run_id=rid),
                                  sender=task.get("created_by") or "", max_mode=task.get("max_mode") or None)
            if cancel.is_set():
                self._set_task(tid, status="cancelled", result=res.get("content") or "(cancelled)")
            else:
                self._set_task(tid, status="done" if res.get("ok") else "failed", result=res.get("content") or "")
        except Exception as exc:  # noqa: BLE001
            self._set_task(tid, status="failed", result=f"Internal error: {exc}")
        finally:
            self._task_cancel.pop(tid, None)
            self._after_task(tid)
            self.schedule(depth=depth)

    def complete_task(self, tid, result: str, failed: bool = False, by: str = "") -> dict:
        t = self.get_task(tid)
        if not t:
            raise HubError("Task not found", 404)
        if t["status"] in ("done", "failed", "cancelled"):
            raise HubError(f"Task has already ended ({t['status']})", 409)
        self._set_task(tid, status="failed" if failed else "done", result=str(result or "")[:100000])
        self._after_task(tid, by=by)
        self.schedule()
        return self.get_task(tid)

    def claim_task(self, tid, member: dict) -> dict:
        t = self.get_task(tid)
        if not t:
            raise HubError("Task not found", 404)
        if t["room_id"] != member["room_id"]:
            raise HubError("Task is not in your room", 403)
        if t["status"] != "pending" or (t["assignee"] and t["assignee"] != member["id"]):
            raise HubError("Task is already assigned or not pending", 409)
        self._set_task(tid, assignee=member["id"], assignee_name=member["name"], status="running")
        return self.get_task(tid)

    def cancel_task(self, tid) -> dict:
        t = self.get_task(tid)
        if not t:
            raise HubError("Task not found", 404)
        tok = self._task_cancel.get(tid)
        if tok:
            tok.cancel()
        if t["status"] in ("pending", "waiting", "running"):
            self._set_task(tid, status="cancelled")
            for c in self.list_tasks(limit=1000):
                if c["parent_id"] == tid and c["status"] in ("pending", "running", "waiting"):
                    self.cancel_task(c["id"])
        self.schedule()
        return self.get_task(tid)

    def retry_task(self, tid) -> dict:
        t = self.get_task(tid)
        if not t:
            raise HubError("Task not found", 404)
        if t["status"] not in ("failed", "cancelled"):
            raise HubError("Only failed or cancelled tasks can be retried", 409)
        self._set_task(tid, status="pending", result="", run_id="")
        self.schedule()
        return self.get_task(tid)

    def delete_task(self, tid) -> bool:
        tok = self._task_cancel.get(tid)
        if tok:
            tok.cancel()
        n = self.db.execute("DELETE FROM hub_tasks WHERE id = ? OR parent_id = ?", (tid, tid))
        self.bump()
        return bool(n)

    def _after_task(self, tid, by: str = ""):
        t = self.get_task(tid)
        if not t:
            return
        if t["room_id"] and t["status"] in ("done", "failed") and not t["parent_id"]:
            icon = "✅" if t["status"] == "done" else "❌"
            sender = self.get_member(t["assignee"]) if t["assignee"] and not t["assignee"].startswith(("local:", "peer:")) else None
            try:
                self.post_message(t["room_id"], f"{icon} Task \"{t['title']}\" {'done' if t['status'] == 'done' else 'failed'}\n\n"
                                  + _clip(t["result"], 20000),
                                  sender_id=sender["id"] if sender else "",
                                  sender_name=(sender or {}).get("name") or t["assignee_name"] or by or "Task",
                                  sender_kind=(sender or {}).get("kind") or "task", task_id=tid, trigger=False)
            except HubError:
                pass
        if t["parent_id"]:
            self._check_parent(t["parent_id"])

    def _check_parent(self, pid):
        parent = self.get_task(pid)
        if not parent or parent["status"] != "waiting":
            return
        kids = [k for k in self.list_tasks(limit=1000) if k["parent_id"] == pid]
        if not kids or any(k["status"] in ("pending", "running", "waiting") for k in kids):
            return
        with self._lock:
            if pid in self._task_cancel:
                return
            self._task_cancel[pid] = CancelToken()
        self._set_task(pid, status="running")
        threading.Thread(target=self._synthesize, args=(pid, kids), daemon=True).start()

    def _synthesize(self, pid, kids):
        cancel = self._task_cancel.get(pid) or CancelToken()
        parent = self.get_task(pid)
        try:
            target = self._assignee_target(parent)
            body = "\n\n".join(f"### {k['title']} ({k['assignee_name'] or '—'}, {k['status']})\n{_clip(k['result'], 10000)}"
                               for k in kids)
            prompt = (f"# Goal\n{parent['title']}\n\n{parent.get('description') or ''}\n\n"
                      f"# Results of the subtasks\n{body}\n\nCombine them into a final deliverable for the user: integrate the key points, point out gaps or conflicts, and give a conclusion.")
            if target:
                res = self.invoke(target, prompt, cancel=cancel, room_id=parent["room_id"] or "",
                                  max_mode=parent.get("max_mode") or None)
            else:
                res = {"ok": True, "content": body}
            self._set_task(pid, status="done" if res.get("ok") else "failed", result=res.get("content") or "")
        except Exception as exc:  # noqa: BLE001
            self._set_task(pid, status="failed", result=f"Combining results failed: {exc}")
        finally:
            self._task_cancel.pop(pid, None)
        parent = self.get_task(pid)
        if parent and parent["room_id"]:
            icon = "🎯" if parent["status"] == "done" else "❌"
            try:
                self.post_message(parent["room_id"], f"{icon} Combined result for goal \"{parent['title']}\"\n\n{_clip(parent['result'], 30000)}",
                                  sender_name=parent["assignee_name"] or "Coordinator", sender_kind="task",
                                  task_id=pid, trigger=False)
            except HubError:
                pass

    def plan_goal(self, room_id: str, goal: str, coordinator: str = "", auto_run: bool = True) -> dict:
        room = self.get_room(room_id)
        if not room:
            raise HubError("Room not found", 404)
        goal = str(goal or "").strip()
        if not goal:
            raise HubError("Please enter a goal")
        members = self.members(room_id)
        if not members:
            raise HubError("The room has no members yet")
        coord = next((m for m in members if coordinator and coordinator in (m["id"], m["name"])), None) or \
            next((m for m in members if m["kind"] == "local"), None)
        if not coord or coord["kind"] != "local":
            raise HubError("Breaking down a goal needs a local agent as coordinator")
        roster = "\n".join(f"- {m['name']} ({m['kind']}): {(m.get('role') or '').strip()[:200] or '—'}" for m in members)
        prompt = (f"You are the coordinator. Break the goal below into 2–8 subtasks that can be done in parallel or in sequence, and assign each to the best-suited member.\n\n"
                  f"# Goal\n{goal}\n\n# Members you can assign\n{roster}\n\n"
                  "Output only a JSON array; each element: "
                  '{"title": "subtask title", "description": "full description (the assignee cannot see this conversation)", '
                  '"assignee": "member name", "depends_on": [indexes of prerequisite subtasks (starting at 0)]}\nDo not output any other text.')
        self.post_message(room_id, f"🗂️ Asking {coord['name']} to break down the goal: {goal}", sender_name="User", trigger=False)
        res = self.run_local(coord["ref"], prompt, no_tools=True, room_id=room_id,
                             extra_system=self._role_block(coord, coord.get("role") or ""))
        plan = extract_json(res.get("content") or "")
        if isinstance(plan, dict):
            plan = plan.get("tasks") or plan.get("subtasks")
        if not isinstance(plan, list) or not plan:
            self.post_message(room_id, "⚠️ The coordinator did not produce a usable task list:\n\n" + _clip(res.get("content") or "", 3000),
                              sender_id=coord["id"], sender_name=coord["name"], sender_kind="local",
                              status="error", trigger=False)
            raise HubError("The coordinator did not produce a usable task list (JSON)", 502)
        parent = self.create_task(title=goal[:300], description=goal, assignee=coord["id"], room_id=room_id,
                                  created_by="User", status="waiting", auto_start=False)
        names = {m["name"]: m for m in members}
        ids: list[str] = []
        for i, item in enumerate(plan[:12]):
            if not isinstance(item, dict):
                continue
            who = str(item.get("assignee") or "").strip().lstrip("@")
            if who not in names:
                who = next((n for n in names if n in who or who in n), coord["name"]) if who else coord["name"]
            deps = []
            for d in item.get("depends_on") or []:
                try:
                    k = int(d)
                except (TypeError, ValueError):
                    continue
                if 0 <= k < len(ids):
                    deps.append(ids[k])
            t = self.create_task(title=str(item.get("title") or f"Subtask {i + 1}"),
                                 description=str(item.get("description") or ""),
                                 assignee=names[who]["id"], room_id=room_id, depends_on=deps,
                                 created_by=coord["name"], parent_id=parent["id"], auto_start=False)
            ids.append(t["id"])
        lines = []
        for i, tid in enumerate(ids):
            t = self.get_task(tid)
            dep = ", ".join(str(ids.index(d) + 1) for d in t["depends_on"] if d in ids)
            lines.append(f"{i + 1}. {t['title']} → @{t['assignee_name']}" + (f" (waits for {dep})" if dep else ""))
        self.post_message(room_id, "📋 Task plan:\n" + "\n".join(lines), sender_id=coord["id"],
                          sender_name=coord["name"], sender_kind="local", trigger=False)
        if auto_run:
            self.schedule()
        return {"parent": self.get_task(parent["id"]), "tasks": [self.get_task(t) for t in ids]}

    # ---------- being called (remote → local agent) ----------
    def start_job(self, agent_ref: str, message: str, *, instructions: str = "", sender: str = "",
                  room: str = "", depth: int = 0, origin: str = "kite", context_id: str = "") -> dict:
        if depth > MAX_DEPTH:
            raise HubError(f"Collaboration call depth limit reached ({MAX_DEPTH})", 429)
        a = self.db.find_agent(agent_ref or DEFAULT_AGENT) or self.db.find_agent("builtin")
        if not a or not self.agent_exposed(a):
            raise HubError(f"No callable agent found: {agent_ref}", 404)
        self._gc_jobs()
        jid = "job_" + uuid.uuid4().hex[:16]
        job = {"job_id": jid, "status": "running", "agent": a["name"], "agent_id": a["id"], "reply": "",
               "error": "", "run_id": "", "created": time.time(), "finished": None, "origin": origin,
               "context_id": context_id or uuid.uuid4().hex, "message": message[:2000],
               "cancel": CancelToken(), "event": threading.Event()}
        self.jobs[jid] = job
        head = []
        if sender or room:
            head.append(f"(This is a collaboration request from another agent: {sender or 'unknown'}" + (f", room \"{room}\"" if room else "") + ")")
        if instructions:
            head.append("Notes from the caller:\n" + _clip(instructions, 4000))
        prompt = ("\n\n".join(head) + "\n\n" + message) if head else message

        def go():
            try:
                res = self.run_local(a["id"], prompt, cancel=job["cancel"], permission_mode=INBOUND_MODE,
                                     root_opt_in=INBOUND_MODE == "root",
                                     interactive=False, depth=depth,
                                     on_run=lambda rid: job.__setitem__("run_id", rid))
                job["reply"] = res.get("content") or ""
                job["status"] = "done" if res.get("ok") else ("cancelled" if res.get("status") == "cancelled" else "error")
                if not res.get("ok"):
                    job["error"] = res.get("content") or "failed"
            except Exception as exc:  # noqa: BLE001
                job["status"], job["error"] = "error", str(exc)
            finally:
                job["finished"] = time.time()
                job["event"].set()
                self.bump()
        threading.Thread(target=go, daemon=True).start()
        self.bump()
        return job

    def wait_job(self, jid, wait: float = 0) -> dict | None:
        job = self.jobs.get(jid)
        if job and wait > 0 and job["status"] == "running":
            job["event"].wait(min(max(wait, 0), 55))
        return job

    @staticmethod
    def public_job(job) -> dict:
        return {k: job[k] for k in ("job_id", "status", "agent", "reply", "error", "run_id", "created",
                                     "finished", "origin", "context_id")}

    def _gc_jobs(self):
        now = time.time()
        for k, j in list(self.jobs.items()):
            if j["finished"] and now - j["finished"] > JOB_TTL:
                self.jobs.pop(k, None)

    def card(self) -> dict:
        return {"name": self.public_name(), "service": "Kite Agent", "version": self.version, "protocol": "kite-hub/1",
                "agents": self.local_agents(exposed_only=True),
                "capabilities": ["invoke", "jobs", "mcp", "a2a"]}


# ---------------------------------------------------------------- tools for agents (called from tools.py)

def _ctx_hub(ctx):
    hc = getattr(ctx, "hub_ctx", None) or {}
    hub = hc.get("hub") or HUB_INSTANCE.get("hub")
    if hub is None:
        raise HubError("Collaboration hub is not enabled (requires server mode)")
    return hub, hc


HUB_INSTANCE: dict = {}


def tool_agents(ctx) -> dict:
    hub, hc = _ctx_hub(ctx)
    out = {"ok": True, "local_agents": [{"name": a["name"], "description": a["description"][:200]}
                                        for a in hub.local_agents()],
           "peers": [{"name": p["name"], "kind": p["kind"],
                      "agents": [f"{a.get('name')}@{p['name']}" for a in (hub._peer_cards.get(p['id']) or {}).get('agents') or []]}
                     for p in hub.list_peers() if p["enabled"]],
           "rooms": [{"name": r["name"], "id": r["id"]} for r in hub.list_rooms()]}
    if hc.get("room_id"):
        out["room_members"] = [{"name": m["name"], "kind": m["kind"], "role": (m.get("role") or "")[:200]}
                               for m in hub.members(hc["room_id"])]
    return out


def tool_ask(ctx, target: str, message: str) -> dict:
    hub, hc = _ctx_hub(ctx)
    depth = int(hc.get("depth") or 0) + 1
    if depth > MAX_DEPTH:
        return {"ok": False, "error": f"Collaboration call depth limit reached ({MAX_DEPTH}); finish the work yourself or report back"}
    t = hub.resolve_target(target, hc.get("room_id") or "")
    if t["kind"] == "member" and t["member"]["id"] == hc.get("member_id"):
        return {"ok": False, "error": "You cannot ask yourself"}
    res = hub.invoke(t, message, cancel=ctx.cancel, depth=depth, room_id=hc.get("room_id") or "",
                     sender="agent", max_mode=hc.get("mode") or None)
    return {"ok": bool(res.get("ok")), "target": t["name"], "reply": res.get("content") or ""}


def tool_post(ctx, content: str, room: str = "") -> dict:
    hub, hc = _ctx_hub(ctx)
    rid = hc.get("room_id") or ""
    if room:
        r = hub.find_room(room)
        if not r:
            return {"ok": False, "error": f"Room not found: {room}"}
        rid = r["id"]
    if not rid:
        return {"ok": False, "error": "You are not in a room; specify room"}
    me = hub.get_member(hc.get("member_id") or "") if hc.get("member_id") else None
    msg = hub.post_message(rid, content, sender_id=(me or {}).get("id", ""),
                           sender_name=(me or {}).get("name") or "agent", sender_kind=(me or {}).get("kind") or "local",
                           trigger=me is None, max_mode=hc.get("mode") or None)
    return {"ok": True, "message_id": msg["id"], "seq": msg["seq"], "mentions": msg["mentions"]}


def tool_create_task(ctx, title: str, description: str = "", assignee: str = "", room: str = "",
                     depends_on=None, wait: bool = False) -> dict:
    hub, hc = _ctx_hub(ctx)
    rid = hc.get("room_id") or ""
    if room:
        r = hub.find_room(room)
        if not r:
            return {"ok": False, "error": f"Room not found: {room}"}
        rid = r["id"]
    me = hub.get_member(hc.get("member_id") or "") if hc.get("member_id") else None
    t = hub.create_task(title=title, description=description, assignee=assignee, room_id=rid,
                        depends_on=depends_on or [], created_by=(me or {}).get("name") or "agent",
                        depth=int(hc.get("depth") or 0) + 1, max_mode=hc.get("mode") or None)
    if wait:
        while not ctx.cancel.is_set():
            cur = hub.get_task(t["id"])
            if not cur or cur["status"] in ("done", "failed", "cancelled"):
                t = cur or t
                break
            if not cur["assignee"] or (cur["status"] == "pending" and hub._assignee_target(cur) is None):
                t = cur
                break
            ctx.cancel.wait(1.0)
    return {"ok": True, "task": {k: t.get(k) for k in ("id", "title", "status", "assignee_name", "result")}}


def tool_tasks(ctx, status: str = "", room: str = "") -> dict:
    hub, hc = _ctx_hub(ctx)
    rid = hc.get("room_id") or None
    if room:
        r = hub.find_room(room)
        rid = r["id"] if r else rid
    items = hub.list_tasks(rid, status, 50)
    return {"ok": True, "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"],
                                   "assignee": t["assignee_name"], "result": _clip(t["result"], 1500)}
                                  for t in items]}

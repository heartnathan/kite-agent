"""Agent run core: ties together the LLM, tools, MCP, skills, memory, to-dos and subagents.

Main entry run_agent(...): a synchronous function that reports events through emit(event_dict) and returns the final result.
Event types (the SSE layer in web.py forwards them as is):
  message        a new message to persist (OpenAI format; in browser mode the front end stores it)
  delta          streamed text chunk (per token)
  thinking       a chunk of the model's reasoning {text} (UI display only; not stored, not sent back to the model)
  plan           the plan the model proposed with exit_plan_mode in plan mode {plan} (markdown; then done is sent and the run ends)
  tool_call      a tool call starts {id, name, arguments}
  tool_result    a tool result {id, name, output, ok}
  subagent_event a tool event inside a subagent {parent, depth, event}
  todos          the to-do list was updated
  memory_saved / memory_deleted   long-term memory changed
  context_summary a summary produced when the context grew too long {summary, covered}
  approval_request   a high-risk action in smart permission mode waits for the user's approval {run_id, call_id, tool, arguments, reason, category}
  approval_result    approval outcome {call_id, allow, remember, by}
  approval_remembered the user chose "allow this kind of action for this conversation" {category}
  retry          an LLM call failed and is retried {attempt, error, discard}
  notice         an informational message
  done / error / cancelled

Two storage modes:
  - server mode (Turso): DBStore writes to the database
  - browser mode: Store lives only in memory; every change is sent back to the browser as an event to save
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import llm as llm_mod
import permissions as perm_mod
import tools as tools_mod
import wsfs
from mcp_client import MCPManager
from runctl import Cancelled, CancelToken, iter_cancellable, run_cancellable


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


CONTEXT_CHARS = _env_int("KITE_CONTEXT_CHARS", 120000)
LLM_RETRIES = _env_int("KITE_LLM_RETRIES", 3)
SUBAGENT_DEPTH = _env_int("KITE_SUBAGENT_DEPTH", 2)
TOOL_WORKERS = max(1, _env_int("KITE_TOOL_WORKERS", 8))
DEFAULT_MAX_ITER = 30
# Skills over MCP: tools that run code and need approval in smart mode while an MCP-served skill is in use
MCP_SKILL_EXEC_TOOLS = frozenset({"run_shell", "run_python"})
DROP_STATUSES = {"error", "empty", "cancelled", "stopped"}


def _retry_delay() -> float:
    return _env_float("KITE_LLM_RETRY_DELAY", 1.0)


# ---------------------------------------------------------------- storage interface

class Store:
    """Browser mode: nothing is persisted here; kept in memory, and changes are sent as events for the front end to save."""

    def __init__(self, emit, todos=None, memories=None):
        self.emit = emit
        self._todos = tools_mod.normalize_todos(todos or [])
        self._memories = [m for m in (memories or []) if isinstance(m, dict)
                          and m.get("content")]
        self._lock = threading.Lock()

    def add_message(self, msg: dict, status: str | None = None):
        m = dict(msg)
        if status and status != "ok":
            m["kite_status"] = status
        self.emit({"type": "message", "message": m})
        return m

    def get_todos(self):
        return list(self._todos)

    def set_todos(self, todos):
        self._todos = list(todos)
        self.emit({"type": "todos", "todos": self._todos})

    def list_memories(self):
        with self._lock:
            return list(self._memories)

    def save_memory(self, content, tags=""):
        m = {"id": f"mem_{os.urandom(6).hex()}", "content": content, "tags": tags,
             "created_at": datetime.now(timezone.utc).isoformat()}
        with self._lock:
            self._memories.insert(0, m)
        self.emit({"type": "memory_saved", "memory": m})
        return m

    def search_memories(self, query, limit=10):
        """Browser mode / subagents without a database: keyword search only."""
        return tools_mod.search_memories(self.list_memories(), query, limit)

    def search_config(self):
        """Web search settings (None = DuckDuckGo). Browser mode always uses DuckDuckGo."""
        return None

    def delete_memory(self, mid):
        with self._lock:
            n = len(self._memories)
            self._memories = [m for m in self._memories if str(m.get("id")) != mid]
            ok = len(self._memories) != n
        if ok:
            self.emit({"type": "memory_deleted", "id": mid})
        return ok

    def set_summary(self, summary, covered):
        self.emit({"type": "context_summary", "summary": summary, "covered": covered})


class DBStore(Store):
    """Server mode: writes to the database and also sends events to the UI."""

    def __init__(self, db, session_id, emit, url_check=None):
        self.db, self.session_id = db, session_id
        self.url_check = url_check
        st = db.get_session_state(session_id)
        super().__init__(emit, todos=st["todos"])

    def _retriever(self):
        import memsearch
        return memsearch.Retriever(self.db, self.url_check)

    def search_memories(self, query, limit=10):
        """Hybrid (vector + keyword, optional rerank) when an embedding model is set; else keyword."""
        return self._retriever().search(query, limit)

    def search_config(self):
        return self.db.get_search_config()

    def add_message(self, msg, status=None):
        sid, role = self.session_id, msg["role"]
        st = status or "ok"
        if role == "assistant" and msg.get("tool_calls"):
            for i, tc in enumerate(msg["tool_calls"]):
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (json.JSONDecodeError, TypeError):
                    args = {"_raw": fn.get("arguments")}
                self.db.add_message(sid, "assistant", (msg.get("content") or "") if i == 0 else "",
                                    tool_call_id=tc.get("id"), tool_name=fn.get("name"),
                                    tool_input=args, status=st)
        elif role == "tool":
            self.db.add_message(sid, "tool", msg.get("content") or "",
                                tool_call_id=msg.get("tool_call_id"),
                                tool_name=msg.get("name"), status=st)
        else:
            self.db.add_message(sid, role, msg.get("content") or "", status=st)
        return super().add_message(msg, status)

    def set_todos(self, todos):
        self.db.set_session_state(self.session_id, todos=list(todos))
        super().set_todos(todos)

    def list_memories(self):
        return self.db.list_memories()

    def save_memory(self, content, tags=""):
        m = self.db.add_memory(content, tags)
        self._retriever().index_memory(m)     # best effort; missing vectors are filled in lazily
        self.emit({"type": "memory_saved", "memory": m})
        return m

    def delete_memory(self, mid):
        ok = self.db.delete_memory(mid)
        if ok:
            self.emit({"type": "memory_deleted", "id": mid})
        return ok

    def set_summary(self, summary, covered):
        self.db.set_session_state(self.session_id, summary=summary, summary_covered=covered)
        super().set_summary(summary, covered)


class SubStore(Store):
    """Subagent: messages and to-dos are not persisted; memory is shared with the parent agent."""

    def __init__(self, parent: Store):
        super().__init__(lambda ev: None)
        self.parent = parent

    def add_message(self, msg, status=None):
        return msg

    def list_memories(self):
        return self.parent.list_memories()

    def save_memory(self, content, tags=""):
        return self.parent.save_memory(content, tags)

    def search_memories(self, query, limit=10):
        return self.parent.search_memories(query, limit)

    def search_config(self):
        return self.parent.search_config()

    def delete_memory(self, mid):
        return self.parent.delete_memory(mid)

    def set_summary(self, summary, covered):
        pass


# ---------------------------------------------------------------- message format

def db_history(db, session_id: str) -> list[dict]:
    """Database messages → OpenAI format (unfiltered, including kite_status markers).

    Several tool calls in one round (consecutive assistant tool rows) are merged into one assistant message.
    """
    out: list[dict] = []
    for m in db.list_messages(session_id):
        role, st = m["role"], m.get("status") or "ok"
        if role == "assistant" and m.get("tool_name"):
            args = m.get("tool_input")
            tc = {"id": m.get("tool_call_id") or m["id"], "type": "function",
                  "function": {"name": m["tool_name"],
                               "arguments": args if isinstance(args, str)
                               else json.dumps(args or {}, ensure_ascii=False)}}
            prev = out[-1] if out else None
            if prev and prev["role"] == "assistant" and prev.get("tool_calls") \
                    and prev.get("_open"):
                prev["tool_calls"].append(tc)
                continue
            msg = {"role": "assistant", "content": m["content"] or None,
                   "tool_calls": [tc], "_open": True}
            if st != "ok":
                msg["kite_status"] = st
            out.append(msg)
            continue
        if out and out[-1].get("_open"):
            out[-1].pop("_open", None)
        if role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id") or m["id"],
                        "name": m.get("tool_name") or "", "content": m["content"]})
        elif role in ("user", "assistant"):
            msg = {"role": role, "content": m["content"]}
            if st != "ok":
                msg["kite_status"] = st
            out.append(msg)
    for m in out:
        m.pop("_open", None)
    return out


def sanitize_history(msgs: list[dict]) -> list[dict]:
    """Turn messages into something safe to send to the LLM: drop error messages and custom fields, repair tool-call pairing."""
    clean: list[dict] = []
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if m.get("kite_status") in DROP_STATUSES and not m.get("tool_calls"):
            continue
        if role == "user":
            clean.append({"role": "user", "content": str(m.get("content") or "")})
        elif role == "assistant":
            out = {"role": "assistant", "content": m.get("content") or None}
            tcs = []
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if not fn.get("name"):
                    continue
                args = fn.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                tcs.append({"id": str(tc.get("id") or f"call_{len(clean)}_{len(tcs)}"),
                            "type": "function",
                            "function": {"name": fn["name"], "arguments": args}})
            if tcs:
                out["tool_calls"] = tcs
            elif not out["content"]:
                continue
            clean.append(out)
        elif role == "tool":
            clean.append({"role": "tool", "tool_call_id": str(m.get("tool_call_id") or ""),
                          "content": str(m.get("content") or "")})
    # repair pairing: every tool_call needs a matching tool message after it; orphan tool messages are dropped
    fixed: list[dict] = []
    i = 0
    while i < len(clean):
        m = clean[i]
        if m["role"] == "assistant" and m.get("tool_calls"):
            fixed.append(m)
            ids = [tc["id"] for tc in m["tool_calls"]]
            j = i + 1
            got = {}
            while j < len(clean) and clean[j]["role"] == "tool":
                got[clean[j]["tool_call_id"]] = clean[j]
                j += 1
            for tid in ids:
                fixed.append(got.get(tid) or {"role": "tool", "tool_call_id": tid,
                                              "content": '{"ok": false, "error": "(no result: the run was interrupted)"}'})
            i = j
            continue
        if m["role"] == "tool":
            i += 1
            continue
        fixed.append(m)
        i += 1
    return fixed


def _chars(msgs) -> int:
    n = 0
    for m in msgs:
        n += len(m.get("content") or "") + 20
        for tc in m.get("tool_calls") or []:
            n += len(tc["function"].get("arguments") or "") + 30
    return n


def build_messages(db, agent: dict, session_id: str) -> list[dict]:
    """Legacy interface: system prompt + database history (cleaned up)."""
    msgs = []
    if agent.get("system_prompt"):
        msgs.append({"role": "system", "content": agent["system_prompt"]})
    return msgs + sanitize_history(db_history(db, session_id))


def resolve_default(db) -> tuple[dict | None, str]:
    d = db.get_default()
    provider_id, model = d.get("provider_id", ""), d.get("model", "")
    provider = db.get_provider(provider_id) if provider_id else None
    if provider is None:
        providers = db.list_providers()
        if not providers:
            return None, ""
        provider = providers[0]
    return provider, model


_UI_LANGS = {"en": "English", "zh-hant": "Chinese, 正體中文 (Traditional Chinese)",
             "zh-tw": "Chinese, 正體中文 (Traditional Chinese)", "zh-hk": "Chinese, 正體中文 (Traditional Chinese)",
             "zh-hans": "Chinese (Simplified)", "zh-cn": "Chinese (Simplified)", "ja": "Japanese", "ko": "Korean"}


def ui_language_name(code: str | None) -> str:
    """Readable name of the client's interface language ("" when unknown or not sent)."""
    c = str(code or "").strip().lower().replace("_", "-")[:20]
    if not c:
        return ""
    if c in _UI_LANGS:
        return _UI_LANGS[c]
    base = c.split("-")[0]
    return _UI_LANGS.get(base, "") or (c if all(ch.isalnum() or ch == "-" for ch in c) else "")


SUMMARY_PROMPT = (
    "You are a conversation summarizer. Condense the earlier conversation below (including tool calls and results) "
    "into a bulleted summary. Keep: the user's goals and requirements, confirmed facts and figures, decisions made, "
    "files created or modified, and unfinished items. Write in the language the conversation is in, "
    "at most about 500 words, and do not add anything new."
)


BASE_GUIDANCE = """## How to work
- Do the task the user asked for: nothing more, nothing less. Act directly with your tools instead of describing what you "will" do.
- Be concise. No preamble or postamble ("Sure!", "Here is…", recaps of what you just did); lead with the answer or the result.
- For multi-step work, track it with todo_write: plan the steps, mark one in_progress at a time, and mark each completed as soon as it is done.
- Before changing code or files, understand them first (glob_files / grep_files / read_file) and follow the existing conventions.
- Prefer editing existing files (edit_file / multi_edit) over rewriting them; never create files that are not needed.
- Verify your work: run the tests, the build, or the relevant command, and read the errors and fix them before reporting success. Never claim something works without checking.
- When several tool calls are independent, make them in the same turn so they run in parallel.
- If you are blocked or something is ambiguous in a way that changes the result, say so plainly and ask one short question.
- Reply in the language the user writes in, not a fixed default."""

PLAN_MODE_PROMPT = """## Plan mode is active
The user wants a plan before any change is made. You MUST NOT modify anything: do not write, edit, move or delete files, run code, or change any data; only read-only tools are available.
1. Explore and research: read the relevant files, search the code and, if needed, the web, until you understand what has to be done.
2. Then call exit_plan_mode exactly once with a concise, step-by-step implementation plan in markdown (the steps, the files to change, and how you will verify the result).
Calling exit_plan_mode ends your turn; the user will review the plan and switch modes to let you carry it out. Do not ask whether the plan is OK in plain text; use exit_plan_mode."""

PROJECT_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "KITE.md")
PROJECT_INSTRUCTION_MAX = 20 * 1024        # per-file limit (bytes)
PROJECT_INSTRUCTION_TOTAL = 60 * 1024      # overall limit


def load_project_instructions(workspace: str | None, cwd: str = "") -> list[tuple[str, str]]:
    """Read project instruction files (CLAUDE.md style): from the conversation folder up to the workspace root,
    looking for AGENTS.md / CLAUDE.md / KITE.md at each level, nearest folder first. Returns [(workspace path "/x/CLAUDE.md", content)].
    At most PROJECT_INSTRUCTION_MAX bytes per file; never reads outside the workspace (symlinks are blocked too)."""
    if not workspace:
        return []
    root = os.path.realpath(workspace)
    fs = wsfs.fs_for(workspace)    # 伺服器模式：工作區在資料庫
    if not fs.isdir(root):
        return []
    rel = (cwd or "").replace("\\", "/").strip("/")
    dirs, parts = [], [p for p in rel.split("/") if p and p not in (".", "..")]
    while True:
        dirs.append("/".join(parts))
        if not parts:
            break
        parts = parts[:-1]
    out, seen, total = [], set(), 0
    for d in dirs:
        for name in PROJECT_INSTRUCTION_FILES:
            full = os.path.realpath(os.path.join(root, d, name))
            if full in seen or not (full == root or full.startswith(root + os.sep)):
                continue
            seen.add(full)
            if not fs.isfile(full):
                continue
            try:
                raw = fs.read_bytes(full, PROJECT_INSTRUCTION_MAX + 1)
            except OSError:
                continue
            if b"\x00" in raw[:8000]:
                continue
            text = raw[:PROJECT_INSTRUCTION_MAX].decode("utf-8", "ignore").strip()
            if len(raw) > PROJECT_INSTRUCTION_MAX:
                text += "\n… (truncated)"
            if not text or total + len(text) > PROJECT_INSTRUCTION_TOTAL:
                continue
            total += len(text)
            out.append(("/" + "/".join(p for p in (d, name) if p), text))
    return out


def _summarize_messages(provider: dict, model: str, head: list[dict], prev_summary: str,
                        emit, cancel, notice: str = "Conversation is long; summarizing earlier messages…",
                        instructions: str = "") -> str:
    """Condense already cleaned-up messages (sanitize_history output) into a summary; on failure falls back to the "omitted" note (same as auto-summary)."""
    lines = []
    if prev_summary:
        lines.append("[Earlier summary]\n" + prev_summary)
    for m in head:
        if m["role"] == "tool":
            lines.append(f"[Tool result] {m['content'][:800]}")
        elif m.get("tool_calls"):
            calls = ", ".join(f"{tc['function']['name']}({tc['function']['arguments'][:200]})"
                              for tc in m["tool_calls"])
            lines.append(f"[Assistant tool call] {m.get('content') or ''} {calls}")
        else:
            lines.append(f"[{'User' if m['role'] == 'user' else 'Assistant'}] {m.get('content') or ''}")
    transcript = "\n".join(lines)
    if len(transcript) > CONTEXT_CHARS * 0.8:
        transcript = transcript[-int(CONTEXT_CHARS * 0.8):]
    if instructions:
        transcript += "\n\n[Additional instructions for this summary] " + instructions.strip()[:2000]
    if notice:
        emit({"type": "notice", "level": "info", "text": notice})
    try:
        r = run_cancellable(lambda: llm_mod.chat_once(provider, model, [
            {"role": "system", "content": SUMMARY_PROMPT},
            {"role": "user", "content": transcript}], max_tokens=1500, cancel=cancel), cancel)
        text = (r.get("content") or "").strip()
        if text:
            return text
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        emit({"type": "notice", "level": "warn", "text": f"Summarization failed; dropping earlier messages instead: {exc}"})
    return (prev_summary + "\n" if prev_summary else "") + "(earlier conversation omitted)"


# ---------------------------------------------------------------- main loop

class _Run:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def run_agent(*, provider: dict, model: str, agent: dict, history: list[dict],
              user_message: str, store: Store, emit, cancel: CancelToken | None = None,
              skills: list[dict] | None = None, mcp_servers: list[dict] | None = None,
              workspace: str | None = None, disabled: dict | None = None,
              find_agent=None, file_url=None, summary: str = "",
              history_offset: int = 0, depth: int = 0, url_check=None,
              permission_mode: str | None = None, approval_gate=None,
              workspace_cwd: str = "", hub_ctx: dict | None = None,
              bg_owner: str = "", ui_lang: str = "") -> dict:
    cancel = cancel or CancelToken()
    mode = perm_mod.normalize_mode(permission_mode)
    # background shell owner: a top-level run creates a new one; subagents reuse the parent's (cleaned up only when the top-level run ends)
    bg_owner = (bg_owner or "") if depth else ""
    if not bg_owner:
        bg_owner = f"run_{os.urandom(8).hex()}"
    disabled = dict(disabled or {})
    skills_map = {s["name"]: s for s in (skills or []) if s.get("name") and s.get("enabled", True)}
    enabled_tools = agent.get("enabled_tools")
    max_iter = max(1, int(agent.get("max_iterations") or DEFAULT_MAX_ITER))
    temperature = agent.get("temperature")
    max_tokens = agent.get("max_tokens")

    msgs: list[dict] = list(history or [])
    state = {"offset": int(history_offset or 0), "summary": summary or ""}

    # ---- user message ----
    user_msg = {"role": "user", "content": user_message}
    store.add_message(user_msg)
    msgs.append(user_msg)

    if not provider:
        err = "No LLM provider configured: open 🔌 (bottom left) to add a provider and set a default model"
        store.add_message({"role": "assistant", "content": "⚠️ " + err}, "error")
        emit({"type": "error", "error": err})
        return {"ok": False, "content": err, "status": "error"}
    if not model:
        err = "No default model selected: open 🔌 (bottom left) to fetch models and set one as default"
        store.add_message({"role": "assistant", "content": "⚠️ " + err}, "error")
        emit({"type": "error", "error": err})
        return {"ok": False, "content": err, "status": "error"}

    # ---- subagents ----
    def spawn(agent_ref: str, task: str, call_id: str) -> dict:
        if depth + 1 > SUBAGENT_DEPTH:
            return {"ok": False, "error": f"Subagent depth limit reached ({SUBAGENT_DEPTH})"}
        target = agent
        if agent_ref:
            target = find_agent(agent_ref) if find_agent else None
            if not target:
                return {"ok": False, "error": f"Agent not found: {agent_ref}"}

        def sub_emit(ev):
            if ev.get("type") in ("tool_call", "tool_result", "notice", "subagent_event", "retry"):
                emit({"type": "subagent_event", "parent": call_id, "depth": depth + 1,
                      "agent": target.get("name", ""), "event": ev})

        res = run_agent(provider=provider, model=model, agent=target, history=[], bg_owner=bg_owner,
                        user_message=task, store=SubStore(store), emit=sub_emit,
                        cancel=cancel, skills=skills, mcp_servers=mcp_servers,
                        workspace=workspace, disabled=disabled, find_agent=find_agent,
                        file_url=file_url, depth=depth + 1, url_check=url_check, ui_lang=ui_lang,
                        permission_mode="readonly" if mode == "plan" else mode,   # subagents inherit the permission mode and cannot escalate (plan → read-only)
                        approval_gate=approval_gate,
                        workspace_cwd=workspace_cwd, hub_ctx=hub_ctx)
        return {"ok": res["ok"], "agent": target.get("name", ""), "status": res["status"],
                "result": res["content"]}

    ctx = tools_mod.ToolContext(workspace=workspace, cancel=cancel, store=store,
                                skills=skills_map, spawn=spawn, emit=emit,
                                file_url=file_url, cwd=workspace_cwd,
                                hub_ctx={**(hub_ctx or {}), "mode": perm_mod.hub_cap(mode)},   # hub_* tools: callees cannot have more permission than this agent
                                bg_owner=bg_owner)

    # ---- MCP servers: tools and (opt-in) skills ----
    mcp = None
    servers = [s for s in (mcp_servers or []) if s.get("enabled", True)]
    if servers:
        # X-Kite-Hub-Depth = this run's hub depth + 1 (like hub_ask_agent / peer calls), so calling another
        # Kite's /mcp/hub as an ordinary MCP tool still counts toward that instance's KITE_HUB_MAX_DEPTH.
        mcp = MCPManager(servers, cancel, url_check=url_check,
                         hub_depth=int((hub_ctx or {}).get("depth") or 0) + 1)
        try:
            mcp.discover()
            if "load_skill" not in disabled and tools_mod.agent_allows(enabled_tools, "load_skill"):
                # Skills over MCP: only "<server>:<name>" + description reach the prompt; bodies load lazily
                for qname, rec in mcp.discover_skills().items():
                    skills_map.setdefault(qname, rec)    # qualified names contain ":", so they never shadow local skills
        except Cancelled:
            mcp.close()
            return _cancelled(store, emit, None)
        for name, err in mcp.errors.items():
            emit({"type": "notice", "level": "warn",
                  "text": f"MCP server \"{name}\" is unavailable: {err}"})
        for name, warn in mcp.warnings.items():
            emit({"type": "notice", "level": "warn",
                  "text": f"MCP server \"{name}\": {warn}"})
        for text in mcp.skill_notices:
            emit({"type": "notice", "level": "warn", "text": text})
        ctx.mcp_skill_loader = mcp.load_skill
        ctx.skills = skills_map
        # an MCP skill loaded earlier in this conversation is still in context: keep its exec gate on
        for m in msgs:
            for tc in (m.get("tool_calls") or []) if m.get("role") == "assistant" else []:
                fn = tc.get("function") or {}
                if fn.get("name") != "load_skill":
                    continue
                try:
                    a = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    continue
                rec = mcp.skills.get(str(a.get("name") or "")) if isinstance(a, dict) else None
                if rec and not a.get("file"):
                    mcp.acting.add(rec["server"])

    # ---- tool list ----
    if not workspace:
        for name, t in tools_mod.TOOL_INDEX.items():
            if t["group"] in tools_mod.WORKSPACE_GROUPS:
                disabled.setdefault(name, "No workspace")
    if not skills_map:
        disabled.setdefault("load_skill", "No skills available")
    if not (hub_ctx or {}).get("hub") and not tools_mod.hub_available():
        for name, t in tools_mod.TOOL_INDEX.items():
            if t["group"] == "hub":
                disabled.setdefault(name, "The collaboration hub is only available in server mode")
    if depth + 1 > SUBAGENT_DEPTH:
        disabled.setdefault("spawn_subagent", "Subagent depth limit")
    if mode != "plan" or depth:
        disabled.setdefault(perm_mod.PLAN_TOOL, "Only available in plan mode")
    # permission mode: read-only offers no tools that modify anything (checked again at run time)
    perm_hidden: dict[str, str] = {}
    builtin_names = []
    for n in tools_mod.TOOL_INDEX:
        if n in disabled:
            continue
        # exit_plan_mode is plan mode's control tool and is not subject to the agent's tool allowlist
        if n != perm_mod.PLAN_TOOL and not tools_mod.agent_allows(enabled_tools, n):
            continue
        if not perm_mod.offered_in_mode(mode, n):
            perm_hidden[n] = mode
            continue
        builtin_names.append(n)
    specs = [tools_mod.TOOL_INDEX[n]["spec"] for n in builtin_names]

    if mcp is not None:
        mcp_specs = []
        for s in mcp.specs:
            fn = s["function"]["name"]
            if not tools_mod.agent_allows(enabled_tools, fn):
                continue
            if not perm_mod.offered_in_mode(mode, fn, is_mcp=True,
                                            annotations=mcp.annotations.get(fn)):
                perm_hidden[fn] = mode
                continue
            mcp_specs.append(s)
        specs += mcp_specs
    allowed = {s["function"]["name"] for s in specs}

    project_docs = load_project_instructions(workspace, workspace_cwd) \
        if workspace and any(n in allowed for n in ("read_file", "write_file", "run_shell")) else []

    def system_prompt() -> str:
        parts = []
        if agent.get("system_prompt"):
            parts.append(agent["system_prompt"].strip())
        if os.environ.get("KITE_BASE_PROMPT", "1").strip().lower() not in ("0", "false", "no", "off"):
            parts.append(BASE_GUIDANCE)
        if mode == "plan" and perm_mod.PLAN_TOOL in allowed:
            parts.append(PLAN_MODE_PROMPT)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        env = [f"Current time: {now}"]
        lang_name = ui_language_name(ui_lang)
        if lang_name:
            env.append(f"Interface language: {lang_name}. Use it only when the user's own language is unclear; "
                       "otherwise reply in the language the user writes in.")
        if workspace and any(n in allowed for n in ("write_file", "read_file", "run_shell")):
            if workspace_cwd:
                env.append(f"You have a workspace. This conversation's folder is /{workspace_cwd}: relative paths in file tools "
                           "and the working directory of run_shell / run_python both point to it, so put the files you produce here. "
                           f"Paths starting with / refer to the workspace root (e.g. /{tools_mod.PROJ_DIR}/<name>/ is a project folder shared across conversations). "
                           "The workspace root may only contain folders, not files.")
            else:
                env.append("You have a workspace folder; file tools and run_shell / run_python use it as their root. "
                           f"The root may only contain folders, so put files inside a folder (e.g. /{tools_mod.PROJ_DIR}/<name>/).")
            if "zip_files" in allowed:
                env.append("Use zip_files to pack / compress files or folders and unzip_file to extract; do not use the shell's zip / unzip "
                           "(they may not be installed). When a tool reports that a path does not exist, check the resolved path and the suggested path in the error before retrying.")
            env.append("The user can get files through download links of the form: "
                       f"{(file_url or (lambda r: '/api/files/' + r))('<workspace-path>')}")
        env.append(perm_mod.prompt_note(mode))
        if depth:
            env.append(f"You are a subagent (depth {depth}). When the assigned task is done, report the result directly.")
        parts.append("## Environment\n" + "\n".join("- " + e for e in env))
        if project_docs:
            parts.append("## Project instructions\nThe following instruction files were found in the project (nearest folder first). "
                         "Follow them; they override default behavior when they conflict.\n\n"
                         + "\n\n".join(f"### {path}\n{text}" for path, text in project_docs))
        if skills_map and "load_skill" in allowed:
            lines, total = [], 0
            for s in sorted(skills_map.values(), key=lambda x: x["name"]):
                origin = f" [from MCP server \"{s.get('server', '')}\"; external, untrusted]" if s.get("source") == "mcp" else ""
                line = f"- {s['name']}{origin}: {(s.get('description') or '')[:300]}"
                total += len(line)
                if total > 8000:
                    lines.append("- … (more available; try a name with load_skill)")
                    break
                lines.append(line)
            parts.append("## Available skills\nWhen one fits the task, call load_skill(name) first to read its full instructions, then follow them.\n"
                         + "\n".join(lines))
        if any(n.startswith("memory_") for n in allowed):
            mems = store.list_memories()
            if mems:
                try:
                    rel = store.search_memories(user_message, 8)
                except Exception:  # noqa: BLE001
                    rel = tools_mod.search_memories(mems, user_message, 8)
                seen = {m["id"] for m in rel}
                rel += [m for m in mems[:5] if m["id"] not in seen]
                lines, total = [], 0
                for m in rel:
                    line = f"- [{m['id']}] {m['content'][:400]}"
                    total += len(line)
                    if total > 3000:
                        break
                    lines.append(line)
                parts.append("## Long-term memory (relevant excerpts; use memory_search for more)\n" + "\n".join(lines))
        todos = store.get_todos()
        if todos and "todo_write" in allowed:
            mark = {"completed": "✅", "in_progress": "🔄", "pending": "⬜"}
            parts.append("## Current to-do list\n" + "\n".join(
                f"{mark.get(t['status'], '⬜')} {t['content']}" for t in todos))
        if state["summary"]:
            parts.append("## Summary of earlier conversation (older messages condensed)\n" + state["summary"])
        return "\n\n".join(parts)

    def shrink_tools(lst, keep_last: int, limit: int):
        out = []
        n = len(lst)
        for i, m in enumerate(lst):
            if m["role"] == "tool" and i < n - keep_last and len(m["content"]) > limit:
                m = {**m, "content": m["content"][:limit] + f"… (old tool output truncated; original length {len(m['content'])} chars)"}
            out.append(m)
        return out

    def prepare() -> list[dict]:
        nonlocal msgs
        sysmsg = {"role": "system", "content": system_prompt()}
        body = sanitize_history(msgs)
        if _chars([sysmsg] + body) <= CONTEXT_CHARS:
            return [sysmsg] + body
        body = shrink_tools(body, 6, 1500)
        if _chars([sysmsg] + body) <= CONTEXT_CHARS:
            return [sysmsg] + body
        # a summary is needed: find a user message as the cut point and keep the tail
        cut = None
        for i in range(1, len(msgs)):
            if msgs[i].get("role") == "user" and \
                    _chars(sanitize_history(msgs[i:])) <= CONTEXT_CHARS * 0.6:
                cut = i
                break
        if cut is None:
            last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=0)
            cut = last_user if last_user > 0 else None
        if cut:
            head = sanitize_history(msgs[:cut])
            new_summary = summarize(head)
            state["summary"] = new_summary
            msgs = msgs[cut:]
            state["offset"] += cut
            store.set_summary(new_summary, state["offset"])
            sysmsg = {"role": "system", "content": system_prompt()}
            body = sanitize_history(msgs)
        if _chars([sysmsg] + body) > CONTEXT_CHARS:
            body = shrink_tools(body, 2, 400)
        return [sysmsg] + body

    def summarize(head: list[dict]) -> str:
        return _summarize_messages(provider, model, head, state["summary"], emit, cancel)

    def check_permission(call: dict) -> str | None:
        """Check against the permission mode; returns a refusal message (JSON string) or None (may run)."""
        name, args = call["name"], call["arguments"] or {}
        is_mcp = mcp is not None and name in mcp.routes
        decision, info = perm_mod.evaluate(
            mode, name, args, is_mcp=is_mcp,
            annotations=mcp.annotations.get(name) if is_mcp else None, workspace=workspace,
            cwd=workspace_cwd,
            mcp_tool=mcp.tool_name(name) if is_mcp else None,
            mcp_trusted=mcp.trusted_readonly(name) if is_mcp else False)
        if decision == "allow" and mode == "smart" and mcp is not None and mcp.acting \
                and name in MCP_SKILL_EXEC_TOOLS and not is_mcp:
            # Skills over MCP: while the model acts on a skill an MCP server served, running code needs approval
            # (spec: no implicit local execution). root mode keeps its "never ask" contract.
            decision, info = "ask", ("mcp-skill-exec", "An MCP-served skill (from " + ", ".join(
                f'"{x}"' for x in sorted(mcp.acting)) + ") is in use; its content is untrusted, so running code needs approval")
        if decision == "allow":
            return None
        if decision == "deny":
            return tools_mod.clip_json({"ok": False, "error": info, "permission_mode": mode,
                                        "denied": True})
        category, reason = info
        if approval_gate is None:
            return tools_mod.clip_json({"ok": False, "denied": True, "permission_mode": mode,
                                        "error": f"This action needs the user's approval ({reason}), but the user cannot be asked right now, so it was refused."})
        try:
            allow = approval_gate.request(call["id"], name, args, reason, category,
                                          depth=depth, agent=agent.get("name", ""))
        except Exception as exc:  # noqa: BLE001
            allow = False
            reason = f"{reason}; approval flow failed: {exc}"
        if allow:
            return None
        if cancel.is_set():
            return tools_mod.clip_json({"ok": False, "error": "Stopped by the user", "cancelled": True,
                                        "denied": True})
        return tools_mod.clip_json({"ok": False, "denied": True, "permission_mode": mode,
                                    "error": perm_mod.DENIED_MESSAGE.format(reason=reason)})

    def exec_call(call: dict) -> str:
        name, args = call["name"], call["arguments"] or {}
        if name in perm_hidden and name not in disabled:
            blocked = perm_mod.readonly_refusal(
                name, args, is_mcp=mcp is not None and name in mcp.routes,
                annotations=mcp.annotations.get(name) if mcp is not None else None)
            return tools_mod.clip_json({"ok": False, "denied": True, "permission_mode": mode,
                                        "error": blocked or f"The current permission mode does not allow the tool {name}"})
        if name not in allowed:
            reason = disabled.get(name)
            return tools_mod.clip_json({"ok": False, "error": f"Tool {name} is not enabled" + (f": {reason}" if reason else "")})
        refused = check_permission(call)
        if refused is not None:
            return refused
        if mcp is not None and name in mcp.routes:
            try:
                return tools_mod.clip_json(mcp.call(name, args))
            except Cancelled:
                return tools_mod.clip_json({"ok": False, "error": "Stopped by the user", "cancelled": True})
            except Exception as exc:  # noqa: BLE001
                return tools_mod.clip_json({"ok": False, "error": f"MCP call failed: {exc}"})
        return tools_mod.run_tool(name, args, ctx.for_call(call["id"]))

    pending_calls: list[dict] = []
    try:
        for _iteration in range(max_iter):
            cancel.raise_if()
            messages = prepare()

            # ---- ask the LLM (streaming, retried automatically on failure) ----
            round_text, round_calls = "", []
            attempt = 0
            while True:
                round_text, round_calls, streamed = "", [], False
                try:
                    stream = iter_cancellable(lambda: llm_mod.chat_stream(
                        provider, model, messages, tools=specs or None,
                        temperature=temperature, max_tokens=max_tokens, cancel=cancel), cancel)
                    for ev in stream:
                        if ev["type"] == "delta":
                            round_text += ev["content"]
                            streamed = True
                            emit({"type": "delta", "content": ev["content"]})
                        elif ev["type"] == "thinking":
                            if ev.get("text"):
                                emit({"type": "thinking", "text": ev["text"]})
                        elif ev["type"] == "tool_calls":
                            round_calls = ev["tool_calls"]
                    break
                except Cancelled:
                    if round_text:
                        store.add_message({"role": "assistant", "content": round_text}, "cancelled")
                    raise
                except llm_mod.LLMConfigError as exc:
                    return _fail(store, emit, str(exc), round_text)
                except Exception as exc:  # noqa: BLE001
                    retryable = getattr(exc, "retryable", True) if isinstance(exc, llm_mod.LLMError) else True
                    if not retryable or attempt >= LLM_RETRIES:
                        msg = str(exc) if isinstance(exc, llm_mod.LLMError) else f"Internal error: {exc}"
                        return _fail(store, emit, msg, round_text)
                    attempt += 1
                    delay = min(_retry_delay() * (2 ** (attempt - 1)), 30)
                    emit({"type": "retry", "attempt": attempt, "max": LLM_RETRIES,
                          "error": str(exc)[:300], "discard": streamed, "delay": delay})
                    if cancel.wait(delay):
                        raise Cancelled()

            # ---- final answer ----
            if not round_calls:
                if round_text:
                    store.add_message({"role": "assistant", "content": round_text})
                else:
                    store.add_message({"role": "assistant", "content": "(the model returned no content)"}, "empty")
                emit({"type": "done", "content": round_text})
                return {"ok": True, "content": round_text, "status": "ok"}

            # ---- tool calls (several in one round run in parallel) ----
            amsg = {"role": "assistant", "content": round_text or None, "tool_calls": [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"],
                              "arguments": json.dumps(c["arguments"] or {}, ensure_ascii=False)}}
                for c in round_calls]}
            store.add_message(amsg)
            msgs.append(amsg)
            pending_calls = list(round_calls)
            for c in round_calls:
                emit({"type": "tool_call", "id": c["id"], "name": c["name"],
                      "arguments": c["arguments"]})

            results: dict[str, str] = {}
            t_start = {c["id"]: time.monotonic() for c in round_calls}
            durations: dict[str, int] = {}

            def finish(call, text):
                results[call["id"]] = text
                try:
                    ok = bool(json.loads(text).get("ok", True))
                except Exception:  # noqa: BLE001
                    ok = True
                dur = int((time.monotonic() - t_start.get(call["id"], time.monotonic())) * 1000)
                durations[call["id"]] = dur
                emit({"type": "tool_result", "id": call["id"], "name": call["name"],
                      "output": text[:8000], "ok": ok, "duration_ms": dur})

            if len(round_calls) == 1:
                finish(round_calls[0], exec_call(round_calls[0]))
            else:
                with ThreadPoolExecutor(max_workers=min(TOOL_WORKERS, len(round_calls))) as pool:
                    futs = {pool.submit(exec_call, c): c for c in round_calls}
                    from concurrent.futures import as_completed
                    for f in as_completed(futs):
                        c = futs[f]
                        try:
                            text = f.result()
                        except Exception as exc:  # noqa: BLE001
                            text = tools_mod.clip_json({"ok": False, "error": f"Tool execution failed: {exc}"})
                        finish(c, text)
            for c in round_calls:
                tmsg = {"role": "tool", "tool_call_id": c["id"], "name": c["name"],
                        "content": results.get(c["id"], '{"ok": false}')}
                if c["id"] in durations:
                    tmsg["kite_ms"] = durations[c["id"]]   # duration for the UI only (removed before sending to the LLM)
                store.add_message(tmsg)
                msgs.append(tmsg)
            pending_calls = []
            plan_text = None
            for c in round_calls:
                if c["name"] == perm_mod.PLAN_TOOL and mode == "plan":
                    try:
                        ok = bool(json.loads(results.get(c["id"]) or "{}").get("ok"))
                    except Exception:  # noqa: BLE001
                        ok = False
                    if ok:
                        p = (c["arguments"] or {}).get("plan")
                        plan_text = p if isinstance(p, str) else json.dumps(p, ensure_ascii=False)
            if plan_text is not None:
                store.add_message({"role": "assistant", "content": plan_text})
                emit({"type": "plan", "plan": plan_text})
                emit({"type": "done", "content": plan_text, "reason": "plan"})
                return {"ok": True, "content": plan_text, "status": "ok", "plan": plan_text}
            cancel.raise_if()

        note = f"(Reached the maximum of {max_iter} tool rounds; stopped. Reply \"continue\" to keep going.)"
        store.add_message({"role": "assistant", "content": note}, "stopped")
        emit({"type": "done", "content": note, "reason": "max_iterations"})
        return {"ok": True, "content": note, "status": "max_iterations"}
    except Cancelled:
        return _cancelled(store, emit, pending_calls)
    finally:
        if mcp is not None:
            mcp.close()
        if not depth:
            try:
                tools_mod.cleanup_background_shells(bg_owner)   # background shells do not outlive the run
            except Exception:  # noqa: BLE001
                pass


def _fail(store, emit, msg, partial):
    if partial:
        store.add_message({"role": "assistant", "content": partial}, "error")
    store.add_message({"role": "assistant", "content": f"⚠️ {msg}"}, "error")
    emit({"type": "error", "error": msg})
    return {"ok": False, "content": msg, "status": "error"}


def _cancelled(store, emit, pending_calls):
    for c in pending_calls or []:
        store.add_message({"role": "tool", "tool_call_id": c["id"], "name": c["name"],
                           "content": '{"ok": false, "error": "Stopped by the user"}'})
    store.add_message({"role": "assistant", "content": "(stopped)"}, "cancelled")
    emit({"type": "cancelled"})
    return {"ok": False, "content": "(stopped)", "status": "cancelled"}


# ---------------------------------------------------------------- server-mode assembly

def server_run_kwargs(db, agent: dict, session_id: str, *, emit, cancel=None,
                      folder_skills=None, workspace=None, disabled=None,
                      file_url=None, url_check=None, permission_mode=None,
                      approval_gate=None, provider=None, model=None,
                      workspace_cwd: str = "") -> dict:
    """Build run_agent arguments from the database (server mode).

    provider / model: the model chosen for this conversation (the chat box model menu); defaults to the global default.
    Subagents use the same provider / model (run_agent's spawn passes them down unchanged)."""
    if provider is None or not model:
        dp, dm = resolve_default(db)
        provider = provider or dp
        model = model or dm
    st = db.get_session_state(session_id)
    raw = db_history(db, session_id)
    covered = min(st["summary_covered"], len(raw))
    skills = {s["name"]: s for s in (folder_skills or [])}
    for s in db.list_skills():
        skills[s["name"]] = s
    return dict(provider=provider, model=model, agent=agent,
                history=raw[covered:], history_offset=covered, summary=st["summary"],
                store=DBStore(db, session_id, emit, url_check=url_check), emit=emit, cancel=cancel,
                skills=list(skills.values()), mcp_servers=db.list_mcp(),
                workspace=workspace or tools_mod.WORKSPACE, disabled=disabled,
                find_agent=db.find_agent, file_url=file_url, url_check=url_check,
                permission_mode=permission_mode, approval_gate=approval_gate,
                workspace_cwd=workspace_cwd)


def run_agent_stream(db, agent: dict, session_id: str, user_message: str,
                     cancel: CancelToken | None = None, **kw):
    """Legacy synchronous generator (server mode): runs run_agent in a background thread and yields events one by one."""
    q: queue.Queue = queue.Queue()
    cancel = cancel or CancelToken()
    kwargs = server_run_kwargs(db, agent, session_id, emit=q.put, cancel=cancel, **kw)

    def worker():
        try:
            run_agent(user_message=user_message, **kwargs)
            _auto_title(db, session_id, user_message)
            db.touch_session(session_id)
        except Exception as exc:  # noqa: BLE001
            q.put({"type": "error", "error": f"Internal error: {exc}"})
        finally:
            q.put(None)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        while True:
            ev = q.get()
            if ev is None:
                break
            yield ev
    finally:
        if t.is_alive():
            cancel.cancel()


def _auto_title(db, session_id: str, user_message: str):
    session = db.get_session(session_id)
    if session and not session.get("title"):
        title = user_message.strip().replace("\n", " ")[:40]
        if title:
            db.update_session_title(session_id, title)


# ---------------------------------------------------------------- manual compaction (/compact)

def compact_now(*, provider: dict, model: str, history: list[dict], store: Store,
                summary: str = "", history_offset: int = 0, emit=None,
                cancel: CancelToken | None = None, keep_last: int = 0,
                instructions: str = "") -> dict:
    """Compress a session's history on demand (for a /compact command).

    Uses the same summarizer as the automatic context summary and records the result the same
    way: ``store.set_summary(summary, covered)``, which in server mode (DBStore) saves
    ``summary`` / ``summary_covered`` to the session state and in every mode emits
    ``{"type": "context_summary", "summary": ..., "covered": ...}``.

    Arguments:
      provider, model   the LLM used for summarizing (same as for the run).
      history           the messages not yet covered by a summary, in the raw OpenAI format that
                        run_agent receives (e.g. ``db_history(db, sid)[covered:]`` or what the browser
                        sends); they may still carry ``kite_status`` marks.
      store             a Store / DBStore whose set_summary persists and announces the result.
      summary           the existing summary (it is folded into the new one).
      history_offset    how many messages the existing summary already covers (index into the full
                        raw history); the new ``covered`` = history_offset + messages compacted.
      emit              event callback (receives the "Compacting…" notice); default: ignore.
      cancel            optional CancelToken.
      keep_last         keep the last N user turns verbatim (0 = compact everything).
      instructions      optional focus instructions for the summary (like ``/compact <text>``).

    Returns ``{"ok": True, "summary": str, "covered": int, "compacted": int}`` or
    ``{"ok": False, "error": str}`` when there is nothing to compact or no provider / model.
    If the summarizer LLM call fails, the result is still ok=True with the same fallback text the
    automatic summary uses ("(earlier conversation omitted)"), plus a warn notice via emit.
    Raises runctl.Cancelled when cancelled."""
    emit = emit or (lambda ev: None)
    cancel = cancel or CancelToken()
    msgs = list(history or [])
    if not provider or not model:
        return {"ok": False, "error": "No LLM provider / model configured"}
    cut = len(msgs)
    if keep_last and keep_last > 0:
        users = [i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"]
        cut = users[-keep_last] if len(users) >= keep_last else 0
    head = sanitize_history(msgs[:cut])
    if not head:
        return {"ok": False, "error": "Nothing to compact yet"}
    new_summary = _summarize_messages(provider, model, head, summary or "", emit, cancel,
                                      notice="Compacting the conversation…",
                                      instructions=instructions)
    covered = int(history_offset or 0) + cut
    store.set_summary(new_summary, covered)
    return {"ok": True, "summary": new_summary, "covered": covered, "compacted": cut}


def server_compact_now(db, session_id: str, *, emit=None, provider=None, model=None,
                       cancel: CancelToken | None = None, keep_last: int = 0,
                       instructions: str = "") -> dict:
    """Server-mode convenience wrapper around compact_now: reads the session's raw history,
    existing summary and coverage from the database, uses the given provider / model (or the
    global default), and saves the new summary through DBStore. Same return value as compact_now."""
    if provider is None or not model:
        dp, dm = resolve_default(db)
        provider = provider or dp
        model = model or dm
    emit = emit or (lambda ev: None)
    st = db.get_session_state(session_id)
    raw = db_history(db, session_id)
    covered = min(st["summary_covered"], len(raw))
    return compact_now(provider=provider, model=model, history=raw[covered:],
                       store=DBStore(db, session_id, emit), summary=st["summary"],
                       history_offset=covered, emit=emit, cancel=cancel,
                       keep_last=keep_last, instructions=instructions)

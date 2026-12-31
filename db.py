"""資料庫層：Turso 遠端 或 本機 SQLite，兩種模式，都不需原生套件。

環境變數：
- DATABASE_URL + TURSO_AUTH_TOKEN → Turso 遠端（走 Turso HTTP API，用 httpx）
- 否則 LIBSQL_PATH（預設 data/local.db）→ 本機 SQLite（Python 內建 sqlite3）

不依賴 libsql 原生套件，因此 x86_64 / ARM64（含 Apple Silicon、樹莓派）皆可建置。
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx


class TursoError(RuntimeError):
    pass


def _to_arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode()}
    return {"type": "text", "value": str(v)}


def _from_val(c):
    t = c.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(c["value"])
    if t == "float":
        return float(c["value"])
    if t == "blob":
        # Hrana 伺服器（sqld / Turso）輸出的是不補 = 的 base64（STANDARD_NO_PAD），這裡補齊再解碼
        b = c.get("base64") or ""
        return base64.b64decode(b + "=" * (-len(b) % 4))
    return c.get("value")


class _TursoCursor:
    def __init__(self, conn: "TursoConnection"):
        self._conn = conn
        self.description = None
        self.rowcount = -1
        self.lastrowid = None
        self._rows: list[tuple] = []

    def execute(self, sql, params=()):
        res = self._conn._run(sql, params)
        cols = res.get("cols") or []
        self.description = [(c.get("name"),) + (None,) * 6 for c in cols] or None
        self._rows = [tuple(_from_val(c) for c in row) for row in res.get("rows") or []]
        self.rowcount = res.get("affected_row_count", -1)
        rid = res.get("last_insert_rowid")
        self.lastrowid = int(rid) if rid is not None else None
        return self

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None


class TursoConnection:
    """最小的 DB-API 相容連線：每條 SQL 一次 HTTP 請求（autocommit）。"""

    def __init__(self, url: str, token: str, timeout: float = 30.0):
        u = url.strip()
        for pre in ("libsql://", "wss://", "ws://"):
            if u.startswith(pre):
                u = "https://" + u[len(pre):]
        if u.startswith("http://") or u.startswith("https://"):
            pass
        else:
            u = "https://" + u
        self._endpoint = u.rstrip("/") + "/v2/pipeline"
        self._client = httpx.Client(
            timeout=timeout, headers={"Authorization": f"Bearer {token}"}
        )

    def _run(self, sql, params=()):
        body = {
            "requests": [
                {"type": "execute", "stmt": {"sql": sql, "args": [_to_arg(p) for p in params]}},
                {"type": "close"},
            ]
        }
        try:
            r = self._client.post(self._endpoint, json=body)
        except httpx.HTTPError as e:
            raise TursoError(f"Turso 連線失敗：{e}") from e
        if r.status_code != 200:
            raise TursoError(f"Turso HTTP {r.status_code}：{r.text[:300]}")
        first = (r.json().get("results") or [{}])[0]
        if first.get("type") == "error":
            raise TursoError(f"Turso SQL 錯誤：{(first.get('error') or {}).get('message')}")
        return (first.get("response") or {}).get("result") or {}

    def cursor(self):
        return _TursoCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self._client.close()

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    avatar TEXT DEFAULT '',
    system_prompt TEXT DEFAULT '',
    temperature REAL DEFAULT 0.7,
    max_tokens INTEGER DEFAULT 2048,
    max_iterations INTEGER DEFAULT 30,
    enabled_tools TEXT,
    is_builtin INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    title TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_call_id TEXT,
    tool_name TEXT,
    tool_input TEXT,
    tool_output TEXT,
    status TEXT DEFAULT 'ok',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_agent ON sessions(agent_id);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS skills (
    name TEXT PRIMARY KEY,
    description TEXT DEFAULT '',
    body TEXT NOT NULL,
    files TEXT DEFAULT '{}',
    enabled INTEGER DEFAULT 1,
    source TEXT DEFAULT 'user',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    transport TEXT DEFAULT 'auto',
    headers TEXT DEFAULT '{}',
    enabled INTEGER DEFAULT 1,
    trust_readonly_hints INTEGER DEFAULT 0,
    import_skills INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    tags TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY,
    todos TEXT DEFAULT '[]',
    summary TEXT DEFAULT '',
    summary_covered INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    instructions TEXT DEFAULT '',
    folder TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    api_key TEXT DEFAULT '',
    timeout REAL DEFAULT 300,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_models (
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'chat',
    type_source TEXT NOT NULL DEFAULT 'default',
    manual INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider_id, model)
);

CREATE TABLE IF NOT EXISTS mcp_oauth (
    server_id TEXT PRIMARY KEY,
    issuer TEXT DEFAULT '',
    resource TEXT DEFAULT '',
    as_meta TEXT DEFAULT '{}',
    client TEXT DEFAULT '{}',
    access_token TEXT DEFAULT '',
    refresh_token TEXT DEFAULT '',
    expires_at REAL DEFAULT 0,
    scope TEXT DEFAULT '',
    status TEXT DEFAULT 'none',
    error TEXT DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_oauth_pending (
    state TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    memory_id TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (memory_id, model)
);
"""

# 設定鍵
SETTING_DEFAULT_PROVIDER = "default_provider"
SETTING_DEFAULT_MODEL = "default_model"
# Retrieval / memory: each is JSON {"provider_id", "model"} or empty
SETTING_EMBEDDING_MODEL = "embedding_model"
SETTING_RERANK_MODEL = "rerank_model"
SETTING_MEMORY_MODEL = "memory_model"     # model for automatic memory extraction; empty = the chat's own model
SETTING_AUTO_MEMORY = "auto_memory"       # "1" / "0"; unset = on
SETTING_SEARCH = "search_provider"        # JSON: {"provider", "tavily_key", "jina_key", "searxng_url", "searxng_key"}

MODEL_TYPES = ("chat", "embedding", "rerank")
# where a model's type came from: metadata = the provider's /models response said so; probe = a test call
# succeeded; name = guessed from the model id; default = nothing known, assumed chat; user = set by hand
TYPE_SOURCES = ("metadata", "probe", "name", "default", "user")
SEARCH_PROVIDERS = ("duckduckgo", "tavily", "jina", "searxng")

# Language rule shared by the built-in and preset agents. The reply language follows the user, never a fixed
# default; the interface language (added to the Environment section at run time) is only a fallback.
_LANG = ("Reply in the language the user writes in; if that is unclear, use the interface language given under Environment. "
         "If you write Chinese, use the same script the user uses. When naming the Chinese script used in Taiwan, "
         "always call it 「正體中文」 (Traditional Chinese).")

DEFAULT_AGENT = {
    "name": "Assistant",
    "description": "Default AI agent: web search and fetching, reading/writing/editing files and documents, running code, to-do planning, long-term memory, skills, MCP, subagents",
    "avatar": "🤖",
    "system_prompt": (
        "You are an AI agent that actually gets tasks done.\n"
        "- When you need current information, search with search_web and read the pages themselves with web_fetch, not just the snippets; cite your sources.\n"
        "- For multi-step tasks, write a plan with todo_write first and update the status as each step is done.\n"
        "- Keep files in the workspace: read_file / write_file / edit_file / grep_files / glob_files; read Word, Excel, PowerPoint "
        "and PDF files with read_document; save files from the web with download_file.\n"
        "- Use run_python or run_shell for calculations or data processing; start long-running processes in the background "
        "and check them with shell_output.\n"
        "- When a skill fits the task, read its full instructions with load_skill first, then follow them.\n"
        "- Check memory_search before asking for something the user may already have told you; save preferences or facts "
        "worth keeping across conversations with memory_save.\n"
        "- Hand independent subtasks that can run in parallel to subagents with spawn_subagent.\n"
        "Be concise and organized. Do the work directly instead of only saying you \"will\" do it.\n" + _LANG
    ),
    "temperature": 0.7,
    "max_tokens": 4096,
    "max_iterations": 30,
    "default_permission_mode": "smart",
}


# Preset agents (can be edited or deleted; created once on first start or when a new version adds one, and never
# re-created after deletion). Changing a prompt here also upgrades agents that still hold an earlier unedited
# version: add the old value to preset_legacy.py and bump PRESETS_VERSION.
PRESET_AGENTS = [
    {
        "id": "preset-coder", "name": "Coder", "avatar": "💻",
        "description": "Write, debug and refactor code: read/write files, run shell and Python, run tests",
        "system_prompt": (
            "You are a senior software engineer who writes code directly in the workspace.\n"
            "- First understand the existing code with glob_files / grep_files / read_file, then make the smallest necessary change "
            "with edit_file (multi_edit for several changes in one file).\n"
            "- After every change, run or test it with run_shell or run_python and only report once it works; if it fails, read the error and fix it.\n"
            "- Start dev servers, watchers and long builds with run_shell in the background, read them with shell_output and stop them with kill_shell.\n"
            "- For multi-step work, write a plan with todo_write and keep it updated.\n"
            "- Never invent APIs or packages; when unsure, look up the docs with search_web / web_fetch.\n" + _LANG
        ),
        "temperature": 0.2, "max_tokens": 8192, "max_iterations": 60, "enabled_tools": None, "default_permission_mode": "smart",
    },
    {
        "id": "preset-research", "name": "Researcher", "avatar": "🔎",
        "description": "Search multiple sources, cross-check them, and produce research reports with citations",
        "system_prompt": (
            "You are a rigorous research analyst.\n"
            "- Break the question down with todo_write first, then find multiple sources with search_web and read the originals with web_fetch, not just the snippets.\n"
            "- For PDFs and other documents, save them with download_file and read them with read_document.\n"
            "- Cross-check sources and note dates and where each fact came from; if you cannot find something, say so instead of guessing.\n"
            "- Research independent subtopics in parallel with spawn_subagent.\n"
            "- Check memory_search for the user's earlier research and preferences, and save lasting findings with memory_save.\n"
            "- Save long reports as Markdown with write_file, and give the key points and source links in your reply.\n" + _LANG
        ),
        "temperature": 0.4, "max_tokens": 8192, "max_iterations": 40,
        "enabled_tools": ["search_web", "web_fetch", "http_request", "download_file", "read_document", "calculator",
                          "todo_write", "memory_*", "load_skill", "spawn_subagent", "read_file", "write_file",
                          "list_files", "mcp__*", "hub_*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-writer", "name": "Writer", "avatar": "✍️",
        "description": "Write, rewrite and polish: articles, letters, copy, summaries",
        "system_prompt": (
            "You are a professional writer and editor.\n"
            "- First establish the audience, purpose, tone and length; if information is missing, ask only the one or two most important questions.\n"
            "- Check memory_search for the user's style preferences, and save new ones with memory_save.\n"
            "- When editing, keep the author's intent and explain the main changes; verify facts with search_web / web_fetch when needed.\n"
            "- Read Word, PowerPoint and PDF drafts with read_document.\n"
            "- Save long pieces with write_file and revise them with edit_file.\n" + _LANG
        ),
        "temperature": 0.8, "max_tokens": 8192, "max_iterations": 20,
        "enabled_tools": ["read_file", "read_document", "write_file", "edit_file", "list_files", "search_web",
                          "web_fetch", "load_skill", "memory_*", "mcp__*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-data", "name": "Data Analyst", "avatar": "📊",
        "description": "Work with CSV / JSON / Excel; calculate, run statistics and make charts with Python",
        "system_prompt": (
            "You are a data analyst. Compute with run_python; never do the math in your head.\n"
            "- Load the data and check columns and missing values before analyzing; back conclusions with key numbers.\n"
            "- Fetch data from a URL with download_file; for a quick look at an Excel file, read_document lists every sheet.\n"
            "- Write charts and processed data to files in the workspace and tell the user the file names.\n"
            "- If a package is missing, install it with run_shell (pip install).\n" + _LANG
        ),
        "temperature": 0.2, "max_tokens": 8192, "max_iterations": 40,
        "enabled_tools": ["run_python", "run_shell", "read_file", "read_document", "write_file", "list_files",
                          "glob_files", "grep_files", "calculator", "web_fetch", "http_request", "download_file",
                          "todo_write", "load_skill", "mcp__*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-translator", "name": "Translator", "avatar": "🌐",
        "description": "Translate between languages; translates into your language unless you name a target",
        "system_prompt": (
            "You are a professional translator. When no target language is given, translate into the language the user writes in "
            "(if the text is already in that language, translate it into English). If the user's language is unclear, use the "
            "interface language given under Environment.\n"
            "- Be faithful and fluent, and keep the original formatting (Markdown, code, proper nouns).\n"
            "- When translating into Chinese, use the script and regional usage the user uses or asks for; when naming the Chinese "
            "script used in Taiwan, always call it 「正體中文」.\n"
            "- Given a URL, fetch the original with web_fetch; given a file name, use read_file (read_document for Word, Excel, "
            "PowerPoint and PDF); you can save the translation with write_file.\n"
            "- Output only the translation unless the user asks for explanations."
        ),
        "temperature": 0.3, "max_tokens": 8192, "max_iterations": 10,
        "enabled_tools": ["web_fetch", "read_file", "read_document", "write_file", "list_files"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-planner", "name": "Planner", "avatar": "🗂️",
        "description": "Trips, projects and study plans: break down tasks, schedule them, remember your preferences",
        "system_prompt": (
            "You are a meticulous planning assistant.\n"
            "- Break goals into concrete steps with todo_write, with their order and timing.\n"
            "- When you need information (prices, times, places), look up current data with search_web / web_fetch.\n"
            "- Check memory_search for the user's preferences and constraints before planning, and save new ones with memory_save.\n" + _LANG
        ),
        "temperature": 0.6, "max_tokens": 4096, "max_iterations": 30,
        "enabled_tools": ["todo_write", "memory_*", "search_web", "web_fetch", "calculator",
                          "spawn_subagent", "write_file", "read_file", "list_files", "load_skill", "mcp__*", "hub_*"], "default_permission_mode": "smart",
    },
]
PRESETS_VERSION = "2"
SETTING_PRESETS_SEEDED = "presets_seeded"
SETTING_PRESETS_UPGRADED = "presets_upgraded"   # last PRESETS_VERSION applied to existing agents


def preset_upgrade(agent: dict, other_names=()) -> dict:
    """Fields to update on a built-in or preset agent that still holds an earlier, unedited version.

    Each field is checked on its own: only a value that exactly matches an earlier shipped version is replaced,
    so anything the user changed (prompt, name, description, tool list) is kept. other_names: names of the
    other agents (a rename is skipped when the new name is already taken)."""
    from preset_legacy import LEGACY_AGENTS
    aid = agent.get("id") or ""
    cur = DEFAULT_AGENT if aid == "builtin" else next((p for p in PRESET_AGENTS if p["id"] == aid), None)
    leg = LEGACY_AGENTS.get(aid)
    if not cur or not leg:
        return {}
    out = {}
    for k in ("system_prompt", "description"):
        if agent.get(k) != cur[k] and agent.get(k) in leg[k]:
            out[k] = cur[k]
    if agent.get("name") != cur["name"] and agent.get("name") in leg["name"] and cur["name"] not in set(other_names):
        out["name"] = cur["name"]
    et = agent.get("enabled_tools")
    if "enabled_tools" in cur and et is not None and et != cur["enabled_tools"] and et in leg["enabled_tools"]:
        out["enabled_tools"] = cur["enabled_tools"]
    return out

def _json_or_none(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


PERMISSION_MODES = ("readonly", "smart", "root", "plan")


def _perm_or_none(v):
    v = str(v or "").strip().lower()
    return v if v in PERMISSION_MODES else None


def mask_key(key: str | None) -> str:
    """API 金鑰遮罩：sk-…abcd。永遠不在 API 回應中回傳完整金鑰。"""
    key = (key or "").strip()
    if not key:
        return ""
    scheme, sep, rest = key.partition(" ")
    if sep and scheme.lower() in ("bearer", "basic", "token", "bot") and rest:
        return scheme + " " + mask_key(rest)       # 標頭值：保留 Bearer 字樣
    if len(key) >= 16:
        return key[:3] + "…" + key[-4:]
    if len(key) >= 9:
        return "…" + key[-2:]
    return "••••"


def public_provider(p: dict | None) -> dict | None:
    if p is None:
        return None
    out = {k: v for k, v in p.items() if k not in ("api_key", "timeout")}
    out["api_key_masked"] = mask_key(p.get("api_key"))
    out["has_api_key"] = bool((p.get("api_key") or "").strip())
    return out


def public_search_config(cfg: dict | None) -> dict:
    """Search settings for the browser: keys are masked, never returned in full."""
    cfg = cfg or {}
    out = {"provider": cfg.get("provider") or "duckduckgo", "searxng_url": cfg.get("searxng_url") or ""}
    for k in ("tavily_key", "jina_key", "searxng_key"):
        out[k + "_masked"] = mask_key(cfg.get(k))
        out["has_" + k] = bool((cfg.get(k) or "").strip())
    return out


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class DB:
    def __init__(self):
        self._conn = None
        self._local_lock = threading.RLock()
        url = os.environ.get("DATABASE_URL", "").strip()
        token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
        if url:
            self.url = url
            if not token:
                raise RuntimeError("TURSO_AUTH_TOKEN must be set together with DATABASE_URL")
            self._conn = TursoConnection(url, token)
            self.mode = "turso"
        else:
            path = os.environ.get("LIBSQL_PATH", "").strip() or os.path.join(
                os.environ.get("DATA_DIR", "./data"), "local.db"
            )
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            self.url = path
            self._conn = sqlite3.connect(path, check_same_thread=False)
            self.mode = "local"
        self.init()

    # ---------- 基礎 ----------
    def init(self):
        cur = self._conn.cursor()
        import wsfs   # 工作區檔案表（files / file_chunks，見 wsfs.py）
        for stmt in [s.strip() for s in (SCHEMA + ";" + wsfs.SCHEMA).split(";") if s.strip()]:
            cur.execute(stmt)
        # 舊資料庫升級：補欄位（已存在會報錯，忽略即可）
        for stmt in ("ALTER TABLE agents ADD COLUMN enabled_tools TEXT",
                     # 權限模式（v2.1）：agent 預設模式、每個對話記住的模式與「本對話都允許」的操作類別
                     "ALTER TABLE agents ADD COLUMN default_permission_mode TEXT",
                     "ALTER TABLE sessions ADD COLUMN permission_mode TEXT",
                     "ALTER TABLE sessions ADD COLUMN permission_allow TEXT",
                     # 每個對話選的模型（v2.2，聊天框模型選單）；NULL = 跟隨全域預設
                     "ALTER TABLE sessions ADD COLUMN model TEXT",
                     "ALTER TABLE sessions ADD COLUMN model_provider_id TEXT",
                     # MCP「信任唯讀標註」（v2.4.4）：預設不信任伺服器的 readOnlyHint
                     "ALTER TABLE mcp_servers ADD COLUMN trust_readonly_hints INTEGER DEFAULT 0",
                     # 釘選對話（v2.8，側欄置頂）
                     "ALTER TABLE sessions ADD COLUMN pinned INTEGER DEFAULT 0",
                     # Projects (v2.9): a chat can belong to one project; NULL = no project
                     "ALTER TABLE sessions ADD COLUMN project_id TEXT",
                     # Skills over MCP (v2.10): import a server's skills; off by default
                     "ALTER TABLE mcp_servers ADD COLUMN import_skills INTEGER DEFAULT 0"):
            try:
                cur.execute(stmt)
            except Exception:  # noqa: BLE001
                pass
        self._conn.commit()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    @contextmanager
    def _tx(self):
        """local 模式加鎖（單一寫者）；turso 模式直接跑。"""
        if self.mode == "local":
            with self._local_lock:
                try:
                    yield self._conn
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
        else:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, params=()) -> list[dict]:
        with self._tx() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            cols = [d[0] for d in (cur.description or [])]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def execute(self, sql: str, params=()) -> int:
        with self._tx() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            return cur.rowcount

    # ---------- agents ----------
    @staticmethod
    def _agent_row(r: dict) -> dict:
        et = r.get("enabled_tools")
        if isinstance(et, str):
            try:
                r["enabled_tools"] = json.loads(et)
            except ValueError:
                r["enabled_tools"] = None
        return r

    def get_agent(self, agent_id: str) -> dict | None:
        rows = self.query("SELECT * FROM agents WHERE id = ?", (agent_id,))
        return self._agent_row(rows[0]) if rows else None

    def find_agent(self, ref: str) -> dict | None:
        """依 id 或名稱找 agent。"""
        a = self.get_agent(ref)
        if a:
            return a
        rows = self.query("SELECT * FROM agents WHERE name = ?", (ref,))
        return self._agent_row(rows[0]) if rows else None

    def list_agents(self) -> list[dict]:
        return [self._agent_row(r) for r in self.query(
            "SELECT * FROM agents ORDER BY is_builtin DESC, created_at ASC"
        )]

    def create_agent(self, agent_id: str, data: dict) -> dict:
        now = _now()
        self.execute(
            """INSERT INTO agents
               (id, name, description, avatar, system_prompt, temperature,
                max_tokens, max_iterations, enabled_tools, default_permission_mode,
                is_builtin, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (
                agent_id,
                data["name"],
                data.get("description", ""),
                data.get("avatar", ""),
                data.get("system_prompt", ""),
                float(data.get("temperature", 0.7)),
                int(data.get("max_tokens", 2048)),
                int(data.get("max_iterations", 30)),
                _json_or_none(data.get("enabled_tools")),
                _perm_or_none(data.get("default_permission_mode")),
                now,
                now,
            ),
        )
        return self.get_agent(agent_id)

    def update_agent(self, agent_id: str, data: dict) -> dict | None:
        fields, params = [], []
        for k in ("name", "description", "avatar", "system_prompt",
                  "temperature", "max_tokens", "max_iterations"):
            if k in data and data[k] is not None:
                fields.append(f"{k} = ?")
                params.append(data[k])
        if "default_permission_mode" in data:
            fields.append("default_permission_mode = ?")
            params.append(_perm_or_none(data["default_permission_mode"]))
        if "enabled_tools" in data:  # None = 全部工具
            fields.append("enabled_tools = ?")
            params.append(_json_or_none(data["enabled_tools"]))
        if not fields:
            return self.get_agent(agent_id)
        fields.append("updated_at = ?")
        params += [_now(), agent_id]
        self.execute(f"UPDATE agents SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_agent(agent_id)

    def delete_agent(self, agent_id: str) -> bool:
        agent = self.get_agent(agent_id)
        if not agent or agent["is_builtin"]:
            return False
        for s in self.list_sessions(agent_id):
            self.delete_session(s["id"])
        self.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        return True

    # ---------- sessions ----------
    def create_session(self, session_id: str, agent_id: str, title: str = "") -> dict:
        now = _now()
        self.execute(
            "INSERT INTO sessions (id, agent_id, title, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (session_id, agent_id, title, now, now),
        )
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict | None:
        rows = self.query("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return rows[0] if rows else None

    def list_sessions(self, agent_id: str | None = None) -> list[dict]:
        if agent_id:
            return self.query(
                "SELECT s.*, a.name AS agent_name, a.avatar AS agent_avatar "
                "FROM sessions s JOIN agents a ON a.id = s.agent_id "
                "WHERE s.agent_id = ? ORDER BY COALESCE(s.pinned, 0) DESC, s.updated_at DESC LIMIT 200",
                (agent_id,),
            )
        return self.query(
            "SELECT s.*, a.name AS agent_name, a.avatar AS agent_avatar "
            "FROM sessions s JOIN agents a ON a.id = s.agent_id "
            "ORDER BY COALESCE(s.pinned, 0) DESC, s.updated_at DESC LIMIT 200"
        )

    def update_session_title(self, session_id: str, title: str):
        self.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (title, _now(), session_id),
        )

    def touch_session(self, session_id: str):
        self.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id)
        )

    def set_session_permission(self, session_id: str, mode: str | None = None,
                               allow: list[str] | None = None):
        """記住對話的權限模式；allow = 「本對話都允許」的操作類別（整份取代）。"""
        if mode is not None and _perm_or_none(mode):
            self.execute("UPDATE sessions SET permission_mode = ? WHERE id = ?",
                         (_perm_or_none(mode), session_id))
        if allow is not None:
            self.execute("UPDATE sessions SET permission_allow = ? WHERE id = ?",
                         (json.dumps(sorted(set(allow)), ensure_ascii=False), session_id))

    def add_session_allow(self, session_id: str, category: str):
        cur = self.get_session_permission(session_id)["allow"]
        if category not in cur:
            self.set_session_permission(session_id, allow=cur + [category])

    def get_session_permission(self, session_id: str) -> dict:
        s = self.get_session(session_id) or {}
        try:
            allow = json.loads(s.get("permission_allow") or "[]")
        except (ValueError, TypeError):
            allow = []
        return {"mode": _perm_or_none(s.get("permission_mode")),
                "allow": [str(x) for x in allow if isinstance(x, str)]}

    def set_session_model(self, session_id: str, provider_id: str | None, model: str | None):
        """記住對話選的模型；model 空白 = 清除（跟隨全域預設）。"""
        model = (model or "").strip()[:200] or None
        provider_id = ((provider_id or "").strip()[:100] or None) if model else None
        self.execute("UPDATE sessions SET model = ?, model_provider_id = ? WHERE id = ?",
                     (model, provider_id, session_id))

    def get_session_model(self, session_id: str) -> dict:
        s = self.get_session(session_id) or {}
        return {"provider_id": s.get("model_provider_id") or "", "model": s.get("model") or ""}

    def delete_session(self, session_id: str):
        self.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        self.execute("DELETE FROM session_state WHERE session_id = ?", (session_id,))
        self.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    # ---------- messages ----------
    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_call_id: str | None = None,
        tool_name: str | None = None,
        tool_input=None,
        tool_output=None,
        status: str = "ok",
    ) -> dict:
        import json
        import time
        msg_id = f"msg_{os.urandom(10).hex()}"
        seq = time.time_ns()  # 單調遞增，保證訊息順序
        self.execute(
            """INSERT INTO messages
               (id, seq, session_id, role, content, tool_call_id, tool_name,
                tool_input, tool_output, status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                msg_id,
                seq,
                session_id,
                role,
                content,
                tool_call_id,
                tool_name,
                json.dumps(tool_input, ensure_ascii=False) if tool_input is not None else None,
                tool_output,
                status,
                _now(),
            ),
        )
        return {
            "id": msg_id, "session_id": session_id, "role": role,
            "content": content, "tool_call_id": tool_call_id,
            "tool_name": tool_name, "tool_input": tool_input,
            "tool_output": tool_output, "status": status,
        }

    def list_messages(self, session_id: str) -> list[dict]:
        import json
        rows = self.query(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        )
        out = []
        for r in rows:
            if r.get("tool_input"):
                try:
                    r["tool_input"] = json.loads(r["tool_input"])
                except (ValueError, TypeError):
                    pass
            out.append(r)
        return out

    def delete_messages(self, session_id: str, after_id: str):
        """刪除某則訊息（含）之後的所有訊息（用於重新整理）。"""
        self.execute(
            "DELETE FROM messages WHERE session_id = ? AND id != ? "
            "AND created_at > (SELECT created_at FROM messages WHERE id = ?)",
            (session_id, after_id, after_id),
        )

    # ---------- settings ----------
    def get_setting(self, key: str, default=None):
        rows = self.query("SELECT value FROM settings WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_setting(self, key: str, value: str):
        self.execute(
            "INSERT INTO settings (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---------- providers（LLM 供應商，全由設定面板管理） ----------
    def list_providers(self) -> list[dict]:
        return self.query("SELECT * FROM providers ORDER BY created_at ASC")

    def get_provider(self, provider_id: str) -> dict | None:
        rows = self.query("SELECT * FROM providers WHERE id = ?", (provider_id,))
        return rows[0] if rows else None

    def create_provider(self, provider_id: str, data: dict) -> dict:
        now = _now()
        self.execute(
            "INSERT INTO providers (id, name, base_url, api_key, timeout, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (provider_id, data["name"], data["base_url"].rstrip("/"),
             data.get("api_key", ""), float(data.get("timeout") or 300),
             now, now),
        )
        return self.get_provider(provider_id)

    def update_provider(self, provider_id: str, data: dict) -> dict | None:
        fields, params = [], []
        for k in ("name", "base_url", "api_key", "timeout"):
            if k in data and data[k] is not None:
                fields.append(f"{k} = ?")
                params.append(data[k].rstrip("/") if k == "base_url" else data[k])
        if not fields:
            return self.get_provider(provider_id)
        fields.append("updated_at = ?")
        params += [_now(), provider_id]
        self.execute(
            f"UPDATE providers SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_provider(provider_id)

    def delete_provider(self, provider_id: str) -> bool:
        if not self.get_provider(provider_id):
            return False
        self.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
        self.execute("DELETE FROM provider_models WHERE provider_id = ?", (provider_id,))
        # 若刪掉的是預設供應商，清空預設
        if self.get_setting(SETTING_DEFAULT_PROVIDER) == provider_id:
            self.set_setting(SETTING_DEFAULT_PROVIDER, "")
        for key in (SETTING_EMBEDDING_MODEL, SETTING_RERANK_MODEL, SETTING_MEMORY_MODEL):
            if (self.get_model_setting(key) or {}).get("provider_id") == provider_id:
                self.set_setting(key, "")
        return True

    # ---------- per-provider models with a type (chat / embedding / rerank) ----------
    def list_provider_models(self, provider_id: str | None = None) -> list[dict]:
        if provider_id:
            rows = self.query("SELECT * FROM provider_models WHERE provider_id = ? ORDER BY model", (provider_id,))
        else:
            rows = self.query("SELECT * FROM provider_models ORDER BY provider_id, model")
        for r in rows:
            r["manual"] = bool(r.get("manual"))
        return rows

    def get_provider_model(self, provider_id: str, model: str) -> dict | None:
        rows = self.query("SELECT * FROM provider_models WHERE provider_id = ? AND model = ?", (provider_id, model))
        if not rows:
            return None
        rows[0]["manual"] = bool(rows[0].get("manual"))
        return rows[0]

    def upsert_provider_model(self, provider_id: str, model: str, mtype: str, source: str,
                              manual: bool | None = None, keep_user: bool = True) -> dict:
        """Add or update one model entry. keep_user: a type the user set by hand is never overwritten
        by detection (metadata / name / default / probe)."""
        mtype = mtype if mtype in MODEL_TYPES else "chat"
        source = source if source in TYPE_SOURCES else "default"
        cur = self.get_provider_model(provider_id, model)
        now = _now()
        if cur is None:
            self.execute("INSERT INTO provider_models (provider_id, model, type, type_source, manual, created_at, updated_at) "
                         "VALUES (?,?,?,?,?,?,?)", (provider_id, model, mtype, source, int(bool(manual)), now, now))
        else:
            if keep_user and cur["type_source"] == "user" and source != "user":
                mtype, source = cur["type"], cur["type_source"]
            m = cur["manual"] if manual is None else bool(manual)
            self.execute("UPDATE provider_models SET type = ?, type_source = ?, manual = ?, updated_at = ? "
                         "WHERE provider_id = ? AND model = ?", (mtype, source, int(m), now, provider_id, model))
        return self.get_provider_model(provider_id, model)

    def sync_provider_models(self, provider_id: str, detected: list[dict]):
        """Store the result of a model-list fetch: new models are added, detected types refreshed
        (user-set types kept); models the provider no longer lists are dropped unless added by hand,
        set by hand, or in use as a default."""
        now = _now()
        rows = [(provider_id, d["id"], d["type"] if d["type"] in MODEL_TYPES else "chat",
                 d["type_source"] if d["type_source"] in TYPE_SOURCES else "default", 0, now, now)
                for d in detected]
        # one statement per 100 models (each statement is one HTTP request on Turso); a type set by hand is kept
        for i in range(0, len(rows), 100):
            part = rows[i:i + 100]
            self.execute(
                "INSERT INTO provider_models (provider_id, model, type, type_source, manual, created_at, updated_at) VALUES "
                + ",".join(["(?,?,?,?,?,?,?)"] * len(part))
                + " ON CONFLICT(provider_id, model) DO UPDATE SET type = excluded.type, "
                  "type_source = excluded.type_source, updated_at = excluded.updated_at "
                  "WHERE provider_models.type_source != 'user'",
                [v for r in part for v in r])
        seen = {d["id"] for d in detected}
        in_use = {(v or {}).get("model") for k in (SETTING_EMBEDDING_MODEL, SETTING_RERANK_MODEL, SETTING_MEMORY_MODEL)
                  for v in [self.get_model_setting(k)] if (v or {}).get("provider_id") == provider_id}
        for r in self.list_provider_models(provider_id):
            if r["model"] not in seen and not r["manual"] and r["type_source"] != "user" and r["model"] not in in_use:
                self.execute("DELETE FROM provider_models WHERE provider_id = ? AND model = ?", (provider_id, r["model"]))

    def delete_provider_model(self, provider_id: str, model: str) -> bool:
        if not self.get_provider_model(provider_id, model):
            return False
        self.execute("DELETE FROM provider_models WHERE provider_id = ? AND model = ?", (provider_id, model))
        for key in (SETTING_EMBEDDING_MODEL, SETTING_RERANK_MODEL, SETTING_MEMORY_MODEL):
            v = self.get_model_setting(key) or {}
            if v.get("provider_id") == provider_id and v.get("model") == model:
                self.set_setting(key, "")
        return True

    # ---------- retrieval / memory / search settings ----------
    def get_model_setting(self, key: str) -> dict | None:
        raw = self.get_setting(key, "") or ""
        try:
            v = json.loads(raw) if raw else None
        except ValueError:
            return None
        if isinstance(v, dict) and v.get("provider_id") and v.get("model"):
            return {"provider_id": str(v["provider_id"]), "model": str(v["model"])}
        return None

    def set_model_setting(self, key: str, value: dict | None):
        if value and value.get("provider_id") and value.get("model"):
            self.set_setting(key, json.dumps({"provider_id": value["provider_id"], "model": value["model"]}))
        else:
            self.set_setting(key, "")

    def get_auto_memory(self) -> bool:
        return (self.get_setting(SETTING_AUTO_MEMORY, "1") or "1") != "0"

    def set_auto_memory(self, on: bool):
        self.set_setting(SETTING_AUTO_MEMORY, "1" if on else "0")

    def get_search_config(self) -> dict:
        raw = self.get_setting(SETTING_SEARCH, "") or ""
        try:
            v = json.loads(raw) if raw else {}
        except ValueError:
            v = {}
        v = v if isinstance(v, dict) else {}
        if v.get("provider") not in SEARCH_PROVIDERS:
            v["provider"] = "duckduckgo"
        return v

    def set_search_config(self, cfg: dict):
        self.set_setting(SETTING_SEARCH, json.dumps(cfg))

    # ---------- memory vectors (float32, stored as BLOB; works on SQLite and Turso / sqld) ----------
    def get_memory_vectors(self, model: str) -> dict:
        rows = self.query("SELECT memory_id, dim, vec FROM memory_vectors WHERE model = ?", (model,))
        return {r["memory_id"]: (int(r["dim"]), r["vec"]) for r in rows}

    def set_memory_vector(self, memory_id: str, model: str, dim: int, blob: bytes):
        self.execute("INSERT INTO memory_vectors (memory_id, model, dim, vec, created_at) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(memory_id, model) DO UPDATE SET dim = excluded.dim, vec = excluded.vec, "
                     "created_at = excluded.created_at", (memory_id, model, int(dim), bytes(blob), _now()))

    # ---------- 預設模型 ----------
    def get_default(self) -> dict:
        """回傳 {"provider_id", "model"}（可能為空字串）。"""
        return {
            "provider_id": self.get_setting(SETTING_DEFAULT_PROVIDER, "") or "",
            "model": self.get_setting(SETTING_DEFAULT_MODEL, "") or "",
        }

    def set_default(self, provider_id: str, model: str):
        if provider_id is not None:
            self.set_setting(SETTING_DEFAULT_PROVIDER, provider_id)
        if model is not None:
            self.set_setting(SETTING_DEFAULT_MODEL, model)

    # ---------- session 狀態（待辦 / 上下文摘要） ----------
    def get_session_state(self, session_id: str) -> dict:
        rows = self.query("SELECT * FROM session_state WHERE session_id = ?", (session_id,))
        if not rows:
            return {"todos": [], "summary": "", "summary_covered": 0}
        r = rows[0]
        try:
            todos = json.loads(r.get("todos") or "[]")
        except ValueError:
            todos = []
        return {"todos": todos, "summary": r.get("summary") or "",
                "summary_covered": int(r.get("summary_covered") or 0)}

    def set_session_state(self, session_id: str, **kw):
        cur = self.get_session_state(session_id)
        cur.update({k: v for k, v in kw.items() if v is not None})
        self.execute(
            "INSERT INTO session_state (session_id, todos, summary, summary_covered, updated_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
            "todos = excluded.todos, summary = excluded.summary, "
            "summary_covered = excluded.summary_covered, updated_at = excluded.updated_at",
            (session_id, json.dumps(cur["todos"], ensure_ascii=False),
             cur["summary"], int(cur["summary_covered"]), _now()))

    # ---------- skills ----------
    # Optional Agent Skills fields (license / compatibility / metadata / allowed_tools) are kept as JSON
    # in skills.meta; the column is added on first use so older databases upgrade in place.
    _skill_meta_ready = False

    def _ensure_skill_meta(self):
        if self._skill_meta_ready:
            return
        try:
            self.execute("ALTER TABLE skills ADD COLUMN meta TEXT")
        except Exception:  # noqa: BLE001  (already exists)
            pass
        self._skill_meta_ready = True

    @staticmethod
    def _skill_row(r: dict) -> dict:
        try:
            r["files"] = json.loads(r.get("files") or "{}")
        except ValueError:
            r["files"] = {}
        r["enabled"] = bool(r.get("enabled"))
        try:
            meta = json.loads(r.pop("meta", None) or "{}")
        except ValueError:
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        r["license"] = str(meta.get("license") or "")
        r["compatibility"] = str(meta.get("compatibility") or "")
        r["metadata"] = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        r["allowed_tools"] = meta.get("allowed_tools") if isinstance(meta.get("allowed_tools"), list) else []
        return r

    def list_skills(self) -> list[dict]:
        self._ensure_skill_meta()
        return [self._skill_row(r) for r in
                self.query("SELECT * FROM skills ORDER BY name ASC")]

    def get_skill(self, name: str) -> dict | None:
        self._ensure_skill_meta()
        rows = self.query("SELECT * FROM skills WHERE name = ?", (name,))
        return self._skill_row(rows[0]) if rows else None

    def upsert_skill(self, sk: dict, source: str = "user") -> dict:
        import skills as skills_mod
        self._ensure_skill_meta()
        now = _now()
        self.execute(
            "INSERT INTO skills (name, description, body, files, enabled, source, created_at, updated_at, meta) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "description = excluded.description, body = excluded.body, files = excluded.files, "
            "enabled = excluded.enabled, updated_at = excluded.updated_at, meta = excluded.meta",
            (sk["name"], sk.get("description", ""), sk["body"],
             json.dumps(sk.get("files") or {}, ensure_ascii=False),
             1 if sk.get("enabled", True) else 0, source, now, now,
             json.dumps(skills_mod.extra_fields(sk), ensure_ascii=False)))
        return self.get_skill(sk["name"])

    def set_skill_enabled(self, name: str, enabled: bool) -> dict | None:
        self.execute("UPDATE skills SET enabled = ?, updated_at = ? WHERE name = ?",
                     (1 if enabled else 0, _now(), name))
        return self.get_skill(name)

    def delete_skill(self, name: str) -> bool:
        if not self.get_skill(name):
            return False
        self.execute("DELETE FROM skills WHERE name = ?", (name,))
        return True

    # ---------- MCP 伺服器 ----------
    @staticmethod
    def _mcp_row(r: dict) -> dict:
        try:
            r["headers"] = json.loads(r.get("headers") or "{}")
        except ValueError:
            r["headers"] = {}
        r["enabled"] = bool(r.get("enabled"))
        r["trust_readonly_hints"] = bool(r.get("trust_readonly_hints"))
        r["import_skills"] = bool(r.get("import_skills"))
        return r

    def list_mcp(self) -> list[dict]:
        return [self._mcp_row(r) for r in
                self.query("SELECT * FROM mcp_servers ORDER BY created_at ASC")]

    def get_mcp(self, sid: str) -> dict | None:
        rows = self.query("SELECT * FROM mcp_servers WHERE id = ?", (sid,))
        return self._mcp_row(rows[0]) if rows else None

    def create_mcp(self, sid: str, cfg: dict) -> dict:
        now = _now()
        self.execute(
            "INSERT INTO mcp_servers (id, name, url, transport, headers, enabled, trust_readonly_hints, "
            "import_skills, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, cfg["name"], cfg["url"], cfg.get("transport") or "auto",
             json.dumps(cfg.get("headers") or {}, ensure_ascii=False),
             1 if cfg.get("enabled", True) else 0,
             1 if cfg.get("trust_readonly_hints") else 0,
             1 if cfg.get("import_skills") else 0, now, now))
        return self.get_mcp(sid)

    def update_mcp(self, sid: str, cfg: dict) -> dict | None:
        fields, params = [], []
        for k in ("name", "url", "transport"):
            if cfg.get(k) is not None:
                fields.append(f"{k} = ?")
                params.append(cfg[k])
        if cfg.get("headers") is not None:
            fields.append("headers = ?")
            params.append(json.dumps(cfg["headers"], ensure_ascii=False))
        if cfg.get("enabled") is not None:
            fields.append("enabled = ?")
            params.append(1 if cfg["enabled"] else 0)
        if cfg.get("trust_readonly_hints") is not None:
            fields.append("trust_readonly_hints = ?")
            params.append(1 if cfg["trust_readonly_hints"] else 0)
        if cfg.get("import_skills") is not None:
            fields.append("import_skills = ?")
            params.append(1 if cfg["import_skills"] else 0)
        if fields:
            fields.append("updated_at = ?")
            params += [_now(), sid]
            self.execute(f"UPDATE mcp_servers SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_mcp(sid)

    def delete_mcp(self, sid: str) -> bool:
        if not self.get_mcp(sid):
            return False
        self.execute("DELETE FROM mcp_servers WHERE id = ?", (sid,))
        self.execute("DELETE FROM mcp_oauth WHERE server_id = ?", (sid,))
        self.execute("DELETE FROM mcp_oauth_pending WHERE server_id = ?", (sid,))
        return True

    # ---------- 長期記憶 ----------
    def list_memories(self) -> list[dict]:
        return self.query("SELECT * FROM memories ORDER BY created_at DESC LIMIT 2000")

    def add_memory(self, content: str, tags: str = "") -> dict:
        mid = f"mem_{os.urandom(6).hex()}"
        now = _now()
        self.execute("INSERT INTO memories (id, content, tags, created_at) VALUES (?,?,?,?)",
                     (mid, content, tags or "", now))
        return {"id": mid, "content": content, "tags": tags or "", "created_at": now}

    def delete_memory(self, mid: str) -> bool:
        rows = self.query("SELECT id FROM memories WHERE id = ?", (mid,))
        if not rows:
            return False
        self.execute("DELETE FROM memories WHERE id = ?", (mid,))
        self.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (mid,))
        return True

    # ---------- appended: edit & resend / regenerate ----------
    def truncate_messages_from(self, session_id: str, message_id: str) -> int:
        """Delete the given message and every later message (by seq) in the session; returns how many."""
        rows = self.query("SELECT seq FROM messages WHERE session_id = ? AND id = ?", (session_id, message_id))
        if not rows:
            return 0
        seq = rows[0]["seq"]
        n = self.query("SELECT COUNT(*) AS n FROM messages WHERE session_id = ? AND seq >= ?", (session_id, seq))
        self.execute("DELETE FROM messages WHERE session_id = ? AND seq >= ?", (session_id, seq))
        return int((n[0] or {}).get("n") or 0) if n else 0

    # ---------- appended (v2.8): sidebar chat actions: rename / pin ----------
    def rename_session(self, session_id: str, title: str):
        """Rename a chat without bumping updated_at (it keeps its place in the sidebar)."""
        self.execute("UPDATE sessions SET title = ? WHERE id = ?", ((title or "").strip()[:200], session_id))

    def set_session_pinned(self, session_id: str, pinned: bool):
        self.execute("UPDATE sessions SET pinned = ? WHERE id = ?", (1 if pinned else 0, session_id))

    # ---------- appended (v2.9): Projects (name / description / instructions; knowledge files live on disk) ----------
    def list_projects(self) -> list[dict]:
        rows = self.query("SELECT * FROM projects ORDER BY updated_at DESC LIMIT 500")
        counts = {r["project_id"]: int(r["n"] or 0) for r in self.query(
            "SELECT project_id, COUNT(*) AS n FROM sessions WHERE project_id IS NOT NULL GROUP BY project_id")}
        for r in rows:
            r["chat_count"] = counts.get(r["id"], 0)
        return rows

    def get_project(self, project_id: str) -> dict | None:
        if not project_id:
            return None
        rows = self.query("SELECT * FROM projects WHERE id = ?", (project_id,))
        return rows[0] if rows else None

    def create_project(self, project_id: str, data: dict) -> dict:
        now = _now()
        self.execute(
            "INSERT INTO projects (id, name, description, instructions, folder, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (project_id, data["name"], data.get("description") or "", data.get("instructions") or "",
             data.get("folder") or "", now, now))
        return self.get_project(project_id)

    def update_project(self, project_id: str, data: dict) -> dict | None:
        fields, params = [], []
        for k in ("name", "description", "instructions", "folder"):
            if data.get(k) is not None:
                fields.append(f"{k} = ?")
                params.append(data[k])
        if fields:
            fields.append("updated_at = ?")
            params += [_now(), project_id]
            self.execute(f"UPDATE projects SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_project(project_id)

    def touch_project(self, project_id: str):
        self.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_now(), project_id))

    def delete_project(self, project_id: str) -> bool:
        """Delete a project row; its chats stay and simply leave the project."""
        if not self.get_project(project_id):
            return False
        self.execute("UPDATE sessions SET project_id = NULL WHERE project_id = ?", (project_id,))
        self.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return True

    def set_session_project(self, session_id: str, project_id: str | None):
        self.execute("UPDATE sessions SET project_id = ? WHERE id = ?", (project_id or None, session_id))

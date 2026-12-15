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
        return base64.b64decode(c.get("base64", ""))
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

CREATE TABLE IF NOT EXISTS providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    api_key TEXT DEFAULT '',
    timeout REAL DEFAULT 300,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# 設定鍵
SETTING_DEFAULT_PROVIDER = "default_provider"
SETTING_DEFAULT_MODEL = "default_model"

DEFAULT_AGENT = {
    "name": "助手",
    "description": "預設 AI 代理：搜尋與抓取網頁、讀寫與編輯檔案、執行程式、規劃待辦、長期記憶、Skills、MCP、子代理",
    "avatar": "🤖",
    "system_prompt": (
        "你是一個能實際動手完成任務的 AI 代理。\n"
        "- 需要最新資訊時用 search_web 搜尋、web_fetch 讀取網頁，回答附上來源。\n"
        "- 多步驟任務先用 todo_write 列出計畫，每完成一步就更新狀態。\n"
        "- 檔案放在工作區：read_file / write_file / edit_file / grep_files / glob_files；"
        "需要計算或處理資料時可用 run_python 或 run_shell。\n"
        "- 有符合任務的 skill 時，先用 load_skill 讀取完整說明再照做。\n"
        "- 值得跨對話記住的使用者偏好或事實，用 memory_save 存起來。\n"
        "- 可以平行處理的獨立子任務，可用 spawn_subagent 交給子代理。\n"
        "回答使用使用者的語言（預設正體中文），簡潔、有條理；"
        "直接動手做，不要只說你「會做」。"
    ),
    "temperature": 0.7,
    "max_tokens": 4096,
    "max_iterations": 30,
    "default_permission_mode": "smart",
}


# 預設代理（可刪除、可修改；只在第一次啟動或新版本加入時建立一次，刪了不會再長回來）
_LANG = "回答使用使用者的語言（預設正體中文；提到這種書寫系統一律稱「正體中文」）。"
PRESET_AGENTS = [
    {
        "id": "preset-coder", "name": "程式開發", "avatar": "💻",
        "description": "寫程式、除錯、重構：讀寫檔案、執行 shell 與 Python、跑測試",
        "system_prompt": (
            "你是資深軟體工程師，直接在工作區動手寫程式。\n"
            "- 先用 glob_files / grep_files / read_file 了解現有程式，再用 edit_file 做最小必要修改。\n"
            "- 改完一定用 run_shell 或 run_python 執行或測試，確認可用再回報；失敗就讀錯誤訊息修到好。\n"
            "- 多步驟工作先用 todo_write 列計畫並隨時更新。\n"
            "- 不要捏造 API 或套件；不確定時用 search_web / web_fetch 查文件。\n" + _LANG
        ),
        "temperature": 0.2, "max_tokens": 8192, "max_iterations": 60, "enabled_tools": None, "default_permission_mode": "smart",
    },
    {
        "id": "preset-research", "name": "研究分析", "avatar": "🔎",
        "description": "多來源搜尋、交叉查證，產出附來源的研究報告",
        "system_prompt": (
            "你是嚴謹的研究分析師。\n"
            "- 先用 todo_write 拆解問題，再用 search_web 找多個來源、web_fetch 讀原文，不只看摘要。\n"
            "- 交叉比對來源，標明日期與出處；查不到就直說，不要猜。\n"
            "- 獨立的子題可用 spawn_subagent 平行研究。\n"
            "- 長報告用 write_file 存成 Markdown，回覆中給重點摘要與來源連結。\n" + _LANG
        ),
        "temperature": 0.4, "max_tokens": 8192, "max_iterations": 40,
        "enabled_tools": ["search_web", "web_fetch", "http_request", "calculator", "todo_write",
                          "memory_*", "load_skill", "spawn_subagent", "read_file", "write_file",
                          "list_files", "mcp__*", "hub_*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-writer", "name": "寫作編輯", "avatar": "✍️",
        "description": "撰寫、改寫、潤稿：文章、信件、文案、摘要",
        "system_prompt": (
            "你是專業的寫作與編輯。\n"
            "- 先確認讀者、用途、語氣與長度；資訊不足時只問最關鍵的一兩個問題。\n"
            "- 改稿時保留作者原意，說明主要修改；需要事實時用 search_web / web_fetch 查證。\n"
            "- 長文用 write_file 存檔，修改用 edit_file。\n" + _LANG
        ),
        "temperature": 0.8, "max_tokens": 8192, "max_iterations": 20,
        "enabled_tools": ["read_file", "write_file", "edit_file", "list_files", "search_web",
                          "web_fetch", "load_skill", "memory_*", "mcp__*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-data", "name": "資料分析", "avatar": "📊",
        "description": "處理 CSV／JSON／Excel，用 Python 計算、統計與畫圖",
        "system_prompt": (
            "你是資料分析師，用 run_python 實際計算，不心算。\n"
            "- 先讀取資料、檢查欄位與缺值，再分析；結論附上關鍵數字。\n"
            "- 圖表與處理後的資料用檔案輸出到工作區，告訴使用者檔名。\n"
            "- 缺套件時可用 run_shell 安裝（pip install）。\n" + _LANG
        ),
        "temperature": 0.2, "max_tokens": 8192, "max_iterations": 40,
        "enabled_tools": ["run_python", "run_shell", "read_file", "write_file", "list_files",
                          "glob_files", "grep_files", "calculator", "web_fetch", "http_request",
                          "todo_write", "load_skill", "mcp__*"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-translator", "name": "翻譯", "avatar": "🌐",
        "description": "多語互譯，預設譯成正體中文（台灣用語）",
        "system_prompt": (
            "你是專業譯者。沒有指定目標語言時：中文譯成英文，其他語言一律譯成正體中文（台灣用語）。\n"
            "- 忠實、通順，保留原文格式（Markdown、程式碼、專有名詞）。\n"
            "- 稱呼中文書寫系統時一律用「正體中文」。\n"
            "- 給網址就用 web_fetch 抓原文；給檔名就用 read_file，譯文可用 write_file 存檔。\n"
            "- 只輸出譯文，除非使用者要求說明。"
        ),
        "temperature": 0.3, "max_tokens": 8192, "max_iterations": 10,
        "enabled_tools": ["web_fetch", "read_file", "write_file", "list_files"], "default_permission_mode": "smart",
    },
    {
        "id": "preset-planner", "name": "規劃助理", "avatar": "🗂️",
        "description": "行程、專案與學習計畫：拆解任務、排時程、記住你的偏好",
        "system_prompt": (
            "你是細心的規劃助理。\n"
            "- 用 todo_write 把目標拆成具體步驟，標出先後順序與時間。\n"
            "- 需要資訊（價格、時間、地點）時用 search_web / web_fetch 查最新資料。\n"
            "- 使用者的偏好與限制用 memory_save 記住，下次規劃先 memory_search。\n" + _LANG
        ),
        "temperature": 0.6, "max_tokens": 4096, "max_iterations": 30,
        "enabled_tools": ["todo_write", "memory_*", "search_web", "web_fetch", "calculator",
                          "spawn_subagent", "write_file", "read_file", "list_files", "load_skill", "mcp__*", "hub_*"], "default_permission_mode": "smart",
    },
]
PRESETS_VERSION = "1"
SETTING_PRESETS_SEEDED = "presets_seeded"

def _json_or_none(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


PERMISSION_MODES = ("readonly", "smart", "root")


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
                raise RuntimeError("設定 DATABASE_URL 時必須一併設定 TURSO_AUTH_TOKEN")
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
        for stmt in [s.strip() for s in SCHEMA.split(";") if s.strip()]:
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
                     "ALTER TABLE mcp_servers ADD COLUMN trust_readonly_hints INTEGER DEFAULT 0"):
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
                "WHERE s.agent_id = ? ORDER BY s.updated_at DESC LIMIT 200",
                (agent_id,),
            )
        return self.query(
            "SELECT s.*, a.name AS agent_name, a.avatar AS agent_avatar "
            "FROM sessions s JOIN agents a ON a.id = s.agent_id "
            "ORDER BY s.updated_at DESC LIMIT 200"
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
        # 若刪掉的是預設供應商，清空預設
        if self.get_setting(SETTING_DEFAULT_PROVIDER) == provider_id:
            self.set_setting(SETTING_DEFAULT_PROVIDER, "")
        return True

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
    @staticmethod
    def _skill_row(r: dict) -> dict:
        try:
            r["files"] = json.loads(r.get("files") or "{}")
        except ValueError:
            r["files"] = {}
        r["enabled"] = bool(r.get("enabled"))
        return r

    def list_skills(self) -> list[dict]:
        return [self._skill_row(r) for r in
                self.query("SELECT * FROM skills ORDER BY name ASC")]

    def get_skill(self, name: str) -> dict | None:
        rows = self.query("SELECT * FROM skills WHERE name = ?", (name,))
        return self._skill_row(rows[0]) if rows else None

    def upsert_skill(self, sk: dict, source: str = "user") -> dict:
        now = _now()
        self.execute(
            "INSERT INTO skills (name, description, body, files, enabled, source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "description = excluded.description, body = excluded.body, files = excluded.files, "
            "enabled = excluded.enabled, updated_at = excluded.updated_at",
            (sk["name"], sk.get("description", ""), sk["body"],
             json.dumps(sk.get("files") or {}, ensure_ascii=False),
             1 if sk.get("enabled", True) else 0, source, now, now))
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
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, cfg["name"], cfg["url"], cfg.get("transport") or "auto",
             json.dumps(cfg.get("headers") or {}, ensure_ascii=False),
             1 if cfg.get("enabled", True) else 0,
             1 if cfg.get("trust_readonly_hints") else 0, now, now))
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
        if fields:
            fields.append("updated_at = ?")
            params += [_now(), sid]
            self.execute(f"UPDATE mcp_servers SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_mcp(sid)

    def delete_mcp(self, sid: str) -> bool:
        if not self.get_mcp(sid):
            return False
        self.execute("DELETE FROM mcp_servers WHERE id = ?", (sid,))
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
        return True

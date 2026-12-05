"""Kite Agent — 單埠 Web 應用。

同一個 PORT 提供：
  /           → 前端（內建網頁 UI）
  /api/*      → JSON API（agents / sessions / chat SSE / skills / MCP / 記憶 / 檔案）
  /api/health → 健康檢查（不需密碼）

兩種儲存模式：
  - 伺服器模式：設定 DATABASE_URL（Turso）→ 所有資料存在資料庫；必須設定 KITE_PASSWORD。
  - 瀏覽器模式：未設定 DATABASE_URL → 伺服器不保存任何使用者資料，
    全部存在瀏覽器（IndexedDB），每次對話由前端帶上所需設定；KITE_PASSWORD 可選。

啟動：python web.py   （PORT / HOST 由環境變數決定，預設 0.0.0.0:8000）
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

import db as db_mod
import llm as llm_mod
import mcp_client
import netguard
import permissions as perm_mod
import skills as skills_mod
import tools as tools_mod
from agent import Store, _auto_title, db_history, resolve_default, run_agent, server_run_kwargs
from runctl import RUNS, ApprovalGate, CancelToken

VERSION = "2.1.0"

# ---------------------------------------------------------------- 設定

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
WORKSPACE = tools_mod.WORKSPACE
KEEPALIVE_SEC = 15.0
UPLOAD_MAX_BYTES = int(float(os.environ.get("KITE_UPLOAD_MAX_MB", "50") or 50) * 1024 * 1024)
WS_TTL_SEC = float(os.environ.get("KITE_WORKSPACE_TTL_HOURS", "24") or 24) * 3600
BROWSER_WS_ROOT = os.path.join(tempfile.gettempdir(), "kite_ws")

KITE_PASSWORD = os.environ.get("KITE_PASSWORD", "")
HAS_PASSWORD = bool(KITE_PASSWORD)
MODE = "server" if os.environ.get("DATABASE_URL", "").strip() else "browser"

# 設定了資料庫（Turso）就一定要設密碼：資料庫裡有供應商 API 金鑰。
# 密碼沒有長度 / 複雜度限制，任何非空字串都可以。
if MODE == "server" and not HAS_PASSWORD:
    raise RuntimeError("已設定 DATABASE_URL（Turso），必須一併設定 KITE_PASSWORD 才能啟動")

# ---------------------------------------------------------------- 初始化

app = FastAPI(title="Kite Agent", version=VERSION)

if os.environ.get("CORS_ORIGIN"):
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in os.environ["CORS_ORIGIN"].split(",") if o.strip()],
        allow_methods=["*"], allow_headers=["*"],
    )

# ---------------------------------------------------------------- 登入（只有密碼）
# 自訂登入頁 + HttpOnly Cookie，不用瀏覽器內建 Basic 登入框（沒有使用者名稱）。
# Cookie 值由密碼 HMAC 推導：重啟後仍有效，改密碼後自動失效。
# 程式呼叫可用標頭 Authorization: Bearer <KITE_PASSWORD>。
SESSION_COOKIE = "kite_session"
SESSION_MAX_AGE = 30 * 24 * 3600
AUTH_EXEMPT = {"/api/health", "/login", "/api/login", "/api/logout", "/favicon.svg", "/favicon.ico"}


def _session_token() -> str:
    return hmac.new(KITE_PASSWORD.encode(), b"kite-session-v1", hashlib.sha256).hexdigest()


def _authed(request: Request) -> bool:
    if not HAS_PASSWORD:
        return True
    c = request.cookies.get(SESSION_COOKIE, "")
    if c and secrets.compare_digest(c, _session_token()):
        return True
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        return secrets.compare_digest(h[7:].strip().encode(), KITE_PASSWORD.encode())
    return False


if HAS_PASSWORD:
    @app.middleware("http")
    async def _password_auth(request: Request, call_next):
        path = request.url.path
        if path in AUTH_EXEMPT or _authed(request):
            return await call_next(request)
        if not path.startswith("/api/"):
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"detail": "需要登入"}, status_code=401)


class LoginIn(BaseModel):
    password: str = ""


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    if not HAS_PASSWORD or _authed(request):
        return RedirectResponse("/", status_code=303)
    return FileResponse(os.path.join(BASE_DIR, "static", "login.html"))


@app.post("/api/login")
async def api_login(body: LoginIn, request: Request):
    if not HAS_PASSWORD:
        return {"ok": True}
    if not secrets.compare_digest(body.password.encode(), KITE_PASSWORD.encode()):
        await asyncio.sleep(1)  # 減緩暴力嘗試
        raise HTTPException(401, "密碼錯誤")
    resp = JSONResponse({"ok": True})
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")
    resp.set_cookie(SESSION_COOKIE, _session_token(), max_age=SESSION_MAX_AGE,
                    httponly=True, samesite="lax", secure=https, path="/")
    return resp


@app.post("/api/logout")
def api_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


db = db_mod.DB() if MODE == "server" else None
DISABLED = tools_mod.server_disabled_tools(MODE, HAS_PASSWORD)

# 資料夾 skills：DATA_DIR/skills 與專案內 skills/
FOLDER_SKILLS: list[dict] = []
_seen = set()
for _root in (os.path.join(DATA_DIR, "skills"), os.path.join(BASE_DIR, "skills")):
    for _sk in skills_mod.load_folder(_root):
        if _sk["name"] not in _seen:
            _seen.add(_sk["name"])
            FOLDER_SKILLS.append(_sk)


def _ensure_builtin_agent():
    if db.get_agent("builtin"):
        return
    d = db_mod.DEFAULT_AGENT
    db.create_agent("builtin", {k: d[k] for k in (
        "name", "description", "avatar", "system_prompt", "temperature",
        "max_tokens", "max_iterations", "default_permission_mode")})
    db.execute("UPDATE agents SET is_builtin = 1 WHERE id = 'builtin'")


def _seed_preset_agents():
    """預設代理只建立一次：記錄已建立過的 id，使用者刪掉後不會再長回來。"""
    seeded = set(json.loads(db.get_setting(db_mod.SETTING_PRESETS_SEEDED) or "[]"))
    names = {a["name"] for a in db.list_agents()}
    for p in db_mod.PRESET_AGENTS:
        if p["id"] in seeded:
            continue
        if not db.get_agent(p["id"]) and p["name"] not in names:
            db.create_agent(p["id"], p)
        seeded.add(p["id"])
    db.set_setting(db_mod.SETTING_PRESETS_SEEDED, json.dumps(sorted(seeded)))


if MODE == "server":
    tools_mod.ensure_workspace()
    _ensure_builtin_agent()
    _seed_preset_agents()
    # 啟動時把資料夾 skills 匯入資料庫（同名已存在則不覆蓋）
    for _sk in FOLDER_SKILLS:
        if not db.get_skill(_sk["name"]):
            db.upsert_skill(_sk, source="folder")


def _sweep_workspaces():
    """瀏覽器模式：清掉太久沒用的暫存工作區。"""
    while True:
        try:
            if os.path.isdir(BROWSER_WS_ROOT):
                now = time.time()
                for name in os.listdir(BROWSER_WS_ROOT):
                    p = os.path.join(BROWSER_WS_ROOT, name)
                    try:
                        if now - os.path.getmtime(p) > WS_TTL_SEC:
                            shutil.rmtree(p, ignore_errors=True)
                    except OSError:
                        pass
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3600)


if MODE == "browser" and HAS_PASSWORD:
    threading.Thread(target=_sweep_workspaces, daemon=True).start()


# ---------------------------------------------------------------- 共用工具

def need_db():
    if db is None:
        raise HTTPException(409, "瀏覽器模式：資料儲存在瀏覽器，伺服器不保存。此 API 只在伺服器模式（設定 DATABASE_URL）可用")
    return db


def outbound_check(url: str):
    """LLM / MCP 對外網址檢查：一律擋中繼資料位址；開放式瀏覽器模式另擋私有網段。"""
    allow_private = MODE == "server" or HAS_PASSWORD or netguard.env_allow_private()
    try:
        netguard.check_url(url, allow_private=allow_private)
    except netguard.BlockedURL as exc:
        raise netguard.BlockedURL(
            f"{exc}（瀏覽器模式未設密碼時不允許連線私有網段；可設定 KITE_ALLOW_PRIVATE_URLS=1）"
            if not allow_private else str(exc)) from None


_CID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def workspace_for(client_id: str | None, required: bool = True) -> str | None:
    """伺服器模式：共用工作區；瀏覽器模式（有密碼）：每個瀏覽器獨立暫存工作區。"""
    if MODE == "server":
        tools_mod.ensure_workspace()
        return WORKSPACE
    if not HAS_PASSWORD:
        if required:
            raise HTTPException(403, "瀏覽器模式未設定 KITE_PASSWORD：伺服器端檔案功能已停用")
        return None
    if not client_id or not _CID_RE.match(client_id):
        if required:
            raise HTTPException(400, "缺少或無效的 client_id")
        return None
    p = os.path.join(BROWSER_WS_ROOT, client_id)
    os.makedirs(p, exist_ok=True)
    os.utime(p, None)
    return p


def file_url_for(client_id: str | None):
    def f(rel: str) -> str:
        u = "/api/files/" + quote(rel)
        if MODE == "browser" and client_id:
            u += "?client_id=" + client_id
        return u
    return f


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


def stream_run(run_fn, run_id: str, cancel: CancelToken, start_event: dict,
               end_event: dict, gate_factory=None) -> StreamingResponse:
    """背景執行緒跑 agent；事件即時轉成 SSE；閒置時送 keepalive 註解；斷線即取消。

    gate_factory(emit) → ApprovalGate：智能權限模式的核准閘門，run_fn(emit, gate) 會收到它。
    等待核准期間 keepalive 照常送出；斷線 / 停止 → 取消 → 等待中的核准一律視為拒絕。
    """

    async def gen():
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()

        def emit(ev):
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
            except RuntimeError:
                pass

        gate = gate_factory(emit) if gate_factory else None

        def worker():
            try:
                run_fn(emit, gate) if gate_factory else run_fn(emit)
            except Exception as exc:  # noqa: BLE001
                emit({"type": "error", "error": f"內部錯誤：{exc}"})
            finally:
                RUNS.remove(run_id)
                emit(None)

        RUNS.add(run_id, cancel, gate)
        finished = False
        # 起始填充：讓部分會緩衝的代理立刻開始轉送
        yield ":" + " " * 2048 + "\n\n"
        yield _sse(start_event)
        threading.Thread(target=worker, daemon=True).start()
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=KEEPALIVE_SEC)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if ev is None:
                    finished = True
                    break
                yield _sse(ev)
            yield _sse(end_event)
        finally:
            if not finished:
                cancel.cancel()   # 用戶端斷線 → 停止這次執行（含子行程）

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


# ---------------------------------------------------------------- 前端

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    return FileResponse(os.path.join(BASE_DIR, "static", "favicon.svg"), media_type="image/svg+xml")


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return FileResponse(os.path.join(BASE_DIR, "static", "favicon.svg"), media_type="image/svg+xml")


# ---------------------------------------------------------------- 健康 / 模式

def _mode_info() -> dict:
    return {
        "mode": MODE,
        "auth": HAS_PASSWORD,
        "workspace": MODE == "server" or HAS_PASSWORD,
        "disabled_tools": DISABLED,
        "version": VERSION,
        "permission_modes": list(perm_mod.MODES),
        "default_permission_mode": perm_mod.DEFAULT_MODE,
    }


@app.get("/api/health")
def health():
    out = {"ok": True, "service": "Kite Agent", "time": time.time(),
           "db": db.mode if db else "browser", **_mode_info()}
    out.pop("disabled_tools", None)
    if db is not None:
        providers = db.list_providers()
        default = db.get_default()
        has_default = bool(default["provider_id"] and default["model"])
        out.update(llm_ready=bool(providers and has_default),
                   llm_model=default["model"] if has_default else "",
                   providers=len(providers))
    else:
        out.update(llm_ready=None, llm_model="", providers=0)
    return out


@app.get("/api/mode")
def mode():
    return {**_mode_info(), "default_agent": db_mod.DEFAULT_AGENT,
            "preset_agents": db_mod.PRESET_AGENTS,
            "limits": {"upload_max_bytes": UPLOAD_MAX_BYTES}}


@app.get("/api/tools")
def list_tools():
    return {"tools": tools_mod.catalog_info(DISABLED), "mode": MODE}


# ---------------------------------------------------------------- Agents（伺服器模式）

class AgentIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    description: str = ""
    avatar: str = "🤖"
    system_prompt: str = ""
    temperature: float = Field(0.7, ge=0, le=2)
    max_tokens: int = Field(4096, ge=1, le=1000000)
    max_iterations: int = Field(30, ge=1, le=500)
    enabled_tools: list[str] | None = None
    default_permission_mode: str | None = Field(None, pattern="^(readonly|smart|root)$")


class AgentPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    description: str | None = None
    avatar: str | None = None
    system_prompt: str | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    max_tokens: int | None = Field(None, ge=1, le=1000000)
    max_iterations: int | None = Field(None, ge=1, le=500)
    enabled_tools: list[str] | None = None
    default_permission_mode: str | None = Field(None, pattern="^(readonly|smart|root)$")


@app.get("/api/agents")
def list_agents():
    return {"agents": need_db().list_agents()}


@app.post("/api/agents", status_code=201)
def create_agent(body: AgentIn):
    try:
        a = need_db().create_agent(f"ag_{uuid.uuid4().hex[:12]}", body.model_dump())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"建立失敗（名稱可能重複）：{exc}")
    return {"agent": a}


@app.get("/api/agents/{agent_id}")
def get_agent(agent_id: str):
    a = need_db().get_agent(agent_id)
    if not a:
        raise HTTPException(404, "agent 不存在")
    return {"agent": a}


@app.patch("/api/agents/{agent_id}")
def update_agent(agent_id: str, body: AgentPatch):
    try:
        a = need_db().update_agent(agent_id, body.model_dump(exclude_unset=True))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"更新失敗：{exc}")
    if not a:
        raise HTTPException(404, "agent 不存在")
    return {"agent": a}


@app.delete("/api/agents/{agent_id}")
def delete_agent(agent_id: str):
    if agent_id == "builtin":
        raise HTTPException(400, "內建 agent 不可刪除")
    if not need_db().delete_agent(agent_id):
        raise HTTPException(404, "agent 不存在")
    return {"ok": True}


# ---------------------------------------------------------------- Sessions（伺服器模式）

class SessionIn(BaseModel):
    agent_id: str
    title: str = ""


@app.get("/api/sessions")
def list_sessions(agent_id: str | None = None):
    return {"sessions": need_db().list_sessions(agent_id)}


@app.post("/api/sessions", status_code=201)
def create_session(body: SessionIn):
    d = need_db()
    if not d.get_agent(body.agent_id):
        raise HTTPException(404, "agent 不存在")
    return {"session": d.create_session(f"se_{uuid.uuid4().hex[:12]}", body.agent_id, body.title)}


class SessionPatch(BaseModel):
    title: str | None = Field(None, max_length=200)
    permission_mode: str | None = Field(None, pattern="^(readonly|smart|root)$")
    clear_permission_allow: bool = False     # true = 清除「本對話都允許」的操作類別


@app.patch("/api/sessions/{session_id}")
def update_session(session_id: str, body: SessionPatch):
    d = need_db()
    if not d.get_session(session_id):
        raise HTTPException(404, "session 不存在")
    if body.title is not None:
        d.update_session_title(session_id, body.title)
    if body.permission_mode is not None or body.clear_permission_allow:
        d.set_session_permission(session_id, mode=body.permission_mode,
                                 allow=[] if body.clear_permission_allow else None)
    return {"session": d.get_session(session_id), "permission": d.get_session_permission(session_id)}


@app.get("/api/sessions/{session_id}/history")
def session_history(session_id: str):
    """OpenAI 格式的完整訊息（前端用同一套渲染器顯示兩種模式）。"""
    d = need_db()
    if not d.get_session(session_id):
        raise HTTPException(404, "session 不存在")
    return {"messages": db_history(d, session_id), "state": d.get_session_state(session_id)}


@app.get("/api/sessions/{session_id}/state")
def session_state(session_id: str):
    d = need_db()
    if not d.get_session(session_id):
        raise HTTPException(404, "session 不存在")
    return d.get_session_state(session_id)


@app.get("/api/sessions/{session_id}/messages")
def list_messages(session_id: str):
    """舊版顯示格式（相容）：user / assistant，工具呼叫與結果合併成一筆。"""
    d = need_db()
    if not d.get_session(session_id):
        raise HTTPException(404, "session 不存在")
    out, by_call = [], {}
    for m in d.list_messages(session_id):
        if m["role"] == "tool":
            e = by_call.get(m.get("tool_call_id"))
            if e is not None:
                e["tool_output"] = m["content"]
            continue
        if m["role"] == "assistant" and m.get("tool_name"):
            e = {"id": m["id"], "role": "assistant", "content": m["content"],
                 "tool_name": m["tool_name"], "tool_input": m.get("tool_input"),
                 "tool_output": None, "status": m.get("status")}
            by_call[m.get("tool_call_id")] = e
            out.append(e)
            continue
        if m["role"] in ("user", "assistant"):
            out.append({"id": m["id"], "role": m["role"], "content": m["content"],
                        "status": m.get("status"), "created_at": m.get("created_at")})
    return {"messages": out}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    need_db().delete_session(session_id)
    return {"ok": True}


# ---------------------------------------------------------------- Chat（SSE）

class ChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=200000)
    # 伺服器模式
    agent_id: str | None = None
    session_id: str | None = None
    # 瀏覽器模式（前端帶上所需資料，伺服器只在記憶體中使用）
    agent: dict | None = None
    provider: dict | None = None
    model: str | None = None
    history: list[dict] | None = None
    history_offset: int = 0
    summary: str = ""
    todos: list | None = None
    memories: list[dict] | None = None
    skills: list[dict] | None = None
    builtin_skills_off: list[str] | None = None
    mcp_servers: list[dict] | None = None
    agents: list[dict] | None = None
    client_id: str | None = None
    # 權限模式（兩種儲存模式皆可）：readonly / smart / root；不送 = 沿用對話記住的、agent 預設或 smart
    permission_mode: str | None = None
    approved_categories: list[str] | None = None   # 瀏覽器模式：本對話已「都允許」的操作類別


def _resolve_mode(requested, *fallbacks) -> str:
    for m in (requested, *fallbacks):
        if str(m or "").strip().lower() in perm_mod.MODES:
            return str(m).strip().lower()
    return perm_mod.DEFAULT_MODE


def _clean_agent(a: dict | None) -> dict:
    a = a or {}
    d = db_mod.DEFAULT_AGENT
    out = {"name": str(a.get("name") or d["name"])[:64],
           "system_prompt": str(a.get("system_prompt") if a.get("system_prompt") is not None else d["system_prompt"]),
           "temperature": a.get("temperature", d["temperature"]),
           "max_tokens": a.get("max_tokens") or d["max_tokens"],
           "max_iterations": min(int(a.get("max_iterations") or d["max_iterations"]), 500),
           "enabled_tools": a.get("enabled_tools"),
           "default_permission_mode": perm_mod.normalize_mode(a.get("default_permission_mode"))}
    try:
        out["temperature"] = float(out["temperature"]) if out["temperature"] is not None else None
    except (TypeError, ValueError):
        out["temperature"] = d["temperature"]
    if "id" in a:
        out["id"] = a["id"]
    return out


@app.post("/api/chat")
async def chat(body: ChatIn):
    run_id = f"run_{uuid.uuid4().hex[:16]}"
    cancel = CancelToken()

    if MODE == "server":
        d = need_db()
        agent = d.get_agent(body.agent_id or "builtin")
        if not agent:
            raise HTTPException(404, "agent 不存在")
        if body.session_id:
            session = d.get_session(body.session_id)
            if not session or session["agent_id"] != agent["id"]:
                raise HTTPException(404, "session 不存在或不屬於此 agent")
        else:
            session = d.create_session(f"se_{uuid.uuid4().hex[:12]}", agent["id"])
        sid = session["id"]
        stored = d.get_session_permission(sid)
        pmode = _resolve_mode(body.permission_mode, stored["mode"], agent.get("default_permission_mode"))
        if pmode != stored["mode"]:
            d.set_session_permission(sid, mode=pmode)
        provider, _model = resolve_default(d)
        if provider:
            try:
                outbound_check(provider["base_url"])
            except netguard.BlockedURL as exc:
                raise HTTPException(400, f"供應商網址被封鎖：{exc}")

        def run_fn(emit, gate):
            kw = server_run_kwargs(d, agent, sid, emit=emit, cancel=cancel,
                                   folder_skills=[], workspace=WORKSPACE,
                                   disabled=DISABLED, file_url=file_url_for(None),
                                   url_check=outbound_check, permission_mode=pmode,
                                   approval_gate=gate)
            run_agent(user_message=body.message, **kw)
            _auto_title(d, sid, body.message)
            d.touch_session(sid)

        def gate_factory(emit):
            return ApprovalGate(run_id, emit, cancel, remembered=stored["allow"],
                                on_remember=lambda cat: d.add_session_allow(sid, cat))

        return stream_run(run_fn, run_id, cancel,
                          {"type": "run_started", "run_id": run_id, "session_id": sid, "mode": MODE,
                           "permission_mode": pmode},
                          {"type": "stream_end", "session_id": sid, "run_id": run_id},
                          gate_factory=gate_factory)

    # ---- 瀏覽器模式 ----
    prov = body.provider or {}
    base_url = str(prov.get("base_url") or "").strip()
    if not base_url:
        raise HTTPException(400, "尚未設定 LLM 供應商：請到左下角「🔌」新增供應商並設定預設模型")
    if not body.model:
        raise HTTPException(400, "尚未選擇模型：請到左下角「🔌」拉取模型並設為預設")
    try:
        outbound_check(base_url)
    except netguard.BlockedURL as exc:
        raise HTTPException(400, f"供應商網址被封鎖：{exc}")
    provider = {"base_url": base_url, "api_key": str(prov.get("api_key") or "")}
    agent = _clean_agent(body.agent)
    sid = body.session_id or f"se_{uuid.uuid4().hex[:12]}"
    pmode = _resolve_mode(body.permission_mode, agent.get("default_permission_mode"))
    remembered = [str(c) for c in (body.approved_categories or []) if isinstance(c, str)][:200]
    ws = workspace_for(body.client_id, required=False)
    off = set(body.builtin_skills_off or [])
    sk = {s["name"]: s for s in FOLDER_SKILLS if s["name"] not in off}
    for s in body.skills or []:
        if isinstance(s, dict) and s.get("name") and s.get("body"):
            sk[s["name"]] = {"name": str(s["name"]), "description": str(s.get("description") or ""),
                             "body": str(s["body"]), "files": s.get("files") or {},
                             "enabled": s.get("enabled", True)}
    agents_list = [a for a in (body.agents or []) if isinstance(a, dict)]

    def find_agent(ref):
        for a in agents_list:
            if a.get("id") == ref or a.get("name") == ref:
                return _clean_agent(a)
        return None

    def run_fn(emit, gate):
        store = Store(emit, todos=body.todos, memories=body.memories)
        run_agent(provider=provider, model=body.model, agent=agent,
                  history=body.history or [], history_offset=max(0, body.history_offset),
                  summary=body.summary or "", user_message=body.message, store=store,
                  emit=emit, cancel=cancel, skills=list(sk.values()),
                  mcp_servers=body.mcp_servers or [], workspace=ws, disabled=DISABLED,
                  find_agent=find_agent, file_url=file_url_for(body.client_id),
                  url_check=outbound_check, permission_mode=pmode, approval_gate=gate)

    return stream_run(run_fn, run_id, cancel,
                      {"type": "run_started", "run_id": run_id, "session_id": sid, "mode": MODE,
                       "permission_mode": pmode},
                      {"type": "stream_end", "session_id": sid, "run_id": run_id},
                      gate_factory=lambda emit: ApprovalGate(run_id, emit, cancel, remembered=remembered))


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    """停止按鈕：中斷 LLM 串流、終止執行中的子行程與 MCP 呼叫。"""
    return {"ok": RUNS.cancel(run_id), "run_id": run_id}


class ApproveIn(BaseModel):
    call_id: str = Field(..., min_length=1, max_length=200)
    allow: bool = False
    remember: bool = False     # true = 本對話之後同類操作都允許（只在 allow=true 時有效）


@app.post("/api/runs/{run_id}/approve")
def approve_run(run_id: str, body: ApproveIn):
    """智能權限模式：回覆核准卡片（允許 / 拒絕 / 本對話都允許此類操作）。"""
    gate = RUNS.gate(run_id)
    if gate is None:
        raise HTTPException(404, "找不到執行中的任務（可能已結束或已停止）")
    ok = gate.resolve(body.call_id, body.allow, body.remember)
    if not ok:
        raise HTTPException(409, "這個核准請求已處理過或不存在")
    return {"ok": True, "run_id": run_id, "call_id": body.call_id,
            "allow": body.allow, "remember": bool(body.remember and body.allow)}


# ---------------------------------------------------------------- 供應商（伺服器模式，金鑰一律遮罩）

class ProviderIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    base_url: str = Field(..., min_length=1, max_length=500)
    api_key: str = ""


class ProviderPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    base_url: str | None = Field(None, min_length=1, max_length=500)
    api_key: str | None = None        # 空白 / 不送 = 保留原金鑰
    clear_api_key: bool = False       # true = 清除金鑰


@app.get("/api/providers")
def list_providers():
    d = need_db()
    return {"providers": [db_mod.public_provider(p) for p in d.list_providers()],
            "default": d.get_default()}


@app.post("/api/providers", status_code=201)
def create_provider(body: ProviderIn):
    d = need_db()
    p = d.create_provider(f"pv_{uuid.uuid4().hex[:12]}", body.model_dump())
    if not d.get_default()["provider_id"]:
        d.set_default(p["id"], None)
    return {"provider": db_mod.public_provider(p)}


@app.patch("/api/providers/{provider_id}")
def update_provider(provider_id: str, body: ProviderPatch):
    d = need_db()
    if not d.get_provider(provider_id):
        raise HTTPException(404, "供應商不存在")
    data = body.model_dump(exclude_unset=True)
    clear = data.pop("clear_api_key", False)
    if not (data.get("api_key") or "").strip():
        data.pop("api_key", None)
    if clear:
        data["api_key"] = ""
    return {"provider": db_mod.public_provider(d.update_provider(provider_id, data))}


@app.delete("/api/providers/{provider_id}")
def delete_provider(provider_id: str):
    if not need_db().delete_provider(provider_id):
        raise HTTPException(404, "供應商不存在")
    return {"ok": True}


def _models_or_502(p: dict) -> dict:
    try:
        outbound_check(p["base_url"])
        models = llm_mod.list_models(p)
    except netguard.BlockedURL as exc:
        raise HTTPException(400, f"網址被封鎖：{exc}")
    except llm_mod.LLMConfigError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"拉取模型失敗：{exc}")
    if not models:
        raise HTTPException(502, "供應商沒有回傳任何模型")
    return {"count": len(models), "models": models}


def _test_provider(p: dict, model: str, picked: str = "") -> dict:
    try:
        outbound_check(p["base_url"])
    except netguard.BlockedURL as exc:
        return {"ok": False, "model": model, "detail": f"網址被封鎖：{exc}"}
    if not model:
        try:
            ms = llm_mod.list_models(p)
        except Exception:  # noqa: BLE001
            ms = []
        if ms:
            model, picked = ms[0], "模型列表第一個"
    if not model:
        return {"ok": False, "model": "", "detail":
                "此供應商沒有預設模型，也無法從 /models 取得模型列表。"
                "請先「📥 拉取模型」，選一個模型「設為預設」，再測試連線。"}
    try:
        r = llm_mod.chat_once(p, model, [{"role": "user", "content": "hi"}],
                              max_tokens=1, timeout=llm_mod.PROBE_TIMEOUT)
    except llm_mod.LLMConfigError as exc:
        raise HTTPException(400, str(exc))
    except llm_mod.LLMError as exc:
        if exc.status_code == 404:
            return {"ok": False, "model": model, "detail":
                    f"端點連線正常，但模型 {model} 不存在。請先用「拉取模型」選擇正確模型。"}
        if exc.status_code in (401, 403):
            return {"ok": False, "model": model, "detail":
                    f"金鑰無效或無權限（HTTP {exc.status_code}），請檢查 API Key。"}
        return {"ok": False, "model": model, "detail": str(exc)}
    return {"ok": True, "model": r.get("model") or model,
            "content": (r.get("content") or "")[:80], "picked": picked}


@app.post("/api/providers/{provider_id}/models")
def fetch_models(provider_id: str):
    p = need_db().get_provider(provider_id)
    if not p:
        raise HTTPException(404, "供應商不存在")
    return {"provider_id": provider_id, **_models_or_502(p)}


@app.post("/api/providers/{provider_id}/test")
def test_provider(provider_id: str):
    d = need_db()
    p = d.get_provider(provider_id)
    if not p:
        raise HTTPException(404, "供應商不存在")
    df = d.get_default()
    model = df["model"] if df["provider_id"] == provider_id else ""
    return _test_provider(p, model, "預設模型" if model else "")


class LLMProbeIn(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    provider_id: str | None = None   # 伺服器模式：金鑰留空時使用已存的金鑰


def _probe_provider(body: LLMProbeIn) -> dict:
    p = {"base_url": body.base_url.strip(), "api_key": body.api_key.strip()}
    if db is not None and body.provider_id:
        stored = db.get_provider(body.provider_id)
        if stored:
            p["base_url"] = p["base_url"] or stored["base_url"]
            p["api_key"] = p["api_key"] or stored.get("api_key", "")
    if not p["base_url"]:
        raise HTTPException(400, "請填 API 位址（base URL）")
    return p


@app.post("/api/llm/models")
def llm_models(body: LLMProbeIn):
    """無狀態：用請求帶來的 base_url / api_key 拉取模型（瀏覽器模式使用）。"""
    return _models_or_502(_probe_provider(body))


@app.post("/api/llm/test")
def llm_test(body: LLMProbeIn):
    return _test_provider(_probe_provider(body), body.model.strip(),
                          "指定模型" if body.model.strip() else "")


class DefaultIn(BaseModel):
    provider_id: str | None = None
    model: str | None = None


@app.get("/api/default")
def get_default():
    return need_db().get_default()


@app.put("/api/default")
def set_default(body: DefaultIn):
    d = need_db()
    if body.provider_id and not d.get_provider(body.provider_id):
        raise HTTPException(404, "供應商不存在")
    d.set_default(body.provider_id, body.model)
    return d.get_default()


# ---------------------------------------------------------------- Skills

class SkillIn(BaseModel):
    content: str | None = Field(None, max_length=600000)   # 完整 SKILL.md
    name: str | None = None
    description: str | None = None
    body: str | None = None
    enabled: bool = True


class SkillPatch(BaseModel):
    content: str | None = Field(None, max_length=600000)
    enabled: bool | None = None


def _skill_from_input(body: SkillIn) -> dict:
    try:
        if body.content:
            sk = skills_mod.parse_skill_md(body.content, fallback_name=body.name or "")
        else:
            md = f"---\nname: {body.name or ''}\ndescription: {json.dumps(body.description or '', ensure_ascii=False)}\n---\n{body.body or ''}"
            sk = skills_mod.parse_skill_md(md)
    except skills_mod.SkillError as exc:
        raise HTTPException(400, str(exc))
    sk["enabled"] = body.enabled
    return sk


def _skill_summary(s: dict, source: str | None = None) -> dict:
    return {"name": s["name"], "description": s.get("description", ""),
            "enabled": bool(s.get("enabled", True)), "source": source or s.get("source", "user"),
            "files": sorted((s.get("files") or {}).keys()),
            "size": len(s.get("body") or "")}


@app.get("/api/skills")
def list_skills():
    builtin = [_skill_summary(s, "folder") for s in FOLDER_SKILLS]
    if db is None:
        return {"skills": [], "builtin": builtin, "mode": MODE}
    return {"skills": [_skill_summary(s) for s in db.list_skills()], "builtin": builtin, "mode": MODE}


@app.get("/api/skills/builtin/{name}")
def get_builtin_skill(name: str):
    for s in FOLDER_SKILLS:
        if s["name"] == name:
            return {"skill": s}
    raise HTTPException(404, "skill 不存在")


@app.get("/api/skills/{name}")
def get_skill(name: str):
    s = need_db().get_skill(name)
    if not s:
        raise HTTPException(404, "skill 不存在")
    return {"skill": s}


@app.post("/api/skills", status_code=201)
def create_skill(body: SkillIn):
    sk = _skill_from_input(body)
    if db is None:
        return {"skill": sk, "stored": False}
    return {"skill": db.upsert_skill(sk), "stored": True}


@app.post("/api/skills/parse")
def parse_skill(body: SkillIn):
    return {"skill": _skill_from_input(body)}


@app.post("/api/skills/upload", status_code=201)
async def upload_skill(file: UploadFile = File(...)):
    data = await file.read(skills_mod.MAX_ZIP_BYTES + 1)
    try:
        parsed = skills_mod.parse_upload(file.filename or "", data)
    except skills_mod.SkillError as exc:
        raise HTTPException(400, str(exc))
    if db is None:
        return {"skills": parsed, "stored": False}
    return {"skills": [_skill_summary(db.upsert_skill(s)) for s in parsed], "stored": True}


@app.patch("/api/skills/{name}")
def update_skill(name: str, body: SkillPatch):
    d = need_db()
    s = d.get_skill(name)
    if not s:
        raise HTTPException(404, "skill 不存在")
    if body.content is not None:
        try:
            new = skills_mod.parse_skill_md(body.content, fallback_name=name)
        except skills_mod.SkillError as exc:
            raise HTTPException(400, str(exc))
        new["files"] = s.get("files") or {}
        new["enabled"] = s["enabled"] if body.enabled is None else body.enabled
        if new["name"] != name:
            d.delete_skill(name)
        s = d.upsert_skill(new)
    elif body.enabled is not None:
        s = d.set_skill_enabled(name, body.enabled)
    return {"skill": s}


@app.delete("/api/skills/{name}")
def delete_skill(name: str):
    if not need_db().delete_skill(name):
        raise HTTPException(404, "skill 不存在")
    return {"ok": True}


# ---------------------------------------------------------------- MCP（遠端；stdio 一律拒絕）

class MCPIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    url: str = Field(..., min_length=1, max_length=1000)
    transport: str = "auto"
    headers: dict | str | None = None
    enabled: bool = True
    command: str | None = None    # 只為了明確拒絕 stdio
    args: list | None = None


class MCPPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    url: str | None = None
    transport: str | None = None
    headers: dict | str | None = None   # 不送 / 空白 = 保留原本的標頭
    enabled: bool | None = None


def _public_mcp(s: dict) -> dict:
    out = dict(s)
    out["headers"] = {k: db_mod.mask_key(v) for k, v in (s.get("headers") or {}).items()}
    return out


def _validate_mcp(cfg: dict) -> dict:
    try:
        return mcp_client.validate_config(cfg)
    except (mcp_client.MCPError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/mcp")
def list_mcp():
    return {"servers": [_public_mcp(s) for s in need_db().list_mcp()]}


@app.post("/api/mcp", status_code=201)
def create_mcp(body: MCPIn):
    d = need_db()
    cfg = _validate_mcp(body.model_dump())
    try:
        s = d.create_mcp(f"mcp_{uuid.uuid4().hex[:12]}", cfg)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"新增失敗（名稱可能重複）：{exc}")
    return {"server": _public_mcp(s)}


@app.patch("/api/mcp/{sid}")
def update_mcp(sid: str, body: MCPPatch):
    d = need_db()
    cur = d.get_mcp(sid)
    if not cur:
        raise HTTPException(404, "MCP 伺服器不存在")
    data = body.model_dump(exclude_unset=True)
    if "headers" in data and (data["headers"] in (None, "", {}) ):
        data.pop("headers")
    merged = {**cur, **data}
    cfg = _validate_mcp(merged)
    try:
        s = d.update_mcp(sid, {k: cfg[k] for k in ("name", "url", "transport", "enabled")} |
                         ({"headers": cfg["headers"]} if "headers" in data else {}))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"更新失敗：{exc}")
    return {"server": _public_mcp(s)}


@app.delete("/api/mcp/{sid}")
def delete_mcp(sid: str):
    if not need_db().delete_mcp(sid):
        raise HTTPException(404, "MCP 伺服器不存在")
    return {"ok": True}


def _run_mcp_test(cfg: dict) -> dict:
    try:
        return mcp_client.test_server(cfg, url_check=outbound_check)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"網址被封鎖：{exc}"}
    except mcp_client.MCPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"連線失敗：{exc}"}


@app.post("/api/mcp/{sid}/test")
def test_mcp_stored(sid: str):
    s = need_db().get_mcp(sid)
    if not s:
        raise HTTPException(404, "MCP 伺服器不存在")
    return _run_mcp_test(s)


class MCPTestIn(MCPIn):
    id: str | None = None   # 伺服器模式：標頭留空時使用已存的標頭


@app.post("/api/mcp/test")
def test_mcp(body: MCPTestIn):
    """用請求帶來的設定測試連線（兩種模式皆可）。"""
    cfg = body.model_dump()
    if db is not None and body.id and not cfg.get("headers"):
        stored = db.get_mcp(body.id)
        if stored:
            cfg["headers"] = stored.get("headers") or {}
    cfg = _validate_mcp(cfg)
    return _run_mcp_test(cfg)


# ---------------------------------------------------------------- 長期記憶（伺服器模式）

class MemoryIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=4000)
    tags: str = ""


@app.get("/api/memories")
def list_memories(q: str = ""):
    mems = need_db().list_memories()
    if q:
        mems = tools_mod.search_memories(mems, q, 100)
    return {"memories": mems}


@app.post("/api/memories", status_code=201)
def add_memory(body: MemoryIn):
    return {"memory": need_db().add_memory(body.content.strip(), body.tags.strip())}


@app.delete("/api/memories/{mid}")
def delete_memory(mid: str):
    if not need_db().delete_memory(mid):
        raise HTTPException(404, "記憶不存在")
    return {"ok": True}


# ---------------------------------------------------------------- 工作區檔案（上傳 / 列表 / 下載）

@app.get("/api/files")
def list_ws_files(client_id: str | None = None):
    ws = workspace_for(client_id)
    root = os.path.realpath(ws)
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in (".kite_tmp", ".git", "__pycache__", "node_modules")]
        for fn in fns:
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({"path": rel, "size": st.st_size, "mtime": st.st_mtime,
                        "url": file_url_for(client_id)(rel)})
            if len(out) >= 1000:
                break
    out.sort(key=lambda x: x["path"])
    return {"files": out}


@app.post("/api/files/upload", status_code=201)
async def upload_files(files: list[UploadFile] = File(...), dir: str = Form("uploads"),
                       client_id: str | None = Form(None)):
    ws = workspace_for(client_id)
    saved = []
    for f in files:
        name = os.path.basename((f.filename or "").replace("\\", "/")) or f"file_{uuid.uuid4().hex[:6]}"
        try:
            target = tools_mod.safe_path(ws, os.path.join(dir or ".", name))
        except PermissionError as exc:
            raise HTTPException(400, str(exc))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        total = 0
        with open(target, "wb") as out:
            while True:
                chunk = await f.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > UPLOAD_MAX_BYTES:
                    out.close()
                    os.remove(target)
                    raise HTTPException(413, f"檔案過大（上限 {UPLOAD_MAX_BYTES // 1024 // 1024}MB）")
                out.write(chunk)
        rel = os.path.relpath(target, os.path.realpath(ws)).replace(os.sep, "/")
        saved.append({"path": rel, "size": total, "url": file_url_for(client_id)(rel)})
    return {"files": saved}


@app.get("/api/files/{path:path}")
def download_file(path: str, client_id: str | None = None):
    ws = workspace_for(client_id)
    try:
        full = tools_mod.safe_path(ws, path)
    except PermissionError:
        raise HTTPException(403, "路徑超出工作區")
    if not os.path.isfile(full):
        raise HTTPException(404, "檔案不存在")
    return FileResponse(full, filename=os.path.basename(full))


@app.delete("/api/files/{path:path}")
def delete_ws_file(path: str, client_id: str | None = None):
    ws = workspace_for(client_id)
    try:
        full = tools_mod.safe_path(ws, path)
    except PermissionError:
        raise HTTPException(403, "路徑超出工作區")
    if full == os.path.realpath(ws) or not os.path.exists(full):
        raise HTTPException(404, "檔案不存在")
    if os.path.isdir(full):
        shutil.rmtree(full)
    else:
        os.remove(full)
    return {"ok": True}


# ---------------------------------------------------------------- main

if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    print(f"🚀 Kite Agent {VERSION} 啟動：http://{host}:{port}  "
          f"(模式={'伺服器（Turso）' if MODE == 'server' else '瀏覽器儲存'}, "
          f"密碼={'已啟用' if HAS_PASSWORD else '未啟用'})")
    if DISABLED:
        print("ℹ️ 停用的工具：" + ", ".join(sorted(DISABLED)))
    uvicorn.run(app, host=host, port=port, log_level="info", timeout_keep_alive=75)

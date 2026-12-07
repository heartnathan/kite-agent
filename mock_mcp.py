"""本機測試用的假遠端 MCP 伺服器（不進 docker image）。

同時提供兩種傳輸：
  Streamable HTTP：POST /mcp（?sse=1 時以 SSE 回應），會發 Mcp-Session-Id
  舊版 SSE：GET /sse 取得 endpoint，再 POST /messages?session=...
需要標頭 Authorization: Bearer t0k（測試自訂標頭）。
2.4.4 測試用的查詢參數（POST /mcp?...）：
  strid=1     回應的 id 改成字串
  ping=1      非 initialize 的請求以 SSE 回應，先送伺服器端 ping，等用戶端回覆後才送結果
  resume=1    非 initialize 的請求：SSE 只送一個帶 id 的空事件就斷線，結果要用 GET + Last-Event-ID 續傳取得
  hang=1      非 initialize 的請求：SSE 只送 keep-alive 註解，永遠不回結果
  wrongid=1   非 initialize 的請求：SSE 回一個 id 對不上的結果，然後只送 keep-alive
  ver=X       initialize 回應的 protocolVersion 改成 X
  pages=inf / same   tools/list 永遠有 nextCursor（遞增 / 重複同一個）
工具：echo(text)、add(a, b)、sleep(seconds)、delete_item(id)、remove_thing(id)、update_note(text)
權限模式測試用的 annotations：
  echo / add      readOnlyHint=true（只讀模式可用）
  sleep           沒有 annotations、名稱無害（智能模式自動執行）
  delete_item     destructiveHint=true（智能模式需核准）
  remove_thing    沒有 annotations、名稱像刪除（智能模式以名稱判斷需核准）
  update_note     readOnlyHint=false、destructiveHint=false（智能模式自動執行、只讀模式隱藏）
"""
import asyncio
import json
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

app = FastAPI()
TOKEN = "Bearer t0k"
SESSIONS: set[str] = set()
SSE_QUEUES: dict[str, asyncio.Queue] = {}

TOOLS = [
    {"name": "echo", "description": "回傳輸入文字", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "add", "description": "兩數相加", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}},
    {"name": "sleep", "description": "睡幾秒",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "delete_item", "description": "刪除項目",
     "annotations": {"readOnlyHint": False, "destructiveHint": True},
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "remove_thing", "description": "移除東西（沒有 annotations）",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "update_note", "description": "更新筆記",
     "annotations": {"readOnlyHint": False, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
]


NOTIFS: list[dict] = []            # 收到的 notifications（含 notifications/cancelled）
CLIENT_REPLIES: list[dict] = []     # 用戶端對伺服器請求（ping）的回覆
LAST_EVENT_IDS: list[str] = []      # GET /mcp 續傳時收到的 Last-Event-ID
RESUME: dict[str, dict] = {}        # 事件 id → 待續傳的結果
INIT_PARAMS: list[dict] = []


async def handle(msg: dict, q=None):
    method, rid = msg.get("method"), msg.get("id")
    q = q or {}
    if rid is None:
        return None  # notification
    if method == "initialize":
        INIT_PARAMS.append(msg.get("params") or {})
        ver = q.get("ver") or (msg.get("params") or {}).get("protocolVersion", "2025-06-18")
        result = {"protocolVersion": ver, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "mock-mcp", "version": "1.0"}}
    elif method == "tools/list" and q.get("pages"):
        cur = (msg.get("params") or {}).get("cursor") or "0"
        nxt = "same" if q["pages"] == "same" else str(int(cur if cur.isdigit() else 0) + 1)
        result = {"tools": [{"name": f"t{cur}", "inputSchema": {"type": "object"}}], "nextCursor": nxt}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        args = p.get("arguments") or {}
        name = p.get("name")
        if name == "echo":
            result = {"content": [{"type": "text", "text": "echo:" + str(args.get("text"))}]}
        elif name == "add":
            result = {"content": [{"type": "text", "text": str(args.get("a", 0) + args.get("b", 0))}]}
        elif name in ("delete_item", "remove_thing"):
            result = {"content": [{"type": "text", "text": f"{name}:" + str(args.get("id"))}]}
        elif name == "update_note":
            result = {"content": [{"type": "text", "text": "noted:" + str(args.get("text"))}]}
        elif name == "sleep":
            await asyncio.sleep(float(args.get("seconds", 1)))
            result = {"content": [{"type": "text", "text": "slept"}]}
        else:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no tool {name}"}}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


@app.post("/mcp")
async def mcp_post(request: Request):
    if request.headers.get("authorization") != TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    msg = await request.json()
    q = dict(request.query_params)
    if isinstance(msg, dict) and "method" not in msg:      # 用戶端回覆伺服器的請求（ping）
        CLIENT_REPLIES.append(msg)
        return Response(status_code=202)
    if isinstance(msg, dict) and msg.get("id") is None:
        NOTIFS.append(msg)
    headers = {}
    if msg.get("method") == "initialize":
        sid = uuid.uuid4().hex
        SESSIONS.add(sid)
        headers["Mcp-Session-Id"] = sid
    else:
        sid = request.headers.get("mcp-session-id")
        if sid not in SESSIONS:
            return JSONResponse({"error": "bad session"}, status_code=404)
    resp = await handle(msg, q)
    if resp is None:
        return Response(status_code=202, headers=headers)
    if q.get("strid"):
        resp["id"] = str(resp["id"])
    special = msg.get("method") != "initialize" and next(
        (k for k in ("ping", "resume", "hang", "wrongid") if q.get(k)), None)
    if special:
        return StreamingResponse(_special_stream(special, resp), media_type="text/event-stream",
                                 headers=headers)
    if request.query_params.get("sse"):
        async def gen():
            yield "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                                                          "params": {}}) + "\n\n"
            yield "event: message\ndata: " + json.dumps(resp) + "\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)
    return JSONResponse(resp, headers=headers)


async def _special_stream(kind: str, resp: dict):
    if kind == "ping":
        pid = "srv-" + uuid.uuid4().hex[:6]
        yield "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": pid, "method": "ping"}) + "\n\n"
        for _ in range(100):
            if any(r.get("id") == pid for r in CLIENT_REPLIES):
                break
            await asyncio.sleep(0.03)
        yield "event: message\ndata: " + json.dumps(resp) + "\n\n"
    elif kind == "resume":
        eid = "ev-" + uuid.uuid4().hex[:6]
        RESUME[eid] = resp
        yield f"id: {eid}\nretry: 50\ndata: \n\n"          # 規格中的「priming」事件，接著斷線
    else:
        if kind == "wrongid":
            yield "event: message\ndata: " + json.dumps({**resp, "id": 987654}) + "\n\n"
        for _ in range(6000):
            yield ": keep-alive\n\n"
            await asyncio.sleep(0.1)


@app.get("/mcp")
async def mcp_get(request: Request):
    """Streamable HTTP 的 GET：只支援帶 Last-Event-ID 的續傳。"""
    if request.headers.get("authorization") != TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    eid = request.headers.get("last-event-id", "")
    LAST_EVENT_IDS.append(eid)
    resp = RESUME.pop(eid, None)
    if resp is None:
        return Response(status_code=405)

    async def gen():
        yield f"id: {eid}-2\nevent: message\ndata: " + json.dumps(resp) + "\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.delete("/mcp")
async def mcp_delete(request: Request):
    SESSIONS.discard(request.headers.get("mcp-session-id"))
    return Response(status_code=204)


# ---- 舊版 SSE 傳輸 ----
@app.get("/sse")
async def sse(request: Request):
    if request.headers.get("authorization") != TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = uuid.uuid4().hex
    q: asyncio.Queue = asyncio.Queue()
    SSE_QUEUES[sid] = q

    async def gen():
        yield f"event: endpoint\ndata: /messages?session={sid}\n\n"
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), 10)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield "event: message\ndata: " + json.dumps(item) + "\n\n"
        finally:
            SSE_QUEUES.pop(sid, None)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/messages")
async def messages(request: Request):
    q = SSE_QUEUES.get(request.query_params.get("session", ""))
    if q is None:
        return JSONResponse({"error": "no session"}, status_code=404)
    msg = await request.json()

    async def work():
        resp = await handle(msg)
        if resp is not None:
            await q.put(resp)

    asyncio.create_task(work())
    return Response(status_code=202)


@app.get("/hangsse")
async def hangsse(request: Request):
    """舊版 SSE：只送 keep-alive 註解，永遠不送 endpoint。"""
    async def gen():
        for _ in range(6000):
            yield ": keep-alive\n\n"
            await asyncio.sleep(0.1)
    return StreamingResponse(gen(), media_type="text/event-stream")


# streamable 不支援時 auto 模式應退回 SSE：/legacy/sse 只有 GET，POST 回 405
@app.get("/legacy")
async def legacy(request: Request):
    return await sse(request)


# ---- 2.4.2：User-Agent / 轉址 / auto 順序 測試 ----
from fastapi.responses import HTMLResponse, RedirectResponse  # noqa: E402

LOG: list[dict] = []   # 每個請求：method / path / user-agent / authorization 標頭（全部值）
GFE_403 = ("<html><head><meta charset=utf-8><title>403 Forbidden</title></head><body>"
           "<h1>Error: Forbidden</h1><h2>Your client does not have permission to get URL "
           "<code>/gfe/mcp</code> from this server.</h2></body></html>")


class _LogMiddleware:
    """純 ASGI 中介層（不包住串流回應，避免影響 SSE）。"""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            hs = [(k.decode().lower(), v.decode("latin-1")) for k, v in scope.get("headers", [])]
            LOG.append({"method": scope["method"], "path": scope["path"],
                        "ua": next((v for k, v in hs if k == "user-agent"), ""),
                        "auth": [v for k, v in hs if k == "authorization"],
                        "host": next((v for k, v in hs if k == "host"), ""),
                        "h": dict(hs)})
        await self.inner(scope, receive, send)


app.add_middleware(_LogMiddleware)


@app.api_route("/r{code}/mcp", methods=["GET", "POST", "DELETE"])
async def redirect_mcp(code: int):
    # 例如 /mcp → /mcp/ 這類轉址；301/302 若被當成 GET 會打到沒有 GET 的 /mcp
    return RedirectResponse("/mcp", status_code=code)


@app.api_route("/gfe/mcp", methods=["GET", "POST", "DELETE"])
async def gfe(request: Request):
    """模擬前端 WAF：GET 或 python-httpx 的 User-Agent 一律 403（HTML 頁面）。"""
    if request.method == "GET" or request.headers.get("user-agent", "").lower().startswith("python-httpx"):
        return HTMLResponse(GFE_403, status_code=403)
    if request.method == "DELETE":
        return await mcp_delete(request)
    return await mcp_post(request)


@app.api_route("/gone", methods=["GET", "POST"])
async def gone():
    return JSONResponse({"error": "nope"}, status_code=404)


# ---- 2.4.4：跨來源轉址、HTML 200 ----
@app.api_route("/xo/mcp", methods=["GET", "POST", "DELETE"])
async def cross_origin(request: Request):
    """127.0.0.1 → localhost（不同來源）。"""
    return RedirectResponse(f"http://localhost:{request.url.port}/mcp", status_code=307)


@app.api_route("/html200/mcp", methods=["GET", "POST", "DELETE"])
async def html200_redirect():
    return RedirectResponse("/html200/page", status_code=307)


@app.api_route("/html200/page", methods=["GET", "POST"])
async def html200_page():
    return HTMLResponse("<html><body><h1>Welcome</h1>登入頁</body></html>", status_code=200)

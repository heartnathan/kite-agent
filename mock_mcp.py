"""Fake remote MCP server for local tests (not in the docker image).

Serves two transports:
  Streamable HTTP: POST /mcp (SSE response with ?sse=1), issues Mcp-Session-Id
  legacy SSE: GET /sse for the endpoint, then POST /messages?session=...
Requires the header Authorization: Bearer t0k (tests custom headers).
Query parameters for the 2.4.4 tests (POST /mcp?...):
  strid=1     the response id becomes a string
  ping=1      non-initialize requests answer over SSE: a server ping first, the result only after the client replies
  resume=1    non-initialize requests: SSE sends one empty event with an id and disconnects; the result must be resumed with GET + Last-Event-ID
  hang=1      non-initialize requests: SSE sends only keep-alive comments and never a result
  wrongid=1   non-initialize requests: SSE returns a result with a mismatched id, then only keep-alives
  ver=X       the initialize response's protocolVersion becomes X
  pages=inf / same   tools/list always has a nextCursor (incrementing / always the same)
Tools: echo(text), add(a, b), sleep(seconds), delete_item(id), remove_thing(id), update_note(text)
annotations for the permission-mode tests:
  echo / add      readOnlyHint=true (available in read-only mode)
  sleep           no annotations, harmless name (runs automatically in smart mode)
  delete_item     destructiveHint=true (needs approval in smart mode)
  remove_thing    no annotations, delete-like name (smart mode asks for approval based on the name)
  update_note     readOnlyHint=false, destructiveHint=false (runs automatically in smart mode, hidden in read-only mode)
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
    {"name": "echo", "description": "Return the input text", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "add", "description": "Add two numbers", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}},
    {"name": "sleep", "description": "Sleep for a few seconds",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "delete_item", "description": "Delete an item",
     "annotations": {"readOnlyHint": False, "destructiveHint": True},
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "remove_thing", "description": "Remove a thing (no annotations)",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "update_note", "description": "Update a note",
     "annotations": {"readOnlyHint": False, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
]


NOTIFS: list[dict] = []            # notifications received (including notifications/cancelled)
CLIENT_REPLIES: list[dict] = []     # client replies to server requests (ping)
LAST_EVENT_IDS: list[str] = []      # Last-Event-ID values received when resuming with GET /mcp
RESUME: dict[str, dict] = {}        # event id → result waiting to be resumed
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
    if isinstance(msg, dict) and "method" not in msg:      # a client reply to a server request (ping)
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
        yield f"id: {eid}\nretry: 50\ndata: \n\n"          # the spec's "priming" event, then disconnect
    else:
        if kind == "wrongid":
            yield "event: message\ndata: " + json.dumps({**resp, "id": 987654}) + "\n\n"
        for _ in range(6000):
            yield ": keep-alive\n\n"
            await asyncio.sleep(0.1)


@app.get("/mcp")
async def mcp_get(request: Request):
    """Streamable HTTP GET: only resuming with Last-Event-ID is supported."""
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


# ---- legacy SSE transport ----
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
    """Legacy SSE: sends only keep-alive comments, never the endpoint."""
    async def gen():
        for _ in range(6000):
            yield ": keep-alive\n\n"
            await asyncio.sleep(0.1)
    return StreamingResponse(gen(), media_type="text/event-stream")


# auto mode should fall back to SSE when streamable is unsupported: /legacy/sse has GET only, POST returns 405
@app.get("/legacy")
async def legacy(request: Request):
    return await sse(request)


# ---- 2.4.2: User-Agent / redirect / auto order tests ----
from fastapi.responses import HTMLResponse, RedirectResponse  # noqa: E402

LOG: list[dict] = []   # per request: method / path / user-agent / authorization headers (all values)
GFE_403 = ("<html><head><meta charset=utf-8><title>403 Forbidden</title></head><body>"
           "<h1>Error: Forbidden</h1><h2>Your client does not have permission to get URL "
           "<code>/gfe/mcp</code> from this server.</h2></body></html>")


class _LogMiddleware:
    """Pure ASGI middleware (does not wrap streaming responses, so SSE is unaffected)."""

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
    # redirects such as /mcp → /mcp/; a 301/302 followed as GET would hit /mcp, which has no GET
    return RedirectResponse("/mcp", status_code=code)


@app.api_route("/gfe/mcp", methods=["GET", "POST", "DELETE"])
async def gfe(request: Request):
    """Simulates a front-end WAF: GET or the python-httpx User-Agent always gets 403 (an HTML page)."""
    if request.method == "GET" or request.headers.get("user-agent", "").lower().startswith("python-httpx"):
        return HTMLResponse(GFE_403, status_code=403)
    if request.method == "DELETE":
        return await mcp_delete(request)
    return await mcp_post(request)


@app.api_route("/gone", methods=["GET", "POST"])
async def gone():
    return JSONResponse({"error": "nope"}, status_code=404)


# ---- 2.4.4: cross-origin redirect, HTML 200 ----
@app.api_route("/xo/mcp", methods=["GET", "POST", "DELETE"])
async def cross_origin(request: Request):
    """127.0.0.1 → localhost (a different origin)."""
    return RedirectResponse(f"http://localhost:{request.url.port}/mcp", status_code=307)


@app.api_route("/html200/mcp", methods=["GET", "POST", "DELETE"])
async def html200_redirect():
    return RedirectResponse("/html200/page", status_code=307)


@app.api_route("/html200/page", methods=["GET", "POST"])
async def html200_page():
    return HTMLResponse("<html><body><h1>Welcome</h1>Sign-in page</body></html>", status_code=200)

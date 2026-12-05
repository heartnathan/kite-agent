"""本機測試用的假遠端 MCP 伺服器（不進 docker image）。

同時提供兩種傳輸：
  Streamable HTTP：POST /mcp（?sse=1 時以 SSE 回應），會發 Mcp-Session-Id
  舊版 SSE：GET /sse 取得 endpoint，再 POST /messages?session=...
需要標頭 Authorization: Bearer t0k（測試自訂標頭）。
工具：echo(text)、add(a, b)、sleep(seconds)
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
    {"name": "echo", "description": "回傳輸入文字",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "add", "description": "兩數相加",
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}},
    {"name": "sleep", "description": "睡幾秒",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
]


async def handle(msg: dict):
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None  # notification
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "mock-mcp", "version": "1.0"}}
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
    headers = {}
    if msg.get("method") == "initialize":
        sid = uuid.uuid4().hex
        SESSIONS.add(sid)
        headers["Mcp-Session-Id"] = sid
    else:
        sid = request.headers.get("mcp-session-id")
        if sid not in SESSIONS:
            return JSONResponse({"error": "bad session"}, status_code=404)
    resp = await handle(msg)
    if resp is None:
        return Response(status_code=202, headers=headers)
    if request.query_params.get("sse"):
        async def gen():
            yield "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                                                          "params": {}}) + "\n\n"
            yield "event: message\ndata: " + json.dumps(resp) + "\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)
    return JSONResponse(resp, headers=headers)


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


# streamable 不支援時 auto 模式應退回 SSE：/legacy/sse 只有 GET，POST 回 405
@app.get("/legacy")
async def legacy(request: Request):
    return await sse(request)

"""遠端 MCP 用戶端（純 Python，自行實作 JSON-RPC over HTTP）。

支援傳輸：
  - streamable_http：MCP 2025-03-26 Streamable HTTP（POST，回應可為 JSON 或 SSE）
  - sse：舊版 HTTP+SSE（GET 串流取得 endpoint，再 POST 訊息，回應走 SSE）
  - auto（預設）：先試 streamable_http，初始化失敗（404/405/400）再改用 sse
刻意不支援 stdio（不在伺服器上啟動任意本機程式）。
"""
from __future__ import annotations

import itertools
import json
import re
import threading
from urllib.parse import urljoin

import httpx

from runctl import Cancelled, CancelToken, run_cancellable

PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "kite-agent", "version": "2.0.0"}


class MCPError(RuntimeError):
    pass


def validate_config(cfg: dict) -> dict:
    """正規化並驗證伺服器設定；stdio 一律拒絕。"""
    transport = (cfg.get("transport") or "auto").strip().lower().replace("-", "_")
    if transport in ("streamable", "http", "streamablehttp"):
        transport = "streamable_http"
    if transport == "stdio" or cfg.get("command") or cfg.get("args"):
        raise MCPError("不支援 stdio MCP 伺服器：只接受遠端 Streamable HTTP 或 SSE 網址")
    if transport not in ("auto", "streamable_http", "sse"):
        raise MCPError(f"未知的傳輸方式：{transport}（可用 auto / streamable_http / sse）")
    url = (cfg.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise MCPError("MCP 伺服器網址必須是 http:// 或 https://")
    name = (cfg.get("name") or "").strip()
    if not name:
        raise MCPError("MCP 伺服器需要名稱")
    headers = cfg.get("headers") or {}
    if isinstance(headers, str):
        headers = parse_headers_text(headers)
    if not isinstance(headers, dict):
        raise MCPError("headers 必須是物件")
    return {**cfg, "name": name, "url": url, "transport": transport,
            "headers": {str(k): str(v) for k, v in headers.items()},
            "enabled": bool(cfg.get("enabled", True))}


def parse_headers_text(text: str) -> dict:
    """支援 JSON 物件，或每行一個「Key: Value」。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        return json.loads(text)
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _iter_sse(lines):
    """把 iter_lines 轉為 (event, data) 序列。"""
    event, data = "message", []
    for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, val = line.partition(":")
        if val.startswith(" "):
            val = val[1:]
        if field == "event":
            event = val
        elif field == "data":
            data.append(val)
    if data:
        yield event, "\n".join(data)


class MCPClient:
    def __init__(self, cfg: dict, cancel: CancelToken | None = None,
                 timeout: float | None = None):
        self.cfg = validate_config(cfg)
        self.cancel = cancel or CancelToken()
        self.timeout = timeout          # None = 不設逾時（可用停止按鈕中斷）
        self.transport = self.cfg["transport"]
        self.session_id: str | None = None
        self.server_info: dict = {}
        self._ids = itertools.count(1)
        self._client = httpx.Client(timeout=timeout, follow_redirects=True)
        self._hid = self.cancel.register(self._client.close)
        # SSE 傳輸用
        self._sse_resp = None
        self._sse_thread = None
        self._endpoint: str | None = None
        self._pending: dict[int, dict] = {}
        self._cond = threading.Condition()
        self._sse_error: str | None = None
        self._closed = False

    # ---------------- 公開 API ----------------
    def connect(self) -> dict:
        if self.transport == "auto":
            try:
                self.transport = "streamable_http"
                return self._initialize()
            except MCPError as exc:
                if getattr(exc, "status", None) in (400, 404, 405, 406):
                    self.transport = "sse"
                    self.session_id = None
                    return self._initialize()
                raise
        return self._initialize()

    def list_tools(self) -> list[dict]:
        tools, cursor = [], None
        for _ in range(50):
            params = {"cursor": cursor} if cursor else {}
            res = self.request("tools/list", params)
            tools.extend(res.get("tools") or [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.transport == "streamable_http" and self.session_id:
                try:
                    self._client.delete(self.cfg["url"], headers=self._headers(),
                                        timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            if self._sse_resp is not None:
                try:
                    self._sse_resp.close()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self.cancel.unregister(self._hid)
            self._client.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *a):
        self.close()

    # ---------------- 內部 ----------------
    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Accept": "application/json, text/event-stream",
             "Content-Type": "application/json"}
        h.update(self.cfg.get("headers") or {})
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.server_info:
            h["MCP-Protocol-Version"] = self.server_info.get(
                "protocolVersion", PROTOCOL_VERSION)
        if extra:
            h.update(extra)
        return h

    def _initialize(self) -> dict:
        if self.transport == "sse":
            self._open_sse()
        res = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        self.server_info = res if isinstance(res, dict) else {}
        self.notify("notifications/initialized")
        return self.server_info

    def notify(self, method: str, params: dict | None = None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        try:
            if self.transport == "sse":
                self._client.post(self._endpoint, json=msg, headers=self._headers())
            else:
                self._client.post(self.cfg["url"], json=msg, headers=self._headers())
        except httpx.HTTPError:
            pass

    def request(self, method: str, params: dict | None = None):
        self.cancel.raise_if()
        rid = next(self._ids)
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        try:
            if self.transport == "sse":
                resp = self._request_sse(rid, msg)
            else:
                resp = self._request_http(rid, msg)
        except httpx.HTTPError as exc:
            if self.cancel.is_set():
                raise Cancelled() from exc
            raise MCPError(f"MCP 連線失敗：{exc}") from exc
        if "error" in resp and resp["error"]:
            err = resp["error"]
            raise MCPError(f"MCP 錯誤 {err.get('code')}：{err.get('message')}")
        return resp.get("result") or {}

    # ---- Streamable HTTP ----
    def _request_http(self, rid: int, msg: dict) -> dict:
        with self._client.stream("POST", self.cfg["url"], json=msg,
                                 headers=self._headers()) as r:
            if r.status_code >= 400:
                body = r.read().decode("utf-8", "replace")[:300]
                e = MCPError(f"MCP HTTP {r.status_code}：{body}")
                e.status = r.status_code
                raise e
            sid = r.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            ctype = r.headers.get("content-type", "")
            if "text/event-stream" in ctype:
                for _ev, data in _iter_sse(r.iter_lines()):
                    self.cancel.raise_if()
                    found = self._match(data, rid)
                    if found is not None:
                        return found
                raise MCPError("MCP 串流結束但沒有收到回應")
            raw = r.read().decode("utf-8", "replace")
            found = self._match(raw, rid)
            if found is None:
                raise MCPError(f"MCP 回應格式不正確：{raw[:200]}")
            return found

    @staticmethod
    def _match(data: str, rid: int):
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return None
        items = obj if isinstance(obj, list) else [obj]
        for it in items:
            if isinstance(it, dict) and it.get("id") == rid and (
                    "result" in it or "error" in it):
                return it
        return None

    # ---- 舊版 SSE ----
    def _open_sse(self):
        req = self._client.build_request(
            "GET", self.cfg["url"],
            headers={**(self.cfg.get("headers") or {}), "Accept": "text/event-stream"})
        try:
            self._sse_resp = self._client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise MCPError(f"SSE 連線失敗：{exc}") from exc
        if self._sse_resp.status_code >= 400:
            code = self._sse_resp.status_code
            self._sse_resp.close()
            e = MCPError(f"SSE HTTP {code}")
            e.status = code
            raise e
        self._sse_thread = threading.Thread(target=self._sse_reader, daemon=True)
        self._sse_thread.start()
        with self._cond:
            while self._endpoint is None and self._sse_error is None:
                self._cond.wait(0.5)
                if self.cancel.is_set():
                    raise Cancelled()
        if self._sse_error:
            raise MCPError(self._sse_error)

    def _sse_reader(self):
        try:
            for event, data in _iter_sse(self._sse_resp.iter_lines()):
                if event == "endpoint":
                    with self._cond:
                        self._endpoint = urljoin(self.cfg["url"], data.strip())
                        self._cond.notify_all()
                    continue
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for it in obj if isinstance(obj, list) else [obj]:
                    if isinstance(it, dict) and "id" in it and (
                            "result" in it or "error" in it):
                        with self._cond:
                            self._pending[it["id"]] = it
                            self._cond.notify_all()
            err = "SSE 串流已結束"
        except Exception as exc:  # noqa: BLE001
            err = f"SSE 串流中斷：{exc}"
        with self._cond:
            self._sse_error = err
            self._cond.notify_all()

    def _request_sse(self, rid: int, msg: dict) -> dict:
        r = self._client.post(self._endpoint, json=msg, headers=self._headers())
        if r.status_code >= 400:
            raise MCPError(f"MCP HTTP {r.status_code}：{r.text[:300]}")
        # 有些伺服器直接在 POST 回應裡回 JSON
        if r.content:
            found = self._match(r.text, rid)
            if found is not None:
                return found
        with self._cond:
            while rid not in self._pending:
                if self._sse_error and rid not in self._pending:
                    raise MCPError(self._sse_error)
                self._cond.wait(0.5)
                if self.cancel.is_set():
                    raise Cancelled()
            return self._pending.pop(rid)


# ---------------------------------------------------------------- 工具名稱對應

def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s or "").strip("_") or "x"


def tool_fn_name(server: str, tool: str) -> str:
    name = f"mcp__{_slug(server)}__{_slug(tool)}"
    return name[:64]


def tool_result_text(result: dict, limit: int = 20000) -> dict:
    """把 tools/call 結果轉成給 LLM 看的精簡 dict。"""
    parts = []
    for c in result.get("content") or []:
        t = c.get("type")
        if t == "text":
            parts.append(c.get("text", ""))
        elif t == "resource":
            res = c.get("resource") or {}
            parts.append(res.get("text") or f"[資源 {res.get('uri', '')}]")
        elif t in ("image", "audio"):
            parts.append(f"[{t}：{c.get('mimeType', '')}，{len(c.get('data', ''))} 字元 base64，已省略]")
        else:
            parts.append(json.dumps(c, ensure_ascii=False)[:2000])
    text = "\n".join(parts)
    if result.get("structuredContent") and not text:
        text = json.dumps(result["structuredContent"], ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + f"\n…（已截斷，共 {len(text)} 字）"
    return {"ok": not result.get("isError"), "content": text}


# ---------------------------------------------------------------- 一次執行用的管理器

import hashlib as _hashlib
import time as _time

_TOOL_CACHE: dict[str, tuple[float, list]] = {}
_TOOL_CACHE_TTL = 300.0
_CACHE_LOCK = threading.Lock()


def _cfg_key(cfg: dict) -> str:
    raw = json.dumps([cfg.get("url"), cfg.get("transport"), cfg.get("headers") or {}],
                     sort_keys=True)
    return _hashlib.sha256(raw.encode()).hexdigest()


class MCPManager:
    """在一次 agent 執行中管理多個遠端 MCP 伺服器：列工具、路由呼叫、結束時關閉。"""

    def __init__(self, servers: list[dict], cancel: CancelToken, url_check=None):
        self.cancel = cancel
        self.url_check = url_check          # callable(url) -> None / raise
        self.servers: dict[str, dict] = {}
        self.errors: dict[str, str] = {}
        for s in servers or []:
            try:
                cfg = validate_config(s)
            except MCPError as exc:
                self.errors[s.get("name") or "?"] = str(exc)
                continue
            if cfg["enabled"]:
                self.servers[cfg["name"]] = cfg
        self.routes: dict[str, tuple[str, str]] = {}   # fn_name -> (server, tool)
        self.specs: list[dict] = []
        self.annotations: dict[str, dict] = {}         # fn_name -> MCP tool annotations（權限模式用）
        self._clients: dict[str, MCPClient] = {}
        self._lock = threading.Lock()

    def _client(self, server: str) -> MCPClient:
        with self._lock:
            c = self._clients.get(server)
            if c is None:
                cfg = self.servers[server]
                if self.url_check:
                    self.url_check(cfg["url"])
                c = MCPClient(cfg, cancel=self.cancel)
                c.connect()
                self._clients[server] = c
            return c

    def discover(self) -> list[dict]:
        """取得所有啟用伺服器的工具（快取 5 分鐘），回傳 function specs。"""
        for name, cfg in self.servers.items():
            key = _cfg_key(cfg)
            with _CACHE_LOCK:
                hit = _TOOL_CACHE.get(key)
            tools = None
            if hit and _time.time() - hit[0] < _TOOL_CACHE_TTL:
                tools = hit[1]
            else:
                try:
                    tools = run_cancellable(lambda: self._client(name).list_tools(), self.cancel)
                    with _CACHE_LOCK:
                        _TOOL_CACHE[key] = (_time.time(), tools)
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.errors[name] = str(exc)
                    continue
            for t in tools:
                fn = tool_fn_name(name, t.get("name", ""))
                base, n = fn, 2
                while fn in self.routes:
                    fn = f"{base[:60]}_{n}"
                    n += 1
                self.routes[fn] = (name, t.get("name", ""))
                ann = t.get("annotations")
                self.annotations[fn] = dict(ann) if isinstance(ann, dict) else {}
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                if schema.get("type") != "object":
                    schema = {"type": "object", "properties": {}}
                self.specs.append({"type": "function", "function": {
                    "name": fn,
                    "description": f"[MCP:{name}] " + (t.get("description") or t.get("name", ""))[:1000],
                    "parameters": schema}})
        return self.specs

    def call(self, fn_name: str, arguments: dict) -> dict:
        server, tool = self.routes[fn_name]
        last = None
        for attempt in range(2):          # 連線失效時重連一次
            try:
                res = run_cancellable(lambda: self._client(server).call_tool(tool, arguments), self.cancel)
                return tool_result_text(res)
            except Cancelled:
                raise
            except MCPError as exc:
                last = exc
                if "MCP 錯誤" in str(exc):   # 伺服器明確回錯，不重試
                    break
                with self._lock:
                    c = self._clients.pop(server, None)
                if c:
                    c.close()
        return {"ok": False, "error": str(last)}

    def close(self):
        with self._lock:
            clients, self._clients = list(self._clients.values()), {}
        for c in clients:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def test_server(cfg: dict, url_check=None, timeout: float = 30.0) -> dict:
    """「測試連線」：初始化並列出工具（這裡設 30 秒探測逾時，避免面板卡住）。"""
    cfg = validate_config({**cfg, "enabled": True})
    if url_check:
        url_check(cfg["url"])
    c = MCPClient(cfg, timeout=timeout)
    try:
        info = c.connect()
        tools = c.list_tools()
        return {"ok": True, "transport": c.transport,
                "server": (info or {}).get("serverInfo") or {},
                "protocol": (info or {}).get("protocolVersion", ""),
                "tools": [{"name": t.get("name"), "fn_name": tool_fn_name(cfg["name"], t.get("name", "")),
                           "description": (t.get("description") or "")[:200],
                           "annotations": t.get("annotations") if isinstance(t.get("annotations"), dict) else {}}
                          for t in tools]}
    finally:
        c.close()

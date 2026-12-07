"""遠端 MCP 用戶端（純 Python，自行實作 JSON-RPC over HTTP）。

支援傳輸：
  - streamable_http：MCP 2025-03-26 Streamable HTTP（POST，回應可為 JSON 或 SSE）
  - sse：舊版 HTTP+SSE（GET 串流取得 endpoint，再 POST 訊息，回應走 SSE）
  - auto（預設）：先試 streamable_http，初始化失敗（404/405/400）再改用 sse
刻意不支援 stdio（不在伺服器上啟動任意本機程式）。
"""
from __future__ import annotations

import html as _html
import itertools
import json
import re
import threading
from urllib.parse import urljoin

import httpx

from runctl import Cancelled, CancelToken, run_cancellable

PROTOCOL_VERSION = "2025-03-26"
CLIENT_VERSION = "2.4.2"          # web.py 啟動時會以 VERSION 覆寫，保持一致
CLIENT_INFO = {"name": "kite-agent", "version": CLIENT_VERSION}
MAX_REDIRECTS = 5
# auto 模式：Streamable HTTP 初始化回這些狀態碼時，才改試舊版 SSE
AUTO_FALLBACK_STATUS = (400, 404, 405, 406)


def set_client_version(version: str):
    global CLIENT_VERSION
    CLIENT_VERSION = version
    CLIENT_INFO["version"] = version


def user_agent() -> str:
    """預設 User-Agent。httpx 預設的 python-httpx/x 常被主機的 WAF 擋下，所以改送一般用戶端字樣；
    可在自訂標頭用 User-Agent 覆寫。"""
    return f"Kite-Agent/{CLIENT_VERSION} (MCP client)"


class MCPError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- 標頭 / 網址清理

_INVISIBLE = re.compile("[\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "`": "`"}


def _clean_text(v) -> str:
    """去掉 BOM、零寬字元、換行，全形空白轉半形，再修剪。"""
    v = _INVISIBLE.sub("", str(v if v is not None else ""))
    v = v.replace("\r", "").replace("\n", "").replace("\u3000", " ").replace("\u00a0", " ")
    return v.strip()


def _unquote(v: str) -> str:
    while len(v) >= 2 and v[0] in _QUOTES and v[-1] == _QUOTES[v[0]]:
        v = v[1:-1].strip()
    return v


def bearer_value(token) -> str:
    """把使用者輸入的 token（含或不含「Bearer 」）轉成單一 Authorization 值。"""
    t = _unquote(_clean_text(token))
    # 使用者把整行「Authorization: Bearer xxx」貼進 token 欄
    m = re.match(r"^authorization\s*[:：]\s*(.*)$", t, re.I)
    if m:
        t = _unquote(m.group(1).strip())
    while True:
        m = re.match(r"^bearer\s+(.*)$", t, re.I)
        if not m:
            break
        t = _unquote(m.group(1).strip())
    if not t:
        return ""
    return "Bearer " + t


def _auth_value(v: str) -> str:
    """Authorization 標頭值：保留 Basic 等其他 scheme；只有一段 token 時補上 Bearer；不重複 Bearer。"""
    if re.match(r"^bearer(\s|$)", v, re.I) or " " not in v:
        return bearer_value(v)
    scheme, _, rest = v.partition(" ")
    return scheme + " " + rest.strip()


def clean_headers(headers) -> dict:
    """正規化標頭：名稱不分大小寫去重（後者為準）、去引號 / BOM / 零寬字元 / 換行、不送空值。"""
    if headers is None:
        return {}
    if isinstance(headers, str):
        headers = parse_headers_text(headers)
    if not isinstance(headers, dict):
        raise MCPError("headers 必須是物件")
    out: dict[str, str] = {}
    lower: dict[str, str] = {}
    for k, v in headers.items():
        name = _unquote(_clean_text(k)).rstrip(":：").strip()
        if not name:
            continue
        if not _HEADER_NAME.match(name):
            raise MCPError(f"標頭名稱不合法：{name!r}")
        val = _unquote(_clean_text(v))
        if name.lower() == "authorization":
            name = "Authorization"
            if val:
                val = _auth_value(val)
        if not val:
            continue
        try:
            val.encode("ascii")
        except UnicodeEncodeError:
            raise MCPError(f"標頭「{name}」的值含有非 ASCII 字元（可能是全形符號或中文），請確認是否貼錯") from None
        old = lower.pop(name.lower(), None)
        if old is not None:
            out.pop(old, None)
        out[name] = val
        lower[name.lower()] = name
    return out


def _hget(headers: dict, name: str):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def _hdel(headers: dict, name: str) -> dict:
    return {k: v for k, v in (headers or {}).items() if k.lower() != name.lower()}


def merge_headers(stored: dict | None, headers=None, auth: bool | None = None,
                  auth_token: str | None = None, clear_headers: bool = False) -> dict:
    """合併表單送來的設定與已存標頭（伺服器模式 / 瀏覽器模式邏輯相同）。

    - headers：自訂標頭；空白 = 保留原本的自訂標頭（clear_headers=True 則清空）
    - auth_token：有值 = 設定 Authorization: Bearer <token>（已含 Bearer 不會重複）
    - auth=False：移除 Authorization；auth=True 且 token 留空 = 保留原本的 token
    """
    stored = clean_headers(stored or {})
    new = clean_headers(headers) if headers not in (None, "", {}) else None
    stored_auth = _hget(stored, "authorization")
    if new is not None:
        custom = new
    elif clear_headers:
        custom = {}
    else:
        custom = _hdel(stored, "authorization")
    typed_auth = _hget(custom, "authorization")
    custom = _hdel(custom, "authorization")
    tok = bearer_value(auth_token) if auth_token else ""
    if tok:
        auth_val = tok
    elif auth is False:
        auth_val = None
    else:
        auth_val = typed_auth or stored_auth
    out = dict(custom)
    if auth_val:
        out["Authorization"] = auth_val
    return out


def clean_url(url) -> str:
    """修剪空白 / 零寬字元 / 引號；保留使用者輸入的結尾斜線。"""
    return _unquote(_clean_text(url))


def _safe_url(url: str) -> str:
    """錯誤訊息用：隱藏 query（可能含金鑰）。"""
    base, sep, _q = (url or "").partition("?")
    return base + ("?…" if sep else "")


def html_to_text(body: str, limit: int = 300) -> str:
    t = body or ""
    if re.search(r"<(html|body|head|title|h1|div|p|!doctype)\b", t, re.I):
        t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", t)
        t = re.sub(r"(?s)<[^>]+>", " ", t)
        t = _html.unescape(t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit] + ("…" if len(t) > limit else "")


def http_error(method: str, url: str, status: int, body: str = "", kind: str = "MCP") -> MCPError:
    text = html_to_text(body)
    msg = f"{kind} HTTP {status}（{method} {_safe_url(url)}）"
    if text:
        msg += f"：{text}"
    if status in (401, 403):
        msg += "（請確認是否需要認證、Token 是否正確）"
    return MCPError(msg, status=status)


def validate_config(cfg: dict) -> dict:
    """正規化並驗證伺服器設定；stdio 一律拒絕。"""
    transport = (cfg.get("transport") or "auto").strip().lower().replace("-", "_")
    if transport in ("streamable", "http", "streamablehttp"):
        transport = "streamable_http"
    if transport == "stdio" or cfg.get("command") or cfg.get("args"):
        raise MCPError("不支援 stdio MCP 伺服器：只接受遠端 Streamable HTTP 或 SSE 網址")
    if transport not in ("auto", "streamable_http", "sse"):
        raise MCPError(f"未知的傳輸方式：{transport}（可用 auto / streamable_http / sse）")
    url = clean_url(cfg.get("url"))
    if not re.match(r"^https?://", url, re.I):
        raise MCPError("MCP 伺服器網址必須是 http:// 或 https://")
    name = (cfg.get("name") or "").strip()
    if not name:
        raise MCPError("MCP 伺服器需要名稱")
    headers = clean_headers(cfg.get("headers") or {})
    if cfg.get("auth_token") or cfg.get("auth") is False:
        headers = merge_headers(headers, None, auth=cfg.get("auth"),
                                auth_token=cfg.get("auth_token"))
    out = {k: v for k, v in cfg.items() if k not in ("auth", "auth_token", "clear_headers")}
    return {**out, "name": name, "url": url, "transport": transport,
            "headers": headers, "enabled": bool(cfg.get("enabled", True))}


def parse_headers_text(text: str) -> dict:
    """支援 JSON 物件，或每行一個「Key: Value」（也接受全形冒號）；單獨一行「Bearer xxx」視為 Authorization。"""
    text = _INVISIBLE.sub("", text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MCPError(f"標頭 JSON 格式錯誤：{exc}") from None
        if not isinstance(obj, dict):
            raise MCPError("headers 必須是物件")
        return obj
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([^:：]+)[:：](.*)$", line)
        if m and m.group(1).strip():
            out[m.group(1).strip()] = m.group(2).strip()
        elif re.match(r"^bearer\s+\S", line, re.I):
            out["Authorization"] = line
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
                 timeout: float | None = None, url_check=None):
        self.cfg = validate_config(cfg)
        self.cancel = cancel or CancelToken()
        self.timeout = timeout          # None = 不設逾時（可用停止按鈕中斷）
        self.url_check = url_check      # 轉址目標也要過 SSRF 檢查
        self.transport = self.cfg["transport"]
        self.url = self.cfg["url"]      # 遇到轉址後改用最終網址
        self.session_id: str | None = None
        self.server_info: dict = {}
        self._ids = itertools.count(1)
        # 自己處理轉址：POST 不可被 httpx 改成 GET
        self._client = httpx.Client(timeout=timeout, follow_redirects=False,
                                    headers={"User-Agent": user_agent()})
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
            self.transport = "streamable_http"
            try:
                return self._initialize()
            except MCPError as exc:
                if exc.status not in AUTO_FALLBACK_STATUS:
                    raise
                first = exc
            # Streamable HTTP 不支援 → 改試舊版 SSE；兩者都失敗時兩個錯誤都回報
            self.transport = "sse"
            self.session_id = None
            self.url = self.cfg["url"]
            try:
                return self._initialize()
            except MCPError as exc:
                raise MCPError(f"Streamable HTTP 失敗：{first}；改試 SSE 也失敗：{exc}",
                               status=exc.status) from exc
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
                    self._client.delete(self.url, headers=self._headers(), timeout=5)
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
    def _headers(self, extra: dict | None = None) -> httpx.Headers:
        h = httpx.Headers({"User-Agent": user_agent(),
                           "Accept": "application/json, text/event-stream",
                           "Content-Type": "application/json"})
        for k, v in (self.cfg.get("headers") or {}).items():
            h[k] = v                      # 不分大小寫覆寫（含 User-Agent）
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.server_info:
            h["MCP-Protocol-Version"] = self.server_info.get(
                "protocolVersion", PROTOCOL_VERSION)
        for k, v in (extra or {}).items():
            h[k] = v
        return h

    def _send(self, method: str, url: str, *, json_body=None, headers=None,
              stream: bool = False) -> tuple[httpx.Response, str]:
        """送出請求並自行處理轉址，回傳 (回應, 最終網址)。

        307/308 照原方法重送；POST 遇到 301/302/303 也重新 POST 到新位置（MCP 請求不能變成 GET）；
        跨網域轉址時不帶 Authorization；每個轉址目標都要過 url_check。"""
        headers = httpx.Headers(headers or {})
        for _ in range(MAX_REDIRECTS + 1):
            req = self._client.build_request(method, url, json=json_body, headers=headers)
            r = self._client.send(req, stream=stream)
            loc = r.headers.get("location")
            if r.status_code not in (301, 302, 303, 307, 308) or not loc:
                return r, url
            r.close()
            new = urljoin(url, loc.strip())
            if not re.match(r"^https?://", new, re.I):
                raise MCPError(f"MCP 轉址目標不合法：{_safe_url(new)}")
            if self.url_check:
                self.url_check(new)
            a, b = httpx.URL(url), httpx.URL(new)
            same = a.host == b.host and (
                (a.scheme == b.scheme and a.port == b.port) or
                (a.scheme == "http" and b.scheme == "https"
                 and a.port in (None, 80) and b.port in (None, 443)))
            if not same and "authorization" in headers:
                del headers["authorization"]
            if r.status_code == 303 and method != "POST":
                method, json_body = "GET", None   # 非 POST（例如 DELETE）照 HTTP 規則改 GET
            url = new
        raise MCPError(f"MCP 轉址次數過多（{method} {_safe_url(url)}）")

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
        target = self._endpoint if self.transport == "sse" else self.url
        try:
            r, _ = self._send("POST", target, json_body=msg, headers=self._headers())
            r.close()
        except (httpx.HTTPError, MCPError):
            pass
        except Exception:  # noqa: BLE001  （url_check 擋下等）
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
            target = self._endpoint if self.transport == "sse" else self.url
            raise MCPError(f"MCP 連線失敗（POST {_safe_url(target or '')}）：{exc}") from exc
        if "error" in resp and resp["error"]:
            err = resp["error"]
            raise MCPError(f"MCP 錯誤 {err.get('code')}：{err.get('message')}")
        return resp.get("result") or {}

    # ---- Streamable HTTP ----
    def _request_http(self, rid: int, msg: dict) -> dict:
        r, final = self._send("POST", self.url, json_body=msg, headers=self._headers(),
                              stream=True)
        try:
            if r.status_code >= 400:
                body = r.read().decode("utf-8", "replace")
                raise http_error("POST", final, r.status_code, body)
            self.url = final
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
                raise MCPError(f"MCP 回應格式不正確（POST {_safe_url(final)}，"
                               f"HTTP {r.status_code}）：{html_to_text(raw, 200)}")
            return found
        finally:
            r.close()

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
        h = self._headers({"Accept": "text/event-stream"})
        del h["content-type"]
        try:
            self._sse_resp, final = self._send("GET", self.url, headers=h, stream=True)
        except httpx.HTTPError as exc:
            raise MCPError(f"SSE 連線失敗（GET {_safe_url(self.url)}）：{exc}") from exc
        if self._sse_resp.status_code >= 400:
            code = self._sse_resp.status_code
            try:
                body = self._sse_resp.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            self._sse_resp.close()
            raise http_error("GET", final, code, body, kind="SSE")
        self.url = final
        self._sse_thread = threading.Thread(target=self._sse_reader, daemon=True)
        self._sse_thread.start()
        with self._cond:
            while self._endpoint is None and self._sse_error is None:
                self._cond.wait(0.5)
                if self.cancel.is_set():
                    raise Cancelled()
        if self._endpoint is None and self._sse_error:
            raise MCPError(f"{self._sse_error}（GET {_safe_url(self.url)}）")
        if self.url_check:
            self.url_check(self._endpoint)

    def _sse_reader(self):
        try:
            for event, data in _iter_sse(self._sse_resp.iter_lines()):
                if event == "endpoint":
                    with self._cond:
                        self._endpoint = urljoin(self.url, data.strip())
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
        r, final = self._send("POST", self._endpoint, json_body=msg, headers=self._headers())
        if r.status_code >= 400:
            raise http_error("POST", final, r.status_code, r.text)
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
                c = MCPClient(cfg, cancel=self.cancel, url_check=self.url_check)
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
    c = MCPClient(cfg, timeout=timeout, url_check=url_check)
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

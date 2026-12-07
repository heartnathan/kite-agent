"""遠端 MCP 用戶端（純 Python，自行實作 JSON-RPC over HTTP）。

支援傳輸：
  - streamable_http：MCP Streamable HTTP（POST，回應可為 JSON 或 SSE；SSE 斷線可用 Last-Event-ID 續傳）
  - sse：舊版 HTTP+SSE（GET 串流取得 endpoint，再 POST 訊息，回應走 SSE）
  - auto（預設）：先試 streamable_http，初始化失敗（400/404/405/406）再改用 sse
刻意不支援 stdio（不在伺服器上啟動任意本機程式）。

連線安全（v2.4.4）：
  - 預設不使用 HTTP(S)_PROXY / ALL_PROXY 等環境變數（KITE_MCP_USE_ENV_PROXY=1 才使用）
  - 每個連線只解析一次 DNS、檢查後直接連那個 IP（防 DNS rebinding；SNI / Host 仍是主機名稱）
  - 跨來源轉址預設拒絕；Token 與自訂標頭只送給原本的來源
  - 每個請求有總時間上限（KITE_MCP_REQUEST_TIMEOUT_SEC，預設 60 秒）
"""
from __future__ import annotations

import html as _html
import itertools
import json
import os
import re
import socket
import threading
import time
from collections import OrderedDict
from urllib.parse import urljoin

import httpx

import netguard
from runctl import Cancelled, CancelToken, run_cancellable

# 初始化時提出的版本（與官方 TypeScript SDK 相同，送最新版）；伺服器可回覆任何一個支援的版本
PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
CLIENT_VERSION = "2.4.4"          # web.py 啟動時會以 VERSION 覆寫，保持一致
CLIENT_INFO = {"name": "kite-agent", "version": CLIENT_VERSION}
MAX_REDIRECTS = 5
MAX_TOOL_PAGES = 50               # tools/list 分頁上限；超過就回報「已截斷」
MAX_SSE_RESUME = 5                # SSE 斷線後用 Last-Event-ID 續傳的次數上限
# auto 模式：Streamable HTTP 初始化回這些狀態碼時，才改試舊版 SSE
AUTO_FALLBACK_STATUS = (400, 404, 405, 406)
PROXY_ENV_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                  "https_proxy", "http_proxy", "all_proxy", "no_proxy")
_DEFAULT = object()


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def env_use_proxy() -> bool:
    """KITE_MCP_USE_ENV_PROXY=1 才讓 MCP 連線走環境變數設定的 proxy（預設直連）。"""
    return _env_flag("KITE_MCP_USE_ENV_PROXY")


def env_allow_cross_origin() -> bool:
    """KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1：允許跨來源轉址，但對新來源一律不送 Token / 自訂標頭。"""
    return _env_flag("KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT")


def env_proxy_vars() -> list[str]:
    """目前環境中有設定的 proxy 變數名稱（只回名稱，不回值：值可能含帳號密碼）。"""
    return [k for k in PROXY_ENV_VARS if os.environ.get(k, "").strip()]


def request_timeout_default() -> float | None:
    """每個 MCP 請求的總時間上限（秒）；0 或負數 = 不限（只能用停止按鈕中斷）。"""
    raw = os.environ.get("KITE_MCP_REQUEST_TIMEOUT_SEC", "").strip()
    try:
        v = float(raw) if raw else 60.0
    except ValueError:
        v = 60.0
    return v if v > 0 else None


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
        self.diagnostics: dict | None = None


class MCPHTTPError(MCPError):
    """伺服器回 HTTP 4xx / 5xx。"""


class MCPRemoteError(MCPError):
    """伺服器回 JSON-RPC error（伺服器明確拒絕，不重試）。"""


class MCPConnectionError(MCPError):
    """網路層失敗。retryable=True 表示請求應該還沒被伺服器處理（例如連不上），可以重連再試一次。"""

    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


class MCPTimeout(MCPError):
    """超過請求總時間上限。"""


class MCPProtocolError(MCPError):
    """回應不是合法的 MCP（格式錯誤、協定版本不支援、串流沒有回應…）。"""


class MCPRedirectError(MCPError):
    """轉址到不允許的位置（跨來源、非 http/https）。"""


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
    if status == 403 and "does not have permission to get URL" in text:
        msg += ("（這是 Google 前端（GFE / Google 負載平衡器）回的拒絕頁：請求在前端就被擋下，"
                "沒有到達 MCP 伺服器程式本身。請展開「診斷」查看這次是否經過環境 proxy、實際連線的位址與回應標頭；"
                "也請確認是否需要認證、Token 是否正確）")
    elif status in (401, 403):
        msg += "（請確認是否需要認證、Token 是否正確）"
    return MCPHTTPError(msg, status=status)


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
            "headers": headers, "enabled": bool(cfg.get("enabled", True)),
            "trust_readonly_hints": bool(cfg.get("trust_readonly_hints", False))}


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


def _iter_sse(lines, state: dict | None = None, tick=None):
    """把 iter_lines 轉為 (event, data) 序列。

    state：記錄最後的事件 id（state["last_id"]，續傳用）與 retry 毫秒數（state["retry"]）。
    tick：每讀到一行（包含 keep-alive 註解）就呼叫一次，用來檢查總時間上限。"""
    st = state if state is not None else {}
    event, data = "message", []
    for raw in lines:
        if tick:
            tick()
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
        elif field == "id":
            if "\0" not in val:
                st["last_id"] = val
        elif field == "retry":
            if val.isdigit():
                st["retry"] = int(val)
    if data:
        yield event, "\n".join(data)


def _id_eq(a, b) -> bool:
    """JSON-RPC id 比對：容忍伺服器把數字 id 回成字串（"1" == 1）。"""
    if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
        return False
    return a == b or str(a) == str(b)


def _origin(url: str) -> tuple:
    u = httpx.URL(url)
    port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    return (u.scheme, (u.host or "").lower(), port)


def same_origin(a: str, b: str) -> bool:
    """同來源 = scheme + host + port 相同。唯一例外：同一主機從 http:80 升級到 https:443（憑證只會更安全地送到同一台主機）。"""
    oa, ob = _origin(a), _origin(b)
    if oa == ob:
        return True
    return (oa[1] == ob[1] and oa[0] == "http" and ob[0] == "https"
            and oa[2] == 80 and ob[2] == 443)


def _mask(v: str) -> str:
    v = str(v or "")
    if len(v) <= 12:
        return "…" if v else ""
    return v[:9] + "…" + v[-4:]


_SHOW_HEADERS = {"accept", "content-type", "user-agent", "mcp-protocol-version", "last-event-id",
                 "accept-encoding", "content-length", "host", "connection"}
_DIAG_RESP_HEADERS = ("via", "server", "content-type", "www-authenticate", "location", "alt-svc",
                      "x-cloud-trace-context")


def _shutdown(resp):
    """立刻中斷一個串流回應：shutdown socket 會喚醒卡在 recv 的執行緒（只 close 不一定會）。"""
    if resp is None:
        return
    try:
        ns = resp.extensions.get("network_stream")
        sock = ns.get_extra_info("socket") if ns is not None else None
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001
        pass
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


class MCPClient:
    def __init__(self, cfg: dict, cancel: CancelToken | None = None,
                 timeout: float | None = None, url_check=None, ip_check=None,
                 request_timeout=_DEFAULT, overall_timeout: float | None = None):
        self.cfg = validate_config(cfg)
        self.cancel = cancel or CancelToken()
        self.timeout = timeout          # 單次 I/O（連線 / 讀取）上限；None = 只受請求總時間上限限制
        # 每個 JSON-RPC 請求的總時間上限（含 SSE keep-alive、對不上的 id 等情況）
        self.request_timeout = request_timeout_default() if request_timeout is _DEFAULT else request_timeout
        self._overall_timeout = overall_timeout
        self._overall_deadline = (time.monotonic() + overall_timeout) if overall_timeout else None
        self.url_check = url_check      # 轉址目標也要過 SSRF 檢查
        # 連線層 IP 檢查（防 DNS rebinding）；web.py 的 outbound_check 會附上 .ip_check
        self.ip_check = ip_check or getattr(url_check, "ip_check", None)
        self.transport = self.cfg["transport"]
        self.url = self.cfg["url"]      # 收到合法 MCP 回應後，才改用轉址後的最終網址
        self._origin_url = self.cfg["url"]   # Token / 自訂標頭只送給這個來源
        self.session_id: str | None = None
        self.protocol_version: str | None = None   # 初始化後協商出的版本
        self.server_info: dict = {}
        self.tools_truncated = False
        self.truncation_reason = ""
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._live: list = []           # 進行中的串流回應（停止時要中斷）
        self._inflight: dict[int, str] = {}   # rid -> method（停止時送 notifications/cancelled）
        self._diag: dict = {"env_proxy_vars": env_proxy_vars(), "env_proxy_enabled": env_use_proxy(),
                            "attempts": []}
        self._connected_ips: dict[str, str] = {}
        self._client = self._make_http()
        self._hid = self.cancel.register(self._on_cancel)
        # SSE 傳輸用
        self._sse_resp = None
        self._sse_thread = None
        self._endpoint: str | None = None
        self._pending: dict[str, dict] = {}
        self._cond = threading.Condition()
        self._sse_error: str | None = None
        self._sse_base: str | None = None
        self._closed = False

    # ---------------- HTTP 用戶端 ----------------
    def _make_http(self) -> httpx.Client:
        """預設：不讀 proxy 環境變數、用固定 IP 的連線層。KITE_MCP_USE_ENV_PROXY=1 時改走環境 proxy
        （此時由 proxy 解析主機名稱，固定 IP 無法套用；轉址目標仍過 url_check）。"""
        if env_use_proxy():
            return httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=True)
        transport = netguard.pinned_transport(ip_check=self.ip_check, on_connect=self._on_connect,
                                              trust_env=True)   # trust_env 這裡只影響 SSL_CERT_FILE 等憑證設定
        return httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=False,
                            transport=transport)

    def _on_connect(self, host: str, ip: str):
        self._connected_ips[host] = ip

    def _uses_proxy(self, url: str) -> bool:
        try:
            return self._client._transport_for_url(httpx.URL(url)) is not self._client._transport
        except Exception:  # noqa: BLE001
            return False

    # ---------------- 公開 API ----------------
    def connect(self) -> dict:
        if self.transport == "auto":
            self.transport = "streamable_http"
            try:
                return self._initialize()
            except MCPError as exc:
                if not isinstance(exc, MCPHTTPError) or exc.status not in AUTO_FALLBACK_STATUS:
                    raise
                first = exc
            # Streamable HTTP 不支援 → 改試舊版 SSE；兩者都失敗時兩個錯誤都回報
            self.transport = "sse"
            self.session_id = None
            self.protocol_version = None
            self.url = self.cfg["url"]
            try:
                return self._initialize()
            except MCPError as exc:
                err = type(exc)(f"Streamable HTTP 失敗：{first}；改試 SSE 也失敗：{exc}")
                err.status = exc.status
                raise err from exc
        return self._initialize()

    def list_tools(self) -> list[dict]:
        tools, cursor, seen = [], None, set()
        self.tools_truncated, self.truncation_reason = False, ""
        for _ in range(MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            res = self.request("tools/list", params)
            tools.extend(res.get("tools") or [])
            cursor = res.get("nextCursor")
            if not cursor:
                return tools
            if cursor in seen:
                self.tools_truncated = True
                self.truncation_reason = f"伺服器重複回傳相同的 nextCursor，只取前 {len(tools)} 個工具"
                return tools
            seen.add(cursor)
        self.tools_truncated = True
        self.truncation_reason = f"工具清單超過 {MAX_TOOL_PAGES} 頁，只取前 {len(tools)} 個工具"
        return tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def diagnostics(self) -> dict:
        """「測試連線」的診斷資料：每一次 HTTP 往返的方法、網址、HTTP 版本、狀態、連線位址、重點回應標頭。"""
        attempts = list(self._diag["attempts"])
        return {"kite_version": CLIENT_VERSION, "transport": self.transport,
                "final_url": _safe_url(self.url),
                "protocol_offered": PROTOCOL_VERSION,
                "protocol_negotiated": self.protocol_version or "",
                "env_proxy_vars": list(self._diag["env_proxy_vars"]),
                "env_proxy_enabled": self._diag["env_proxy_enabled"],
                "proxy_used": any(a.get("via_proxy") for a in attempts) or (
                    not attempts and self._uses_proxy(self.url)),
                "ip_pinned": not self._diag["env_proxy_enabled"],
                "attempts": attempts}

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.transport == "streamable_http" and self.session_id:
                try:   # 走 _send：轉址處理、url_check、只送給同來源，且有逾時
                    r, _ = self._send("DELETE", self.url, timeout=httpx.Timeout(5.0))
                    r.close()
                except Exception:  # noqa: BLE001
                    pass
            _shutdown(self._sse_resp)
            with self._lock:
                live, self._live = list(self._live), []
            for r in live:
                _shutdown(r)
        finally:
            self.cancel.unregister(self._hid)
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            with self._cond:
                self._cond.notify_all()
            t = self._sse_thread
            if t is not None and t is not threading.current_thread():
                t.join(2.0)

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *a):
        self.close()

    # ---------------- 停止 / 逾時 ----------------
    def _on_cancel(self):
        """停止按鈕：通知伺服器取消進行中的請求，並立刻中斷所有連線。"""
        with self._lock:
            inflight = list(self._inflight.items())
            live = list(self._live)
        self._send_cancelled(inflight, "使用者按下停止")
        for r in live:
            _shutdown(r)
        _shutdown(self._sse_resp)
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass
        with self._cond:
            self._cond.notify_all()

    def _send_cancelled(self, items, reason: str):
        """送 notifications/cancelled（背景執行，不阻塞停止流程）。initialize 依規格不可取消。"""
        items = [(rid, m) for rid, m in items if m != "initialize"]
        target = self._endpoint if self.transport == "sse" else self.url
        if not items or not target or (self.transport != "sse" and not self.protocol_version):
            return

        def work():
            try:
                tmp = self._make_http()
            except Exception:  # noqa: BLE001
                return
            try:
                for rid, _m in items:
                    msg = {"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": rid, "reason": reason}}
                    try:
                        r, _ = self._send("POST", target, json_body=msg, timeout=httpx.Timeout(3.0),
                                          client=tmp)
                        r.close()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                tmp.close()

        threading.Thread(target=work, daemon=True).start()

    def _left(self, deadline):
        if self.cancel.is_set():
            raise Cancelled()
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise MCPTimeout("MCP 請求超過時間上限")
        return left

    def _tmo(self, deadline) -> httpx.Timeout:
        left = self._left(deadline)
        vals = [v for v in (self.timeout, left) if v is not None]
        return httpx.Timeout(min(vals) if vals else None)

    def _deadline(self, seconds) -> float | None:
        d = (time.monotonic() + seconds) if seconds else None
        if self._overall_deadline is not None:
            d = self._overall_deadline if d is None else min(d, self._overall_deadline)
        return d

    # ---------------- 內部 ----------------
    def _headers(self, target: str, extra: dict | None = None, body: bool = True) -> httpx.Headers:
        """與官方 TypeScript SDK 相同的標頭：session / 協定版本（初始化後才送）、使用者標頭、
        最後強制 content-type 與 accept。Token / 自訂標頭只送給原本的來源。"""
        h = httpx.Headers({"User-Agent": user_agent()})
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            h["MCP-Protocol-Version"] = self.protocol_version
        if same_origin(self._origin_url, target):
            for k, v in (self.cfg.get("headers") or {}).items():
                h[k] = v                      # 不分大小寫覆寫（含 User-Agent）
        if body:
            h["Content-Type"] = "application/json"
        h["Accept"] = "application/json, text/event-stream"
        for k, v in (extra or {}).items():
            h[k] = v
        return h

    def _record(self, method: str, url: str, req: httpx.Request, r: httpx.Response):
        try:
            addr = None
            ns = r.extensions.get("network_stream")
            if ns is not None:
                sa = ns.get_extra_info("server_addr")
                addr = f"{sa[0]}:{sa[1]}" if sa else None
            entry = {"method": method, "url": _safe_url(url), "status": r.status_code,
                     "http_version": r.http_version, "server_addr": addr,
                     "via_proxy": self._uses_proxy(url),
                     "request_headers": {k: (v if k.lower() in _SHOW_HEADERS else _mask(v))
                                         for k, v in req.headers.items()},
                     "response_headers": {k: r.headers[k][:300] for k in _DIAG_RESP_HEADERS
                                          if k in r.headers}}
            if "mcp-session-id" in r.headers:
                entry["response_headers"]["mcp-session-id"] = "（有）"
            att = self._diag["attempts"]
            att.append(entry)
            del att[:-20]
        except Exception:  # noqa: BLE001
            pass

    def _send(self, method: str, url: str, *, json_body=None, extra: dict | None = None,
              stream: bool = False, deadline=None, timeout: httpx.Timeout | None = None,
              client: httpx.Client | None = None) -> tuple[httpx.Response, str]:
        """送出請求並自行處理轉址，回傳 (回應, 最終網址)。

        307/308 照原方法重送；POST 遇到 301/302/303 也重新 POST 到新位置（MCP 請求不能變成 GET）；
        每個轉址目標都要過 url_check；跨來源轉址預設拒絕（KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1
        才跟隨，且對新來源不送 Token / 自訂標頭）。"""
        client = client or self._client
        for _ in range(MAX_REDIRECTS + 1):
            headers = self._headers(url, extra, body=json_body is not None)
            req = client.build_request(method, url, json=json_body, headers=headers,
                                       timeout=timeout or self._tmo(deadline))
            r = client.send(req, stream=stream)
            self._record(method, url, req, r)
            loc = r.headers.get("location")
            if r.status_code not in (301, 302, 303, 307, 308) or not loc:
                if stream:
                    with self._lock:
                        self._live = [x for x in self._live if not x.is_closed] + [r]
                return r, url
            r.close()
            new = urljoin(url, loc.strip())
            if not re.match(r"^https?://", new, re.I):
                raise MCPRedirectError(f"MCP 轉址目標不合法：{_safe_url(new)}")
            if self.url_check:
                self.url_check(new)
            if not same_origin(self._origin_url, new) and not env_allow_cross_origin():
                raise MCPRedirectError(
                    f"MCP 伺服器把請求轉址到不同來源（{_safe_url(url)} → {_safe_url(new)}）。"
                    "為避免把 Token / 自訂標頭送到其他網域，Kite 預設拒絕跨來源轉址；"
                    "請直接把 URL 改成轉址後的網址，或設定 KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1"
                    "（跟隨轉址，但不對新來源送任何 Token / 自訂標頭）")
            if r.status_code == 303 and method != "POST":
                method, json_body = "GET", None   # 非 POST（例如 DELETE）照 HTTP 規則改 GET
            url = new
        raise MCPRedirectError(f"MCP 轉址次數過多（{method} {_safe_url(url)}）")

    def _initialize(self) -> dict:
        self.session_id, self.protocol_version = None, None
        if self.transport == "sse":
            self._open_sse(self._deadline(self.request_timeout))
        res = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        res = res if isinstance(res, dict) else {}
        pv = res.get("protocolVersion")
        if pv not in SUPPORTED_PROTOCOL_VERSIONS:
            raise MCPProtocolError(
                f"MCP 伺服器回應的協定版本「{str(pv)[:40]}」不受支援"
                f"（Kite 支援 {'、'.join(SUPPORTED_PROTOCOL_VERSIONS)}），已中斷連線")
        self.server_info = res
        self.protocol_version = pv
        self.notify("notifications/initialized")
        return self.server_info

    def notify(self, method: str, params: dict | None = None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        target = self._endpoint if self.transport == "sse" else self.url
        try:
            r, _ = self._send("POST", target, json_body=msg, deadline=self._deadline(10))
            r.close()
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001  （網路錯誤、url_check 擋下等：通知失敗不中斷流程）
            pass

    def request(self, method: str, params: dict | None = None, *, timeout=_DEFAULT):
        self.cancel.raise_if()
        if self._closed:
            raise MCPConnectionError("MCP 連線已關閉", retryable=True)
        rid = next(self._ids)
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        secs = self.request_timeout if timeout is _DEFAULT else timeout
        deadline = self._deadline(secs)
        target = self._endpoint if self.transport == "sse" else self.url
        with self._lock:
            self._inflight[rid] = method

        def timed_out():
            self._send_cancelled([(rid, method)], "逾時")
            if self._overall_deadline is not None and deadline == self._overall_deadline:
                lim = f"總時間上限 {self._overall_timeout:g} 秒"
            else:
                lim = f"{secs:g} 秒（KITE_MCP_REQUEST_TIMEOUT_SEC）" if secs else "時間上限"
            return MCPTimeout(f"MCP 請求逾時：{method} 超過 {lim} 仍沒有完成（{_safe_url(target or '')}）")
        try:
            if self.transport == "sse":
                resp = self._request_sse(rid, msg, deadline)
            else:
                resp = self._request_http(rid, msg, deadline)
        except Cancelled:
            raise
        except MCPTimeout as exc:
            if self.cancel.is_set():
                raise Cancelled() from exc
            raise timed_out() from exc
        except httpx.TimeoutException as exc:
            if self.cancel.is_set():
                raise Cancelled() from exc
            raise timed_out() from exc
        except httpx.HTTPError as exc:
            if self.cancel.is_set():
                raise Cancelled() from exc
            retry = isinstance(exc, (httpx.ConnectError, httpx.RemoteProtocolError))
            raise MCPConnectionError(f"MCP 連線失敗（POST {_safe_url(target or '')}）：{exc}",
                                     retryable=retry) from exc
        except netguard.BlockedURL as exc:
            raise MCPError(f"網址被封鎖：{exc}") from exc
        except MCPError:
            if self.cancel.is_set():
                raise Cancelled() from None
            raise
        except Exception as exc:  # noqa: BLE001  （停止時連線被關閉等）
            if self.cancel.is_set():
                raise Cancelled() from exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(rid, None)
        if "error" in resp and resp["error"]:
            err = resp["error"] if isinstance(resp["error"], dict) else {"message": str(resp["error"])}
            raise MCPRemoteError(f"MCP 錯誤 {err.get('code')}：{err.get('message')}")
        return resp.get("result") or {}

    # ---- 伺服器送來的訊息 ----
    def _scan(self, data: str, rid, reply_to: str | None, deadline=None):
        """解析一個 JSON-RPC 訊息（或陣列）：回傳 id 相符的回應；伺服器發來的請求（ping 等）就地回覆。"""
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return None
        found = None
        for it in obj if isinstance(obj, list) else [obj]:
            if not isinstance(it, dict):
                continue
            if "method" in it:
                if "id" in it and it["id"] is not None and reply_to:
                    self._reply_server_request(it, reply_to)
                continue
            if found is None and _id_eq(it.get("id"), rid) and ("result" in it or "error" in it):
                found = it
        return found

    def _reply_server_request(self, it: dict, target: str):
        """ping 回空結果；其他請求（我們沒有宣告 sampling 等能力）回 Method not found。"""
        if it.get("method") == "ping":
            resp = {"jsonrpc": "2.0", "id": it["id"], "result": {}}
        else:
            resp = {"jsonrpc": "2.0", "id": it["id"],
                    "error": {"code": -32601, "message": f"Method not found: {it.get('method')}"}}
        try:
            r, _ = self._send("POST", target, json_body=resp, deadline=self._deadline(10))
            r.close()
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _match(data: str, rid):
        """（相容舊程式）只找 id 相符的回應，不處理伺服器請求。"""
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return None
        for it in obj if isinstance(obj, list) else [obj]:
            if isinstance(it, dict) and "method" not in it and _id_eq(it.get("id"), rid) and (
                    "result" in it or "error" in it):
                return it
        return None

    # ---- Streamable HTTP ----
    def _adopt(self, final: str, r: httpx.Response):
        """收到合法 MCP 回應後才採用轉址後的網址與 session（HTML 200 之類的不採用）。"""
        if same_origin(self._origin_url, final):
            self.url = final
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid

    def _read_stream(self, r, rid, st: dict, deadline, reply_to: str):
        try:
            for _ev, data in _iter_sse(r.iter_lines(), st, tick=lambda: self._left(deadline)):
                found = self._scan(data, rid, reply_to, deadline)
                if found is not None:
                    return found
        except (httpx.ReadError, httpx.RemoteProtocolError):
            if not st.get("last_id") or self.cancel.is_set():
                raise
        return None

    def _request_http(self, rid, msg: dict, deadline) -> dict:
        r, final = self._send("POST", self.url, json_body=msg, stream=True, deadline=deadline)
        try:
            if r.status_code >= 400:
                body = r.read().decode("utf-8", "replace")
                raise http_error("POST", final, r.status_code, body)
            ctype = r.headers.get("content-type", "").lower()
            if "text/event-stream" in ctype:
                if r.headers.get("mcp-session-id"):
                    self.session_id = r.headers["mcp-session-id"]
                st: dict = {}
                found = self._read_stream(r, rid, st, deadline, final)
                if found is None:
                    found = self._resume(rid, st, deadline, final)
                self._adopt(final, r)
                return found
            raw = r.read().decode("utf-8", "replace")
            found = self._scan(raw, rid, final, deadline) if "json" in ctype or not ctype else None
            if found is None:
                raise MCPProtocolError(f"MCP 回應格式不正確（POST {_safe_url(final)}，"
                                       f"HTTP {r.status_code}，{ctype or '沒有 Content-Type'}）："
                                       f"{html_to_text(raw, 200)}")
            self._adopt(final, r)
            return found
        finally:
            r.close()

    def _resume(self, rid, st: dict, deadline, base: str) -> dict:
        """SSE 串流在收到回應前結束：有事件 id 時用 GET + Last-Event-ID 續傳（MCP 2025-06-18 起支援）。"""
        for _ in range(MAX_SSE_RESUME):
            if not st.get("last_id"):
                raise MCPProtocolError("MCP 串流結束但沒有收到回應")
            wait = min(st.get("retry", 0) / 1000.0, 5.0)
            if wait:
                left = self._left(deadline)
                if self.cancel.wait(min(wait, left) if left is not None else wait):
                    raise Cancelled()
            r, final = self._send("GET", base, extra={"Accept": "text/event-stream",
                                                      "Last-Event-ID": st["last_id"]},
                                  stream=True, deadline=deadline)
            try:
                if r.status_code >= 400:
                    body = r.read().decode("utf-8", "replace")
                    raise http_error("GET", final, r.status_code, body)
                if "text/event-stream" not in r.headers.get("content-type", "").lower():
                    raise MCPProtocolError(f"MCP 串流續傳失敗：GET {_safe_url(final)} 沒有回 text/event-stream")
                prev = st.get("last_id")
                found = self._read_stream(r, rid, st, deadline, base)
                if found is not None:
                    return found
                if st.get("last_id") == prev and not st.get("retry"):
                    raise MCPProtocolError("MCP 串流續傳後仍沒有收到回應")
            finally:
                r.close()
        raise MCPProtocolError(f"MCP 串流續傳 {MAX_SSE_RESUME} 次仍沒有收到回應")

    # ---- 舊版 SSE ----
    def _open_sse(self, deadline):
        try:
            r, final = self._send("GET", self.url, extra={"Accept": "text/event-stream"},
                                  stream=True, deadline=deadline)
        except httpx.TimeoutException as exc:
            raise MCPTimeout(f"SSE 連線逾時（GET {_safe_url(self.url)}）") from exc
        except httpx.HTTPError as exc:
            if self.cancel.is_set():
                raise Cancelled() from exc
            raise MCPConnectionError(f"SSE 連線失敗（GET {_safe_url(self.url)}）：{exc}",
                                     retryable=isinstance(exc, httpx.ConnectError)) from exc
        self._sse_resp = r
        if r.status_code >= 400:
            code = r.status_code
            try:
                body = r.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            r.close()
            raise http_error("GET", final, code, body, kind="SSE")
        if "text/event-stream" not in r.headers.get("content-type", "").lower():
            r.close()
            raise MCPProtocolError(f"SSE 回應不是 text/event-stream（GET {_safe_url(final)}，"
                                   f"HTTP {r.status_code}）")
        try:   # 串流本身是長連線：標頭收到後，之後的讀取不再套用逾時（由關閉 / 停止中斷）
            r.request.extensions["timeout"]["read"] = None
        except Exception:  # noqa: BLE001
            pass
        self._sse_base = final
        self._sse_thread = threading.Thread(target=self._sse_reader, daemon=True)
        self._sse_thread.start()
        with self._cond:
            while self._endpoint is None and self._sse_error is None:
                self._cond.wait(0.2)
                self._left(deadline)          # 停止 → Cancelled；超過總時間 → MCPTimeout
        if self._endpoint is None:
            raise MCPProtocolError(f"{self._sse_error}（GET {_safe_url(final)}）")
        if not same_origin(self._origin_url, self._endpoint) and not env_allow_cross_origin():
            ep = self._endpoint
            self._endpoint = None
            raise MCPRedirectError(f"SSE 伺服器指定的訊息端點在不同來源（{_safe_url(ep)}），Kite 預設拒絕"
                                   "（可設定 KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1，但不會送 Token / 自訂標頭）")
        if self.url_check:
            self.url_check(self._endpoint)
        if same_origin(self._origin_url, final):
            self.url = final

    def _sse_reader(self):
        try:
            for event, data in _iter_sse(self._sse_resp.iter_lines()):
                if event == "endpoint":
                    with self._cond:
                        self._endpoint = urljoin(self._sse_base, data.strip())
                        self._cond.notify_all()
                    continue
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for it in obj if isinstance(obj, list) else [obj]:
                    if not isinstance(it, dict):
                        continue
                    if "method" in it:
                        if it.get("id") is not None and self._endpoint:
                            self._reply_server_request(it, self._endpoint)
                        continue
                    if "id" in it and ("result" in it or "error" in it):
                        with self._cond:
                            self._pending[str(it["id"])] = it
                            self._cond.notify_all()
            err = "SSE 串流已結束"
        except Exception as exc:  # noqa: BLE001
            err = f"SSE 串流中斷：{exc}"
        with self._cond:
            self._sse_error = err
            self._cond.notify_all()

    def _request_sse(self, rid, msg: dict, deadline) -> dict:
        r, final = self._send("POST", self._endpoint, json_body=msg, deadline=deadline)
        if r.status_code >= 400:
            raise http_error("POST", final, r.status_code, r.text)
        # 有些伺服器直接在 POST 回應裡回 JSON
        if r.content:
            found = self._scan(r.text, rid, self._endpoint, deadline)
            if found is not None:
                return found
        key = str(rid)
        with self._cond:
            while key not in self._pending:
                if self._sse_error:
                    raise MCPConnectionError(self._sse_error)
                self._cond.wait(0.2)
                self._left(deadline)
            return self._pending.pop(key)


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

_TOOL_CACHE: "OrderedDict[str, tuple[float, list, str]]" = OrderedDict()
_TOOL_CACHE_TTL = 300.0
_TOOL_CACHE_MAX = 64              # 最多快取幾組伺服器設定（LRU，超過就淘汰最舊的）
_CACHE_LOCK = threading.Lock()


def _cache_get(key: str):
    now = _time.time()
    with _CACHE_LOCK:
        for k in [k for k, v in _TOOL_CACHE.items() if now - v[0] >= _TOOL_CACHE_TTL]:
            _TOOL_CACHE.pop(k, None)
        hit = _TOOL_CACHE.get(key)
        if hit is not None:
            _TOOL_CACHE.move_to_end(key)
        return hit


def _cache_put(key: str, tools: list, warning: str = ""):
    with _CACHE_LOCK:
        _TOOL_CACHE[key] = (_time.time(), tools, warning)
        _TOOL_CACHE.move_to_end(key)
        while len(_TOOL_CACHE) > _TOOL_CACHE_MAX:
            _TOOL_CACHE.popitem(last=False)


def _cfg_key(cfg: dict) -> str:
    raw = json.dumps([cfg.get("url"), cfg.get("transport"), cfg.get("headers") or {}],
                     sort_keys=True)
    return _hashlib.sha256(raw.encode()).hexdigest()


def is_retryable(exc: BaseException) -> bool:
    """MCPManager.call 是否重連再試一次：只看例外類型 / 狀態碼，不比對訊息文字。
    401 / 403 永不重試；伺服器明確回 JSON-RPC 錯誤、逾時、協定錯誤也不重試。"""
    if isinstance(exc, MCPHTTPError):
        return exc.status == 404          # session 過期（規格：重新初始化）
    if isinstance(exc, MCPConnectionError):
        return exc.retryable
    return False


class MCPManager:
    """在一次 agent 執行中管理多個遠端 MCP 伺服器：列工具、路由呼叫、結束時關閉。"""

    def __init__(self, servers: list[dict], cancel: CancelToken, url_check=None, ip_check=None):
        self.cancel = cancel
        self.url_check = url_check          # callable(url) -> None / raise
        self.ip_check = ip_check or getattr(url_check, "ip_check", None)
        self.servers: dict[str, dict] = {}
        self.errors: dict[str, str] = {}
        self.warnings: dict[str, str] = {}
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

    def trusted_readonly(self, fn_name: str) -> bool:
        """使用者是否在設定中對這個伺服器開啟「信任唯讀標註」。"""
        route = self.routes.get(fn_name)
        return bool(route and self.servers.get(route[0], {}).get("trust_readonly_hints"))

    def tool_name(self, fn_name: str) -> str:
        route = self.routes.get(fn_name)
        return route[1] if route else fn_name

    def _client(self, server: str) -> MCPClient:
        with self._lock:
            c = self._clients.get(server)
            if c is None:
                cfg = self.servers[server]
                if self.url_check:
                    self.url_check(cfg["url"])
                c = MCPClient(cfg, cancel=self.cancel, url_check=self.url_check, ip_check=self.ip_check)
                try:
                    c.connect()
                except BaseException:
                    c.close()               # 關閉連線、取消登記、停止 SSE 讀取執行緒
                    raise
                self._clients[server] = c
            return c

    def _drop(self, server: str):
        with self._lock:
            c = self._clients.pop(server, None)
        if c:
            c.close()

    def discover(self) -> list[dict]:
        """取得所有啟用伺服器的工具（快取 5 分鐘），回傳 function specs。"""
        for name, cfg in self.servers.items():
            key = _cfg_key(cfg)
            hit = _cache_get(key)
            if hit is not None:
                tools, warning = hit[1], hit[2]
            else:
                def _list(name=name):
                    c = self._client(name)
                    got = c.list_tools()
                    return got, (c.truncation_reason if c.tools_truncated else "")
                try:
                    tools, warning = run_cancellable(_list, self.cancel)
                    _cache_put(key, tools, warning)
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.errors[name] = str(exc)
                    continue
            if warning:
                self.warnings[name] = f"工具清單已截斷：{warning}"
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
        for attempt in range(2):          # 連線失效 / session 過期時重連一次
            try:
                res = run_cancellable(lambda: self._client(server).call_tool(tool, arguments), self.cancel)
                return tool_result_text(res)
            except Cancelled:
                raise
            except MCPRemoteError as exc:  # 伺服器明確回錯：連線正常，不重試
                last = exc
                break
            except MCPError as exc:
                last = exc
                self._drop(server)
                if attempt or not is_retryable(exc):
                    break
        return {"ok": False, "error": str(last)}

    def close(self):
        with self._lock:
            clients, self._clients = list(self._clients.values()), {}
        for c in clients:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def test_server(cfg: dict, url_check=None, timeout: float = 30.0, ip_check=None) -> dict:
    """「測試連線」：初始化並列出工具。整個測試（含轉址、SSE keep-alive）有總時間上限 timeout 秒，
    不會讓 API 執行緒卡住。失敗時 raise 的例外帶有 .diagnostics（給前端「診斷」區塊）。"""
    cfg = validate_config({**cfg, "enabled": True})
    if url_check:
        url_check(cfg["url"])
    c = MCPClient(cfg, timeout=timeout, url_check=url_check, ip_check=ip_check,
                  request_timeout=timeout, overall_timeout=timeout)
    try:
        info = c.connect()
        tools = c.list_tools()
        out = {"ok": True, "transport": c.transport,
               "server": (info or {}).get("serverInfo") or {},
               "protocol": (info or {}).get("protocolVersion", ""),
               "tools": [{"name": t.get("name"), "fn_name": tool_fn_name(cfg["name"], t.get("name", "")),
                          "description": (t.get("description") or "")[:200],
                          "annotations": t.get("annotations") if isinstance(t.get("annotations"), dict) else {}}
                         for t in tools],
               "diagnostics": c.diagnostics()}
        if c.tools_truncated:
            out["truncated"] = True
            out["warning"] = f"工具清單已截斷：{c.truncation_reason}"
        return out
    except Exception as exc:  # noqa: BLE001
        try:
            exc.diagnostics = c.diagnostics()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        c.close()

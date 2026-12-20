"""Agent 工具（function calling）。

內建工具：
  網路：search_web、web_fetch、http_request（皆有 SSRF 防護）
  計算：calculator
  檔案（限 agent 工作區）：list_files、read_file、write_file、edit_file、multi_edit、
        insert_lines、delete_file、move_file、copy_file、make_dir、file_info、
        glob_files、grep_files、read_document（docx / xlsx / pptx / pdf 純文字）、
        download_file（網址 → 工作區，有大小上限與 SSRF 防護）

工作區規則（2.4.0 起）：
  - 每個對話有自己的資料夾「對話/<標題>·<id 後 8 碼>」，工具的相對路徑以它為準（cwd）；
    以 / 開頭的路徑代表工作區根目錄（例如 /專案/報告/a.md）。
  - 工作區根目錄只放資料夾：在根目錄直接建立 / 上傳 / 移入一般檔案會被拒絕。
  執行：run_shell、run_python（cwd = 工作區，預設不設逾時，可被停止按鈕終止）
  規劃：todo_write（待辦清單，顯示在 UI）
  記憶：memory_save、memory_search、memory_delete
  Skills：load_skill
  子代理：spawn_subagent
另外遠端 MCP 伺服器的工具會以 mcp__<伺服器>__<工具> 名稱動態加入（見 agent.py）。

run_tool(name, arguments, ctx) 一律回傳 JSON 字串（給 LLM 的 tool 訊息）。
"""
from __future__ import annotations

import ast
import atexit
import codecs
import fnmatch
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser

import httpx

import netguard
from runctl import Cancelled, CancelToken

DATA_DIR = os.environ.get("DATA_DIR", "./data")
WORKSPACE = os.path.join(os.path.abspath(DATA_DIR), "agent_workspace")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


MAX_RESULT_CHARS = _env_int("KITE_TOOL_OUTPUT_CHARS", 20000)
MAX_FILE_BYTES = 2 * 1024 * 1024  # 讀寫內容上限 2MB
DOWNLOAD_MAX_BYTES = int(float(os.environ.get("KITE_DOWNLOAD_MAX_MB", "50") or 50) * 1024 * 1024)

# 工作區根目錄下的固定資料夾
CONV_DIR = "對話"      # 每個對話一個子資料夾
PROJ_DIR = "專案"      # 使用者 / agent 建立的專案資料夾（跨對話共用）
ROOT_DIRS = (CONV_DIR, PROJ_DIR)
HIDDEN_NAMES = (".kite_tmp",)


def ensure_workspace(path: str | None = None):
    os.makedirs(path or WORKSPACE, exist_ok=True)


def truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- 搜尋

_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}


def _clean_html(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?s)<br\s*/?>", "\n", html)
    html = re.sub(r"(?s)</(p|div|h[1-6]|li|tr)>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
                 .replace("&lt;", "<").replace("&gt;", ">")
                 .replace("&quot;", '"').replace("&#39;", "'"))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def search_web(query: str, max_results: int = 5) -> dict:
    """用 DuckDuckGo HTML 端點搜尋（免費、免金鑰）。"""
    if not query or not query.strip():
        return {"ok": False, "error": "query 不能為空"}
    max_results = max(1, min(int(max_results or 5), 10))
    try:
        resp = httpx.get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers=_SEARCH_HEADERS,
            timeout=20,
            follow_redirects=True,
        )
        resp.raise_for_status()
        html = resp.text
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"搜尋請求失敗：{exc}"}

    # 結果結構：<a class="result__a" href="...">title</a>
    #             <a class="result__snippet" ...>snippet</a>
    title_re = re.compile(
        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        re.S,
    )
    snip_re = re.compile(
        r'<a[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>',
        re.S,
    )
    titles = title_re.findall(html)
    snippets = snip_re.findall(html)

    # href 可能是 //duckduckgo.com/l/?uddg=<urlencoded> 或直連
    def real_url(href: str) -> str:
        if "uddg=" in href:
            m = re.search(r"uddg=([^&]+)", href)
            if m:
                from urllib.parse import unquote
                return unquote(m.group(1))
        return href

    results = []
    for i, (url, title) in enumerate(titles[:max_results]):
        snippet = _clean_html(snippets[i]) if i < len(snippets) else ""
        results.append({
            "title": _clean_html(title)[:300],
            "url": real_url(url)[:500],
            "snippet": snippet[:500],
        })
    if not results:
        return {"ok": True, "query": query, "results": [],
                "note": "沒有找到結果，可換關鍵字再試"}
    return {"ok": True, "query": query, "results": results}


# ---------------------------------------------------------------- 計算

_ALLOWED_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
}
_ALLOWED_UNARY = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
}
_SAFE_FUNCS = {
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos,
    "tan": math.tan, "log": math.log, "log10": math.log10,
    "exp": math.exp, "abs": abs, "round": round, "min": min, "max": max,
    "floor": math.floor, "ceil": math.ceil,
}


def _eval_node(node):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
        return _ALLOWED_BINOPS[type(node.op)](
            _eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY:
        return _ALLOWED_UNARY[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id in _SAFE_FUNCS:
        if node.keywords:
            raise ValueError("此函數不接受具名參數")
        args = [_eval_node(a) for a in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    if isinstance(node, ast.Name) and node.id in ("pi", "e"):
        return math.pi if node.id == "pi" else math.e
    raise ValueError(f"不支援的運算：{ast.dump(node)[:80]}")


def calculator(expression: str) -> dict:
    """安全計算器：支援 + - * / // % **、括號、sqrt/sin/cos/log/exp 等。"""
    try:
        tree = ast.parse(expression.strip(), mode="eval")
        value = _eval_node(tree)
        if isinstance(value, float) and math.isinf(value):
            return {"ok": False, "error": "結果為無窮大"}
        if isinstance(value, float) and abs(value) > 1e15:
            return {"ok": False, "error": "結果數值過大"}
        return {"ok": True, "expression": expression, "result": value}
    except ZeroDivisionError:
        return {"ok": False, "error": "除以零"}
    except Exception as exc:
        return {"ok": False, "error": f"無法計算：{exc}"}



# ---------------------------------------------------------------- 工具執行環境

class ToolContext:
    """一次 agent 執行時，工具可用的環境。"""

    def __init__(self, workspace: str | None = WORKSPACE,
                 cancel: CancelToken | None = None, store=None,
                 skills: dict | None = None, spawn=None, emit=None,
                 file_url=None, call_id: str = "", cwd: str = "", hub_ctx: dict | None = None,
                 bg_owner: str = ""):
        self.workspace = os.path.abspath(workspace) if workspace else None
        # 目前對話的資料夾（相對於工作區根目錄，例如 "對話/報告·1a2b3c4d"）；空字串 = 根目錄
        self.cwd = (cwd or "").replace("\\", "/").strip("/")
        self.cancel = cancel or CancelToken()
        self.store = store          # 記憶 / 待辦存取（agent.py 的 Store）
        self.skills = skills or {}  # name -> {name, description, body, files}
        self.spawn = spawn          # spawn(agent_ref, task, call_id) -> dict
        self.emit = emit or (lambda ev: None)
        self.file_url = file_url or (lambda rel: "/api/files/" + rel)
        self.call_id = call_id
        self.hub_ctx = hub_ctx      # 協作主控臺：{hub, room_id, member_id, depth}
        self.bg_owner = bg_owner or ""   # 背景 shell 的擁有者（一次頂層執行；子代理共用）

    def for_call(self, call_id: str) -> "ToolContext":
        c = ToolContext.__new__(ToolContext)
        c.__dict__.update(self.__dict__)
        c.call_id = call_id
        return c


def _ws(ctx: ToolContext) -> str:
    if not ctx.workspace:
        raise PermissionError("此模式下沒有可用的工作區")
    ensure_workspace(ctx.workspace)
    return ctx.workspace


def safe_path(ws: str, rel: str) -> str:
    """把相對路徑轉為工作區內的絕對路徑；擋下 .. 與符號連結越界。"""
    rel = (rel or ".").replace("\\", "/")
    if rel.startswith("/"):
        rel = rel.lstrip("/")
    root = os.path.realpath(ws)
    p = os.path.realpath(os.path.join(root, rel))
    if p != root and not p.startswith(root + os.sep):
        raise PermissionError("路徑超出工作區範圍")
    return p


def _rel(ws: str, full: str) -> str:
    return os.path.relpath(full, os.path.realpath(ws)).replace(os.sep, "/")


def resolve_path(ws: str, cwd: str, rel: str) -> str:
    """工具用的路徑解析：相對路徑以 cwd（對話資料夾）為準；/ 開頭代表工作區根目錄。
    最後一律交給 safe_path 檢查（.. 與符號連結都不能離開工作區）。"""
    rel = (rel or ".").replace("\\", "/")
    if rel.startswith("/"):
        return safe_path(ws, rel)
    base = (cwd or "").strip("/")
    return safe_path(ws, f"{base}/{rel}" if base else rel)


def _p(ctx: "ToolContext", ws: str, rel: str) -> str:
    return resolve_path(ws, ctx.cwd, rel)


def _disp(ctx: "ToolContext", ws: str, full: str) -> str:
    """回給 LLM 的路徑：在 cwd 內用相對路徑，否則用 / 開頭的工作區路徑（都能原樣再傳回工具）。"""
    r = _rel(ws, full)
    cwd = ctx.cwd
    if not cwd:
        return r
    if r == cwd:
        return "."
    if r.startswith(cwd + "/"):
        return r[len(cwd) + 1:]
    return "/" + r


def is_root_file_target(ws: str, full: str) -> bool:
    """目標是否位於工作區根目錄（根目錄只允許資料夾）。"""
    return os.path.dirname(full) == os.path.realpath(ws)


def root_file_error(ctx: "ToolContext | None", full: str) -> dict:
    name = os.path.basename(full)
    cwd = ctx.cwd if ctx else ""
    hint = (f"請放到目前對話的資料夾（直接用相對路徑 {name} 即可，會存到 /{cwd}/{name}）"
            if cwd else f"請放到資料夾內，例如 /{PROJ_DIR}/<專案名稱>/{name}")
    return {"ok": False, "error": f"工作區根目錄只能放資料夾，不能直接放檔案「{name}」。{hint}"}


def not_found(ctx: "ToolContext | None", ws: str, rel: str, full: str, what: str = "檔案") -> dict:
    """「不存在」錯誤：附上實際解析到的工作區路徑與路徑規則提示；根目錄 / 專案資料夾有同名路徑時建議它。"""
    rel = str(rel or "")
    shown = "/" + _rel(ws, full) if full != os.path.realpath(ws) else "/"
    cwd = (ctx.cwd if ctx else "") or ""
    msg = f"{what}不存在：{rel}（實際解析為工作區路徑 {shown}）。"
    out = {"ok": False, "resolved_path": shown}
    if cwd:
        msg += (f"相對路徑以目前對話資料夾 /{cwd} 為準；要指工作區根目錄請以 / 開頭，"
                f"例如 /{PROJ_DIR}/<名稱>/檔案。")
    cands = []
    r = rel.replace("\\", "/").lstrip("/")
    if r and not r.startswith(".."):
        tries = [r] if not rel.startswith("/") else []
        if not r.startswith(PROJ_DIR + "/") and not r.startswith(CONV_DIR + "/"):
            tries.append(f"{PROJ_DIR}/{r}")
        for t in tries:
            try:
                p = safe_path(ws, t)
            except PermissionError:
                continue
            if p != full and os.path.exists(p):
                cands.append("/" + _rel(ws, p))
    if cands:
        msg += "找到同名路徑：" + "、".join(cands) + "，是不是要用這個？"
        out["did_you_mean"] = cands
    else:
        msg += "可先用 list_files 或 glob_files 確認實際位置。"
    out["error"] = msg
    return out


_BAD_NAME = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


def clean_folder_name(name: str, default: str = "未命名", limit: int = 40) -> str:
    """把標題變成安全的資料夾名稱（去掉路徑分隔字元與控制字元）。"""
    n = _BAD_NAME.sub(" ", str(name or ""))
    n = re.sub(r"\s+", " ", n).strip().strip(".").strip()
    n = n.replace("·", "・")
    return (n[:limit].strip() or default)


def conversation_dir(ws: str, session_id: str, title: str = "") -> str:
    """確保對話資料夾存在，回傳相對於工作區根目錄的路徑「對話/<標題>·<id8>」。

    以 id 後 8 碼辨識：對話改名後仍沿用原本的資料夾。"""
    sid = re.sub(r"[^A-Za-z0-9]", "", str(session_id or ""))
    tag = "·" + (sid[-8:] if sid else "00000000")
    base = safe_path(ws, CONV_DIR)
    os.makedirs(base, exist_ok=True)
    try:
        for n in os.listdir(base):
            if n.endswith(tag) and os.path.isdir(os.path.join(base, n)) \
                    and not os.path.islink(os.path.join(base, n)):
                return f"{CONV_DIR}/{n}"
    except OSError:
        pass
    name = clean_folder_name(title, "未命名對話") + tag
    full = safe_path(ws, f"{CONV_DIR}/{name}")
    os.makedirs(full, exist_ok=True)
    return f"{CONV_DIR}/{name}"


def _cwd_abs(ctx: "ToolContext", ws: str) -> str:
    if not ctx.cwd:
        return os.path.realpath(ws)
    full = safe_path(ws, ctx.cwd)
    os.makedirs(full, exist_ok=True)
    return full


# ---------------------------------------------------------------- 網頁抓取

class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head", "nav", "aside", "footer",
            "iframe", "canvas", "button", "select"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "header", "footer", "pre", "blockquote",
             "table", "ul", "ol", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self.description = ""
        self._in_title = False
        self.links: list[tuple[str, str]] = []
        self._href = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "meta" and not self.description:
            a = dict(attrs)
            if (a.get("name") or a.get("property") or "").lower() in ("description", "og:description"):
                self.description = (a.get("content") or "").strip()[:500]
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.parts.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.parts.append("- ")
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._link_text = []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a" and self._href:
            txt = "".join(self._link_text).strip()
            if txt and len(self.links) < 200 and not self._href.startswith(("#", "javascript:", "mailto:")):
                self.links.append((txt[:80], self._href[:300]))
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self.skip:
            return
        self.parts.append(data)
        if self._href is not None:
            self._link_text.append(data)

    def text(self) -> str:
        t = "".join(self.parts)
        t = re.sub(r"[ \t\r\f\v]+", " ", t)
        t = re.sub(r" *\n *", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        return t.strip()


def _parse_html(html: str) -> "_TextExtractor":
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001
        pass
    return p


def html_to_text(html: str) -> tuple[str, str, list]:
    p = _parse_html(html)
    return p.title.strip(), p.text(), p.links


def _guarded_request(method: str, url: str, ctx: ToolContext, headers=None,
                     content=None, json_body=None, max_redirects: int = 5,
                     timeout: float = 60.0, max_bytes: int = 5 * 1024 * 1024, sink=None):
    """每次（含重新導向）都做 SSRF 檢查的請求，回傳 (resp, body_bytes, final_url)。

    sink：選填，逐塊接收內容的函式（回傳 False = 停止讀取）；給了就不在記憶體累積內容。"""
    h = {**_SEARCH_HEADERS, **(headers or {})}
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        hid = ctx.cancel.register(client.close)
        try:
            for _ in range(max_redirects + 1):
                netguard.check_url(url, allow_private=False)
                with client.stream(method, url, headers=h, content=content,
                                   json=json_body) as r:
                    if r.is_redirect and r.headers.get("location"):
                        url = str(r.url.join(r.headers["location"]))
                        if r.status_code in (301, 302, 303):
                            method, content, json_body = "GET", None, None
                        continue
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        if sink is not None:
                            if r.status_code >= 400:
                                break
                            if sink(chunk) is False:
                                break
                            continue
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            break
                    return r, bytes(buf[:max_bytes]), str(r.url)
            raise ValueError("重新導向次數過多")
        except httpx.HTTPError as exc:
            if ctx.cancel.is_set():
                raise Cancelled() from exc
            raise
        finally:
            ctx.cancel.unregister(hid)


def web_fetch(ctx: ToolContext, url: str, max_chars: int = 20000,
              include_links: bool = False, start_char: int = 0) -> dict:
    """網頁 → 易讀純文字（去掉 script / 導覽列 / 頁尾）；PDF 會擷取文字；長頁面可用 start_char 分段讀。"""
    from urllib.parse import urljoin
    try:
        r, body, final = _guarded_request("GET", url, ctx, max_bytes=10 * 1024 * 1024)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"網址被封鎖：{exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"抓取失敗：{exc}"}
    ctype = r.headers.get("content-type", "")
    out = {"ok": r.status_code < 400, "status": r.status_code, "url": final,
           "content_type": ctype}
    low = ctype.lower()
    if "pdf" in low or body[:5] == b"%PDF-":
        try:
            text = _pdf_text(body)
        except ValueError as exc:
            out["content"] = f"（PDF，{len(body)} bytes：{exc}；可用 download_file 存到工作區）"
            return out
        out["kind"] = "pdf"
        out.update(_page_text(text, max_chars, start_char))
        return out
    text = body.decode(r.encoding or "utf-8", "replace") if body else ""
    if "html" in low or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        p = _parse_html(text)
        out["title"] = p.title.strip()
        if p.description:
            out["description"] = p.description
        out.update(_page_text(p.text(), max_chars, start_char))
        if include_links:
            seen, links = set(), []
            for t, h in p.links:
                h = urljoin(final, h)
                if h not in seen:
                    seen.add(h)
                    links.append({"text": t, "href": h})
            out["links"] = links
    elif any(k in low for k in ("json", "text", "xml", "javascript", "csv")) or not ctype:
        out.update(_page_text(text, max_chars, start_char))
    else:
        out["content"] = f"（二進位內容 {ctype}，{len(body)} bytes，未顯示；可用 download_file 存到工作區）"
    return out


def http_request(ctx: ToolContext, url: str, method: str = "GET",
                 headers: dict | None = None, body: str | None = None,
                 json_body=None, max_chars: int = 20000) -> dict:
    method = (method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        return {"ok": False, "error": f"不支援的方法：{method}"}
    try:
        r, data, final = _guarded_request(
            method, url, ctx, headers=headers if isinstance(headers, dict) else None,
            content=body.encode("utf-8") if isinstance(body, str) else None,
            json_body=json_body)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"網址被封鎖：{exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"請求失敗：{exc}"}
    keep = {k: v for k, v in r.headers.items()
            if k.lower() in ("content-type", "content-length", "location",
                             "date", "etag", "last-modified", "retry-after")}
    text = data.decode(r.encoding or "utf-8", "replace")
    return {"ok": r.status_code < 400, "status": r.status_code, "url": final,
            "headers": keep, "body": text[:max(200, min(int(max_chars or 20000), 100000))]}


# ---------------------------------------------------------------- 檔案

def list_files(ctx: ToolContext, path: str = ".") -> dict:
    ws = _ws(ctx)
    base = _p(ctx, ws, path)
    if not os.path.exists(base):
        return not_found(ctx, ws, path, base, "路徑")
    if os.path.isfile(base):
        st = os.stat(base)
        return {"ok": True, "files": [{"name": os.path.basename(base),
                                       "type": "file", "size": st.st_size}]}
    entries = []
    for name in sorted(os.listdir(base)):
        if name in HIDDEN_NAMES or name.startswith(".kite_save_"):
            continue
        full = os.path.join(base, name)
        isdir = os.path.isdir(full)
        entries.append({"name": name, "type": "dir" if isdir else "file",
                        "size": None if isdir else os.path.getsize(full)})
    return {"ok": True, "path": _disp(ctx, ws, base), "files": entries[:500],
            "truncated": len(entries) > 500}


def read_file(ctx: ToolContext, path: str, start_line: int = 1,
              max_lines: int = 400) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.isfile(full):
        if os.path.isdir(full):
            return {"ok": False, "error": f"{path} 是資料夾，不是檔案（可用 list_files 查看內容）"}
        return not_found(ctx, ws, path, full)
    size = os.path.getsize(full)
    if size > MAX_FILE_BYTES * 5:
        return {"ok": False, "error": f"檔案過大（{size} bytes）"}
    with open(full, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8000]:
        hint = "；文件檔請改用 read_document" if _ext_of(full) in DOC_EXTS else ""
        return {"ok": False, "error": "這是二進位檔，無法以文字讀取" + hint,
                "size": size, "download_url": ctx.file_url(_rel(ws, full))}
    lines = raw.decode("utf-8", "replace").splitlines()
    start_line = max(1, int(start_line or 1))
    max_lines = max(1, min(int(max_lines or 400), 3000))
    chunk = lines[start_line - 1: start_line - 1 + max_lines]
    # cat -n 風格（與 Claude Code 的 Read 相同）：右對齊行號 + Tab + 原始內容
    numbered = "\n".join(f"{i + start_line:>6}\t{line}" for i, line in enumerate(chunk))
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
            "total_lines": len(lines),
            "returned_lines": f"{start_line}~{start_line + len(chunk) - 1}",
            "content": numbered[:MAX_RESULT_CHARS - 300],
            "line_format": "cat -n (line number, tab, content)"}


def write_file(ctx: ToolContext, path: str, content: str, append: bool = False) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if full == os.path.realpath(ws) or os.path.isdir(full):
        return {"ok": False, "error": "請指定檔名（這是資料夾）"}
    if is_root_file_target(ws, full) and not os.path.isfile(full):
        return root_file_error(ctx, full)
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        return {"ok": False, "error": "內容過大（>2MB）"}
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "a" if append else "w", encoding="utf-8") as f:
        n = f.write(content)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "chars_written": n,
            "mode": "append" if append else "write", "download_url": ctx.file_url(rel)}


def _read_text_for_edit(full: str) -> str:
    if os.path.getsize(full) > MAX_FILE_BYTES * 5:
        raise ValueError("檔案過大，無法編輯")
    with open(full, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8000]:
        raise ValueError("這是二進位檔，無法以文字編輯")
    return raw.decode("utf-8", "replace")


def _atomic_write(full: str, text: str):
    d = os.path.dirname(full)
    tmp = os.path.join(d, f".kite_save_{os.urandom(4).hex()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        try:
            shutil.copymode(full, tmp)
        except OSError:
            pass
        os.replace(tmp, full)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _apply_edit(text: str, old: str, new: str, replace_all: bool) -> tuple[str, int, str]:
    if not old:
        return text, 0, "old_string 不能為空"
    n = text.count(old)
    if n == 0:
        return text, 0, "找不到 old_string（必須與檔案內容完全一致，含空白與縮排）"
    if n > 1 and not replace_all:
        return text, 0, f"old_string 出現 {n} 次，請提供更多上下文讓它唯一，或設 replace_all=true"
    return (text.replace(old, new) if replace_all else text.replace(old, new, 1)), (n if replace_all else 1), ""


def edit_file(ctx: ToolContext, path: str, old_string: str, new_string: str,
              replace_all: bool = False) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.isfile(full):
        if os.path.isdir(full):
            return {"ok": False, "error": f"{path} 是資料夾，不是檔案（可用 list_files 查看內容）"}
        return not_found(ctx, ws, path, full)
    try:
        text = _read_text_for_edit(full)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    text, n, err = _apply_edit(text, old_string, new_string if new_string is not None else "", replace_all)
    if err:
        return {"ok": False, "error": err}
    _atomic_write(full, text)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "replacements": n,
            "download_url": ctx.file_url(rel)}


def multi_edit(ctx: ToolContext, path: str, edits: list) -> dict:
    """一次套用多組取代（依序、全部成功才寫入）。"""
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.isfile(full):
        if os.path.isdir(full):
            return {"ok": False, "error": f"{path} 是資料夾，不是檔案（可用 list_files 查看內容）"}
        return not_found(ctx, ws, path, full)
    if not isinstance(edits, list) or not edits:
        return {"ok": False, "error": "edits 必須是非空陣列：[{old_string, new_string, replace_all?}]"}
    if len(edits) > 100:
        return {"ok": False, "error": "一次最多 100 組取代"}
    try:
        text = _read_text_for_edit(full)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    total = 0
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict):
            return {"ok": False, "error": f"第 {i} 組格式錯誤（需要物件）"}
        text, n, err = _apply_edit(text, str(e.get("old_string") or ""),
                                   str(e.get("new_string") if e.get("new_string") is not None else ""),
                                   bool(e.get("replace_all")))
        if err:
            return {"ok": False, "error": f"第 {i} 組失敗，檔案未修改：{err}"}
        total += n
    _atomic_write(full, text)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "edits": len(edits),
            "replacements": total, "download_url": ctx.file_url(rel)}


def insert_lines(ctx: ToolContext, path: str, line: int, text: str) -> dict:
    """在第 line 行之前插入文字（line=0 或大於總行數 = 加在結尾）。"""
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.isfile(full):
        if os.path.isdir(full):
            return {"ok": False, "error": f"{path} 是資料夾，不是檔案（可用 list_files 查看內容）"}
        return not_found(ctx, ws, path, full)
    try:
        cur = _read_text_for_edit(full)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    text = text if isinstance(text, str) else str(text)
    lines = cur.splitlines(keepends=True)
    eol = "\r\n" if "\r\n" in cur else "\n"
    ins = text if text.endswith(("\n", "\r")) else text + eol
    line = int(line or 0)
    if line < 0:
        return {"ok": False, "error": "line 不能是負數"}
    if line == 0 or line > len(lines):
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += eol
        lines.append(ins)
        at = len(lines)
    else:
        lines.insert(line - 1, ins)
        at = line
    _atomic_write(full, "".join(lines))
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "inserted_at_line": at,
            "lines_inserted": ins.count("\n") or 1, "download_url": ctx.file_url(rel)}


def delete_file(ctx: ToolContext, path: str, recursive: bool = False) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "不能刪除整個工作區"}
    if ctx.cwd and full == safe_path(ws, ctx.cwd):
        return {"ok": False, "error": "不能刪除目前對話的資料夾本身（可以刪除裡面的檔案）"}
    if not os.path.lexists(full):
        return not_found(ctx, ws, path, full, "路徑")
    if os.path.isdir(full) and not os.path.islink(full):
        if not recursive and os.listdir(full):
            return {"ok": False, "error": "資料夾不是空的，要刪除請設 recursive=true"}
        shutil.rmtree(full)
    else:
        os.remove(full)
    return {"ok": True, "deleted": _disp(ctx, ws, full)}


def _check_dest(ctx, ws, src, dst, overwrite):
    root = os.path.realpath(ws)
    if src == root or dst == root:
        return None, {"ok": False, "error": "路徑不合法"}
    if not os.path.exists(src):
        return None, {"ok": False, "error": "來源不存在"}
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    if dst == src or (os.path.isdir(src) and dst.startswith(src + os.sep)):
        return None, {"ok": False, "error": "目的地不能是來源本身或來源的子資料夾"}
    if not os.path.isdir(src) and is_root_file_target(ws, dst):
        return None, root_file_error(ctx, dst)
    if os.path.isdir(dst) and not os.path.islink(dst):
        return None, {"ok": False, "error": "目的地已有同名資料夾（不會覆蓋資料夾，請先改名或刪除）"}
    if os.path.lexists(dst) and not overwrite:
        return None, {"ok": False, "error": "目的地已存在，要覆蓋請設 overwrite=true"}
    return dst, None


def move_file(ctx: ToolContext, source: str, destination: str,
              overwrite: bool = False) -> dict:
    ws = _ws(ctx)
    src, dst = _p(ctx, ws, source), _p(ctx, ws, destination)
    if not os.path.exists(src):
        return not_found(ctx, ws, source, src, "來源")
    dst, err = _check_dest(ctx, ws, src, dst, overwrite)
    if err:
        return err
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    out = {"ok": True, "from": _disp(ctx, ws, src), "to": _disp(ctx, ws, dst), "ws_path": _rel(ws, dst)}
    if os.path.isfile(dst):
        out["download_url"] = ctx.file_url(_rel(ws, dst))
    return out


def copy_file(ctx: ToolContext, source: str, destination: str,
              overwrite: bool = False) -> dict:
    """複製檔案或資料夾（資料夾內的符號連結照連結複製，不會把工作區外的內容拷進來）。"""
    ws = _ws(ctx)
    src, dst = _p(ctx, ws, source), _p(ctx, ws, destination)
    if not os.path.exists(src):
        return not_found(ctx, ws, source, src, "來源")
    dst, err = _check_dest(ctx, ws, src, dst, overwrite)
    if err:
        return err
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isdir(src):
        n = 0

        def _ignore(d, names):
            nonlocal n
            ctx.cancel.raise_if()
            n += len(names)
            if n > 20000:
                raise ValueError("檔案數量過多（>20000）")
            return [x for x in names if x in HIDDEN_NAMES]
        shutil.copytree(src, dst, symlinks=True, ignore=_ignore)
    else:
        shutil.copy2(src, dst)
    rel = _rel(ws, dst)
    out = {"ok": True, "from": _disp(ctx, ws, src), "to": _disp(ctx, ws, dst), "ws_path": rel}
    if os.path.isfile(dst):
        out["download_url"] = ctx.file_url(rel)
    return out


def make_dir(ctx: ToolContext, path: str) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "請指定資料夾名稱"}
    if os.path.exists(full) and not os.path.isdir(full):
        return {"ok": False, "error": "同名檔案已存在"}
    existed = os.path.isdir(full)
    os.makedirs(full, exist_ok=True)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
            "created": not existed}


def _ext_of(path: str) -> str:
    return os.path.splitext(path)[1].lower().lstrip(".")


def file_info(ctx: ToolContext, path: str = ".") -> dict:
    """檔案 / 資料夾資訊：大小、修改時間、類型、行數、SHA-256、資料夾內容統計。"""
    import hashlib
    import mimetypes
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.lexists(full):
        return not_found(ctx, ws, path, full, "路徑")
    st = os.stat(full)
    out = {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
           "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}
    if os.path.isdir(full):
        files = dirs = total = 0
        for dp, dns, fns in os.walk(full):
            ctx.cancel.raise_if()
            dns[:] = [d for d in dns if d not in HIDDEN_NAMES]
            dirs += len(dns)
            for fn in fns:
                files += 1
                try:
                    total += os.path.getsize(os.path.join(dp, fn))
                except OSError:
                    pass
            if files > 100000:
                out["truncated"] = True
                break
        out.update(type="dir", files=files, dirs=dirs, total_size=total)
        return out
    out.update(type="file", size=st.st_size, ext=_ext_of(full),
               mime=mimetypes.guess_type(full)[0] or "application/octet-stream")
    if st.st_size <= 50 * 1024 * 1024:
        h = hashlib.sha256()
        is_text, lines, last = True, 0, b""
        with open(full, "rb") as f:
            first = True
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                ctx.cancel.raise_if()
                h.update(chunk)
                if first and b"\x00" in chunk[:8000]:
                    is_text = False
                first = False
                lines += chunk.count(b"\n")
                last = chunk[-1:]
        out["sha256"] = h.hexdigest()
        out["is_text"] = is_text
        if is_text:
            out["lines"] = lines + (1 if last and last != b"\n" else 0)
    out["download_url"] = ctx.file_url(_rel(ws, full))
    return out


def _walk(ws: str, base: str):
    for dp, dns, fns in os.walk(base):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "__pycache__", ".kite_tmp", ".venv")]
        for fn in fns:
            yield os.path.join(dp, fn)


def glob_files(ctx: ToolContext, pattern: str, path: str = ".",
               max_results: int = 200) -> dict:
    ws = _ws(ctx)
    base = _p(ctx, ws, path)
    if not os.path.exists(base):
        return not_found(ctx, ws, path, base, "路徑")
    max_results = max(1, min(int(max_results or 200), 2000))
    pat = pattern or "*"
    out = []
    for full in _walk(ws, base):
        rel = os.path.relpath(full, base).replace(os.sep, "/")
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(full), pat) or (
                pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:])):
            out.append(_disp(ctx, ws, full))
            if len(out) >= max_results:
                break
    return {"ok": True, "pattern": pat, "matches": out, "count": len(out)}


def grep_files(ctx: ToolContext, pattern: str, path: str = ".", glob: str = "",
               ignore_case: bool = False, max_results: int = 100) -> dict:
    ws = _ws(ctx)
    base = _p(ctx, ws, path)
    if not os.path.exists(base):
        return not_found(ctx, ws, path, base, "路徑")
    try:
        rx = re.compile(pattern, re.I if ignore_case else 0)
    except re.error as exc:
        return {"ok": False, "error": f"正規表示式錯誤：{exc}"}
    max_results = max(1, min(int(max_results or 100), 1000))
    files = [base] if os.path.isfile(base) else _walk(ws, base)
    hits = []
    for full in files:
        ctx.cancel.raise_if()
        if glob and not fnmatch.fnmatch(os.path.basename(full), glob):
            continue
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES * 5:
                continue
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:4000]:
            continue
        for i, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
            if rx.search(line):
                hits.append({"file": _disp(ctx, ws, full), "line": i, "text": line.strip()[:300]})
                if len(hits) >= max_results:
                    return {"ok": True, "matches": hits, "truncated": True}
    return {"ok": True, "matches": hits, "count": len(hits)}


# ---------------------------------------------------------------- 壓縮 / 解壓縮（純 Python zipfile，不需要系統的 zip 指令）

ZIP_MAX_BYTES = int(float(os.environ.get("KITE_ZIP_MAX_MB", "200") or 200) * 1024 * 1024)
ZIP_MAX_FILES = _env_int("KITE_ZIP_MAX_FILES", 20000)
_ZIP_SKIP_DIRS = {".kite_tmp", "__pycache__"}


def _zip_skip_name(name: str) -> bool:
    return name in HIDDEN_NAMES or name.startswith(".kite_save_")


def collect_zip_entries(ws: str, sources: list[str], skip: set[str] | None = None,
                        cancel=None) -> tuple[list[tuple[str, str]], list[str], int]:
    """把來源（絕對路徑，檔案或資料夾）展開成 [(絕對路徑, 壓縮檔內名稱)]。

    資料夾保留結構（以資料夾名稱為最上層）；指向工作區外的符號連結一律略過；
    skip 內的路徑（例如輸出檔本身）略過。超過數量或大小上限時丟 ValueError。"""
    root = os.path.realpath(ws)
    skip = {os.path.realpath(p) for p in (skip or set())}
    entries: list[tuple[str, str]] = []
    dir_entries: list[str] = []
    used: set[str] = set()
    total = 0

    def inside(p: str) -> bool:
        rp = os.path.realpath(p)
        return rp == root or rp.startswith(root + os.sep)

    def add(full: str, arc: str):
        nonlocal total
        if cancel is not None:
            cancel.raise_if()
        if os.path.realpath(full) in skip or not inside(full) or not os.path.isfile(full):
            return
        base, n = arc, 2
        while arc in used:
            stem, ext = os.path.splitext(base)
            arc, n = f"{stem} ({n}){ext}", n + 1
        used.add(arc)
        total += os.path.getsize(full)
        if len(entries) + 1 > ZIP_MAX_FILES:
            raise ValueError(f"檔案數量超過上限 {ZIP_MAX_FILES} 個（KITE_ZIP_MAX_FILES）")
        if total > ZIP_MAX_BYTES:
            raise ValueError(f"內容總大小超過上限 {ZIP_MAX_BYTES // 1024 // 1024}MB（KITE_ZIP_MAX_MB）")
        entries.append((full, arc))

    for src in sources:
        name = os.path.basename(src.rstrip(os.sep)) or "workspace"
        if os.path.isdir(src):
            top = name if os.path.realpath(src) != root else ""
            for dp, dns, fns in os.walk(src):
                dns[:] = sorted(d for d in dns if d not in _ZIP_SKIP_DIRS and not _zip_skip_name(d)
                                and not (os.path.islink(os.path.join(dp, d))))
                relp = os.path.relpath(dp, src).replace(os.sep, "/")
                prefix = "/".join(x for x in (top, "" if relp == "." else relp) if x)
                if prefix and not fns and not dns:
                    dir_entries.append(prefix + "/")
                for fn in sorted(fns):
                    if _zip_skip_name(fn):
                        continue
                    add(os.path.join(dp, fn), f"{prefix}/{fn}" if prefix else fn)
        else:
            add(src, name)
    return entries, dir_entries, total


def write_zip(target, entries, dir_entries=(), cancel=None):
    """寫出 zip（target 可為路徑或可寫入的檔案物件）。檔名一律 UTF-8。"""
    import zipfile
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for d in dir_entries:
            z.writestr(zipfile.ZipInfo(d), b"")
        for full, arc in entries:
            if cancel is not None:
                cancel.raise_if()
            z.write(full, arc)


def zip_files(ctx: ToolContext, paths, output: str = "", overwrite: bool = False) -> dict:
    """把檔案 / 資料夾打包成 .zip（保留資料夾結構、UTF-8 檔名）。預設輸出到目前對話資料夾。"""
    ws = _ws(ctx)
    root = os.path.realpath(ws)
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "paths 必須是非空陣列，例如 [\"/專案/網站\"] 或 [\"報告.md\", \"圖片\"]"}
    sources = []
    for p in paths:
        full = _p(ctx, ws, str(p))
        if not os.path.exists(full):
            return not_found(ctx, ws, str(p), full, "要打包的路徑")
        sources.append(full)
    # 輸出位置：預設 = 目前對話資料夾；沒有對話資料夾時放在第一個來源旁邊
    if len(sources) == 1:
        nm = os.path.basename(sources[0].rstrip(os.sep)) if sources[0] != root else "workspace"
        default_name = (os.path.splitext(nm)[0] if os.path.isfile(sources[0]) else nm) + ".zip"
    else:
        default_name = "打包.zip"
    if output:
        out = _p(ctx, ws, str(output))
        if os.path.isdir(out):
            out = os.path.join(out, default_name)
        elif not out.lower().endswith(".zip"):
            out += ".zip"
    else:
        base = _cwd_abs(ctx, ws) if ctx.cwd else os.path.dirname(sources[0].rstrip(os.sep))
        out = os.path.join(base, default_name)
    out = safe_path(ws, _rel(ws, out))
    if out == root:
        return {"ok": False, "error": "請指定輸出檔名"}
    if is_root_file_target(ws, out):
        return root_file_error(ctx, out)
    if os.path.isdir(out):
        return {"ok": False, "error": f"輸出位置是資料夾：{_disp(ctx, ws, out)}"}
    if os.path.lexists(out) and not overwrite:
        return {"ok": False, "error": f"輸出檔已存在：{_disp(ctx, ws, out)}，要覆蓋請設 overwrite=true，或換個 output 檔名"}
    try:
        entries, dirs, total = collect_zip_entries(ws, sources, skip={out}, cancel=ctx.cancel)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not entries and not dirs:
        return {"ok": False, "error": "沒有可打包的檔案（來源是空的，或只有被略過的暫存檔 / 工作區外的連結）"}
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = os.path.join(os.path.dirname(out), f".kite_save_{os.urandom(4).hex()}")
    try:
        write_zip(tmp, entries, dirs, cancel=ctx.cancel)
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    rel = _rel(ws, out)
    return {"ok": True, "path": _disp(ctx, ws, out), "ws_path": rel, "files": len(entries),
            "folders_only": len(dirs), "original_bytes": total, "zip_bytes": os.path.getsize(out),
            "sample": [a for _, a in entries[:20]], "download_url": ctx.file_url(rel)}


def _zip_member_name(info) -> str:
    """修正非 UTF-8 標記的檔名（Windows 中文壓縮檔常見 Big5 / GBK）。"""
    name = info.filename
    if info.flag_bits & 0x800 or name.isascii():
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "cp950", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def unzip_file(ctx: ToolContext, path: str, destination: str = "", overwrite: bool = False) -> dict:
    """解壓縮 .zip 到資料夾（預設 = 壓縮檔旁邊、同名的資料夾）。擋 zip-slip、符號連結與壓縮炸彈。"""
    import stat as _stat
    import zipfile
    ws = _ws(ctx)
    root = os.path.realpath(ws)
    src = _p(ctx, ws, path)
    if not os.path.isfile(src):
        return not_found(ctx, ws, path, src, "壓縮檔")
    if destination:
        dest = _p(ctx, ws, str(destination))
    else:
        dest = os.path.join(os.path.dirname(src), os.path.splitext(os.path.basename(src))[0] or "解壓縮")
        dest = safe_path(ws, _rel(ws, dest))
    if dest == root:
        return {"ok": False, "error": f"不能直接解壓到工作區根目錄（根目錄只能放資料夾），請指定資料夾，例如 /{PROJ_DIR}/<名稱>"}
    if os.path.exists(dest) and not os.path.isdir(dest):
        return {"ok": False, "error": f"目的地是檔案：{_disp(ctx, ws, dest)}"}
    try:
        z = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as exc:
        return {"ok": False, "error": f"不是有效的 zip 檔：{exc}"}
    plan, skipped, total = [], [], 0
    with z:
        infos = z.infolist()
        if len(infos) > ZIP_MAX_FILES:
            return {"ok": False, "error": f"壓縮檔內檔案數量 {len(infos)} 超過上限 {ZIP_MAX_FILES}（KITE_ZIP_MAX_FILES）"}
        for info in infos:
            name = _zip_member_name(info).replace("\\", "/")
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if name.startswith("/") or ".." in parts or (parts and re.match(r"^[A-Za-z]:", parts[0])):
                return {"ok": False, "error": f"壓縮檔含有不安全的路徑「{name}」（企圖寫到目的地外），已拒絕整個解壓縮"}
            if not parts:
                continue
            mode = info.external_attr >> 16
            if _stat.S_ISLNK(mode):
                skipped.append(name)
                continue
            target = os.path.realpath(os.path.join(dest, *parts))
            if target != os.path.realpath(dest) and not target.startswith(os.path.realpath(dest) + os.sep):
                return {"ok": False, "error": f"壓縮檔含有不安全的路徑「{name}」（企圖寫到目的地外），已拒絕整個解壓縮"}
            if not (target == root or target.startswith(root + os.sep)):
                return {"ok": False, "error": "路徑超出工作區範圍"}
            if info.flag_bits & 0x1:
                return {"ok": False, "error": "壓縮檔有密碼保護，無法解壓縮"}
            is_dir = info.is_dir()
            if not is_dir:
                total += info.file_size
                if total > ZIP_MAX_BYTES:
                    return {"ok": False, "error": f"解壓後總大小超過上限 {ZIP_MAX_BYTES // 1024 // 1024}MB（KITE_ZIP_MAX_MB）"}
            plan.append((info, target, is_dir))
        conflicts = [t for _, t, d in plan if not d and os.path.lexists(t)]
        if conflicts and not overwrite:
            return {"ok": False, "error": f"目的地已有 {len(conflicts)} 個同名檔案（例如 {_disp(ctx, ws, conflicts[0])}），"
                                          "要覆蓋請設 overwrite=true，或換個 destination"}
        written, count = 0, 0
        for info, target, is_dir in plan:
            ctx.cancel.raise_if()
            if is_dir:
                if os.path.exists(target) and not os.path.isdir(target):
                    return {"ok": False, "error": f"資料夾與既有檔案同名：{_disp(ctx, ws, target)}"}
                os.makedirs(target, exist_ok=True)
                continue
            if os.path.isdir(target):
                return {"ok": False, "error": f"檔案與既有資料夾同名：{_disp(ctx, ws, target)}"}
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.islink(target):
                os.remove(target)
            tmp = os.path.join(os.path.dirname(target), f".kite_save_{os.urandom(4).hex()}")
            try:
                with z.open(info) as fi, open(tmp, "wb") as fo:
                    while True:
                        chunk = fi.read(1024 * 256)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > ZIP_MAX_BYTES:    # 標頭謊報大小的壓縮炸彈
                            raise ValueError(f"解壓後總大小超過上限 {ZIP_MAX_BYTES // 1024 // 1024}MB（KITE_ZIP_MAX_MB）")
                        fo.write(chunk)
                os.replace(tmp, target)
                count += 1
            except (ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                return {"ok": False, "error": f"解壓縮中止：{exc}", "extracted_files": count}
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
    rel = _rel(ws, dest)
    out = {"ok": True, "path": _disp(ctx, ws, dest), "ws_path": rel, "files": count, "bytes": written,
           "sample": [_disp(ctx, ws, t) for _, t, d in plan if not d][:20]}
    if skipped:
        out["skipped_symlinks"] = skipped[:20]
    return out


# ---------------------------------------------------------------- 文件（純文字擷取，只用標準函式庫）

DOC_EXTS = {"docx", "xlsx", "pptx", "pdf", "odt", "ods", "odp"}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_ZIP_XML_MAX = 30 * 1024 * 1024   # 解壓後單一 XML 上限（防壓縮炸彈）


def _zip_xml(z, name):
    import xml.etree.ElementTree as ET
    info = z.getinfo(name)
    if info.file_size > _ZIP_XML_MAX:
        raise ValueError(f"{name} 解壓後過大")
    return ET.fromstring(z.read(name))


def _docx_text(z) -> str:
    root = _zip_xml(z, "word/document.xml")
    out = []
    for p in root.iter(_W + "p"):
        parts = []
        for el in p.iter():
            if el.tag == _W + "t" and el.text:
                parts.append(el.text)
            elif el.tag == _W + "tab":
                parts.append("\t")
            elif el.tag in (_W + "br", _W + "cr"):
                parts.append("\n")
        out.append("".join(parts))
    return "\n".join(out)


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return max(n - 1, 0)


def _xlsx_text(z, max_rows: int = 2000) -> str:
    import xml.etree.ElementTree as ET  # noqa: F401
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in _zip_xml(z, "xl/sharedStrings.xml").iter(_S_NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(_S_NS + "t")))
    names = {}
    try:
        wb = _zip_xml(z, "xl/workbook.xml")
        rels = _zip_xml(z, "xl/_rels/workbook.xml.rels")
        rmap = {r.get("Id"): r.get("Target") for r in rels}
        rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        for sh in wb.iter(_S_NS + "sheet"):
            t = rmap.get(sh.get(rid), "")
            t = t.lstrip("/")
            names["xl/" + t if not t.startswith("xl/") else t] = sh.get("name")
    except (KeyError, Exception):  # noqa: BLE001
        pass
    sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    sheets.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
    out = []
    for sn in sheets:
        out.append(f"## 工作表：{names.get(sn, os.path.basename(sn))}")
        rows = 0
        for row in _zip_xml(z, sn).iter(_S_NS + "row"):
            cells = {}
            for c in row.iter(_S_NS + "c"):
                t = c.get("t")
                v = c.find(_S_NS + "v")
                if t == "s" and v is not None and v.text is not None:
                    try:
                        val = shared[int(v.text)]
                    except (ValueError, IndexError):
                        val = ""
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(_S_NS + "t"))
                else:
                    val = v.text if v is not None and v.text is not None else ""
                cells[_col_index(c.get("r") or "A")] = val.replace("\t", " ").replace("\n", " ")
            if cells:
                out.append("\t".join(cells.get(i, "") for i in range(max(cells) + 1)))
            rows += 1
            if rows >= max_rows:
                out.append(f"…（只顯示前 {max_rows} 列）")
                break
    return "\n".join(out)


def _pptx_text(z) -> str:
    slides = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
    slides.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
    out = []
    for i, sn in enumerate(slides, 1):
        out.append(f"## 投影片 {i}")
        for p in _zip_xml(z, sn).iter(_A + "p"):
            t = "".join(x.text or "" for x in p.iter(_A + "t"))
            if t.strip():
                out.append(t)
    return "\n".join(out)


def _odf_text(z) -> str:
    root = _zip_xml(z, "content.xml")
    tns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    out = []
    for el in root.iter():
        if el.tag in (tns + "p", tns + "h"):
            out.append("".join(el.itertext()))
    return "\n".join(out)


def _pdf_text(data: bytes) -> str:
    """PDF 文字：有安裝 pypdf 就用它，否則嘗試系統的 pdftotext；都沒有就回報不支援。"""
    try:
        import io
        import pypdf  # type: ignore
    except ImportError:
        pypdf = None
    if pypdf is not None:
        try:
            r = pypdf.PdfReader(io.BytesIO(data))
            if r.is_encrypted:
                try:
                    r.decrypt("")
                except Exception:
                    raise ValueError("PDF 有密碼保護，無法讀取")
            text = "\n\n".join(f"## 第 {i} 頁\n" + (pg.extract_text() or "") for i, pg in enumerate(r.pages, 1))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"PDF 損毀或格式不支援：{type(exc).__name__}")
        if not re.sub(r"## 第 \d+ 頁|\s", "", text):
            return text + "\n\n（這份 PDF 沒有可擷取的文字，可能是掃描圖片）"
        return text
    exe = shutil.which("pdftotext")
    if exe:
        p = subprocess.run([exe, "-layout", "-", "-"], input=data, capture_output=True, timeout=60)
        if p.returncode == 0:
            return p.stdout.decode("utf-8", "replace")
    raise ValueError("伺服器沒有 PDF 文字擷取元件（pypdf 或 pdftotext），無法讀取 PDF 內容")


def extract_document_text(data: bytes, ext: str) -> str:
    import io
    import zipfile
    ext = ext.lower()
    if ext == "pdf":
        return _pdf_text(data)
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("檔案損毀或不是 Office 文件（舊版 .doc / .xls / .ppt 不支援，請另存為新格式）")
    with z:
        try:
            if ext == "docx":
                return _docx_text(z)
            if ext == "xlsx":
                return _xlsx_text(z)
            if ext == "pptx":
                return _pptx_text(z)
            if ext in ("odt", "ods", "odp"):
                return _odf_text(z)
        except KeyError as exc:
            raise ValueError(f"文件結構不完整：{exc}")
    raise ValueError(f"不支援的格式：.{ext}（支援 {', '.join(sorted(DOC_EXTS))}）")


def read_document(ctx: ToolContext, path: str, max_chars: int = 20000, start_char: int = 0) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if not os.path.isfile(full):
        if os.path.isdir(full):
            return {"ok": False, "error": f"{path} 是資料夾，不是檔案（可用 list_files 查看內容）"}
        return not_found(ctx, ws, path, full)
    ext = _ext_of(full)
    if ext not in DOC_EXTS:
        return {"ok": False, "error": f"read_document 只支援 {', '.join(sorted(DOC_EXTS))}；一般文字檔請用 read_file"}
    size = os.path.getsize(full)
    if size > DOWNLOAD_MAX_BYTES:
        return {"ok": False, "error": f"檔案過大（{size} bytes）"}
    with open(full, "rb") as f:
        data = f.read()
    try:
        text = extract_document_text(data, ext)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
            **_page_text(text, max_chars, start_char)}


def _page_text(text: str, max_chars, start_char) -> dict:
    max_chars = max(500, min(int(max_chars or 20000), 100000))
    start = max(0, int(start_char or 0))
    chunk = text[start:start + max_chars]
    out = {"total_chars": len(text), "start_char": start, "content": chunk}
    if start + len(chunk) < len(text):
        out["truncated"] = True
        out["next_start_char"] = start + len(chunk)
    return out


def download_file(ctx: ToolContext, url: str, path: str = "", overwrite: bool = False) -> dict:
    """下載網址到工作區（預設存到目前對話資料夾）。每次重新導向都做 SSRF 檢查，超過上限即中止。"""
    from urllib.parse import unquote, urlparse
    ws = _ws(ctx)
    name = os.path.basename(unquote(urlparse(str(url or "")).path).replace("\\", "/"))
    name = clean_folder_name(name, "download", 120) if name not in (".", "..") else "download"
    target = path or name
    full = _p(ctx, ws, target)
    if os.path.isdir(full):
        full = safe_path(ws, _rel(ws, os.path.join(full, name)))
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "請指定檔名"}
    if is_root_file_target(ws, full):
        return root_file_error(ctx, full)
    if os.path.exists(full) and not overwrite:
        return {"ok": False, "error": f"檔案已存在：{_disp(ctx, ws, full)}，要覆蓋請設 overwrite=true"}
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = os.path.join(os.path.dirname(full), f".kite_save_{os.urandom(4).hex()}")
    state = {"n": 0, "over": False}
    fh = open(tmp, "wb")

    def sink(chunk: bytes) -> bool:
        state["n"] += len(chunk)
        if state["n"] > DOWNLOAD_MAX_BYTES:
            state["over"] = True
            return False
        fh.write(chunk)
        return True
    try:
        try:
            r, _, final = _guarded_request("GET", url, ctx, sink=sink, timeout=120.0)
        finally:
            fh.close()
        if state["over"]:
            return {"ok": False, "error": f"檔案超過下載上限 {DOWNLOAD_MAX_BYTES // 1024 // 1024}MB，已中止"}
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}，未儲存"}
        os.replace(tmp, full)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"網址被封鎖：{exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"下載失敗：{exc}"}
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "size": state["n"],
            "url": final, "content_type": r.headers.get("content-type", ""),
            "download_url": ctx.file_url(rel)}


# ---------------------------------------------------------------- 程式執行

_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|"
                         r"DATABASE_URL|AUTH|CREDENTIAL|PRIVATE)", re.I)


def _child_env(ws: str) -> dict:
    """子行程環境：移除所有看起來像密鑰的變數（Turso token、KITE_PASSWORD…）。"""
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env["HOME"] = ws
    env["PWD"] = ws
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _Capture:
    """讀取子行程輸出，只保留頭尾，避免吃光記憶體。"""

    def __init__(self, stream, limit: int):
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0
        self.limit = limit
        self.t = threading.Thread(target=self._run, args=(stream,), daemon=True)
        self.t.start()

    def _run(self, stream):
        half = self.limit // 2
        try:
            for chunk in iter(lambda: stream.read(8192), b""):
                self.total += len(chunk)
                if len(self.head) < half:
                    take = half - len(self.head)
                    self.head.extend(chunk[:take])
                    chunk = chunk[take:]
                if chunk:
                    self.tail.extend(chunk)
                    if len(self.tail) > half:
                        del self.tail[: len(self.tail) - half]
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        self.t.join(5)
        h = self.head.decode("utf-8", "replace")
        if self.total <= len(self.head) + len(self.tail):
            return h + self.tail.decode("utf-8", "replace")
        skipped = self.total - len(self.head) - len(self.tail)
        return h + f"\n…（中間省略 {skipped} bytes）…\n" + self.tail.decode("utf-8", "replace")


def _kill_tree(p: subprocess.Popen):
    try:
        if hasattr(os, "killpg"):
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            p.kill()
        except OSError:
            pass


def _run_process(ctx: ToolContext, cmd, shell: bool, timeout=None) -> dict:
    ws = _ws(ctx)
    ctx.cancel.raise_if()
    limit = MAX_RESULT_CHARS
    kw = {"start_new_session": True} if os.name == "posix" else {}
    started = time.time()
    cwd = _cwd_abs(ctx, ws)
    env = _child_env(ws)
    env["PWD"] = cwd
    env["KITE_WORKSPACE"] = os.path.realpath(ws)
    p = subprocess.Popen(cmd, shell=shell, cwd=cwd, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=env, **kw)
    hid = ctx.cancel.register(lambda: _kill_tree(p))
    out, err = _Capture(p.stdout, int(limit * 0.7)), _Capture(p.stderr, int(limit * 0.25))
    timed_out = False
    try:
        t = float(timeout) if timeout else None
        try:
            p.wait(timeout=t)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(p)
            p.wait()
    finally:
        ctx.cancel.unregister(hid)
    res = {"ok": p.returncode == 0 and not timed_out, "exit_code": p.returncode,
           "stdout": out.text(), "stderr": err.text(),
           "duration_sec": round(time.time() - started, 2)}
    if timed_out:
        res["error"] = f"超過 {timeout} 秒，已終止"
    if ctx.cancel.is_set():
        res["error"] = "已被使用者停止"
        res["cancelled"] = True
    return res


_CMD_NOT_FOUND = re.compile(r"(?:^|\n)(?:[^\n]*?: )?(?:line \d+: )?([\w.+-]+): (?:command )?not found", re.I)
_ARCHIVE_CMDS = {"zip", "unzip", "7z", "7za", "rar", "unrar"}


def _explain_failure(ctx: ToolContext, res: dict, kind: str) -> dict:
    """程式結束碼非 0 時補上清楚的 error：區分「找不到指令」與「找不到檔案」，避免被誤讀。"""
    if res.get("ok") or res.get("error"):
        return res
    code = res.get("exit_code")
    err = res.get("stderr") or ""
    msg = f"{kind}執行失敗（exit code {code}），詳細原因見 stderr。"
    m = _CMD_NOT_FOUND.search(err)
    if code == 127 and m:
        name = m.group(1)
        msg = f"找不到指令「{name}」（這個執行環境沒有安裝它，不是檔案不存在）。"
        if name in _ARCHIVE_CMDS:
            msg += "打包請改用內建工具 zip_files，解壓縮請用 unzip_file。"
        else:
            msg += "可改用 run_python 或其他內建工具完成。"
        res["missing_command"] = name
    elif "No such file or directory" in err or "FileNotFoundError" in err:
        where = f"/{ctx.cwd}" if ctx.cwd else "工作區根目錄"
        msg += (f"stderr 提到找不到檔案：工作目錄是 {where}，相對路徑以它為準；"
                "工作區根目錄的路徑可用 $KITE_WORKSPACE/… 取得（例如 \"$KITE_WORKSPACE/專案/xxx\"）。")
    res["error"] = msg
    return res


def run_shell(ctx: ToolContext, command: str, timeout: float | None = None,
              run_in_background: bool = False, description: str = "") -> dict:
    if not (command or "").strip():
        return {"ok": False, "error": "command 不能為空"}
    if run_in_background is True or str(run_in_background).lower() == "true":
        return _bg_start(ctx, command, timeout)
    if os.name == "posix":
        res = _run_process(ctx, ["/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh",
                                 "-c", command], shell=False, timeout=timeout)
    else:
        res = _run_process(ctx, command, shell=True, timeout=timeout)
    return _explain_failure(ctx, res, "指令")


def run_python(ctx: ToolContext, code: str, timeout: float | None = None) -> dict:
    ws = _ws(ctx)
    tmpdir = os.path.join(ws, ".kite_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    fn = os.path.join(tmpdir, f"run_{os.urandom(6).hex()}.py")
    with open(fn, "w", encoding="utf-8") as f:
        f.write(code or "")
    try:
        return _explain_failure(ctx, _run_process(ctx, [sys.executable, fn], shell=False,
                                                  timeout=timeout), "Python 程式")
    finally:
        try:
            os.remove(fn)
        except OSError:
            pass


# ---------------------------------------------------------------- 背景 shell（Claude Code 的 run_in_background / BashOutput / KillShell）

BG_MAX_SHELLS = _env_int("KITE_BG_SHELLS", 8)            # 每次頂層執行同時執行中的背景 shell 上限
BG_MAX_OUTPUT = _env_int("KITE_BG_OUTPUT_CHARS", 1_000_000)   # 每個 shell 每個串流保留的字元上限
BG_RETAIN_SEC = _env_int("KITE_BG_RETAIN_SEC", 600)       # 結束後保留紀錄多久（秒）


class _BgStream:
    """背景行程的一個輸出串流：持續讀取，保留最後 BG_MAX_OUTPUT 字元，並記住已讀到哪裡。"""

    def __init__(self, stream, lock: threading.Lock):
        self.lock = lock
        self.buf = ""
        self.base = 0        # buf[0] 在整個輸出中的位置（前面被丟掉的字元數）
        self.read_pos = 0    # 已回傳給模型的位置（絕對位置）
        self.t = threading.Thread(target=self._run, args=(stream,), daemon=True)
        self.t.start()

    def _run(self, stream):
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            for chunk in iter(lambda: stream.read1(65536) if hasattr(stream, "read1") else stream.read(8192), b""):
                self._add(dec.decode(chunk))
            self._add(dec.decode(b"", final=True))
        except (OSError, ValueError):
            pass

    def _add(self, text: str):
        if not text:
            return
        with self.lock:
            self.buf += text
            over = len(self.buf) - BG_MAX_OUTPUT
            if over > 0:
                self.buf = self.buf[over:]
                self.base += over

    def take(self) -> tuple[str, int]:
        """回傳 (自上次讀取後的新輸出, 因超出上限而遺失的字元數)。"""
        with self.lock:
            end = self.base + len(self.buf)
            lost = max(0, self.base - self.read_pos)
            start = max(self.read_pos, self.base)
            text = self.buf[start - self.base:]
            self.read_pos = end
            return text, lost


class _BgShell:
    def __init__(self, sid, owner, workspace, command, proc, timeout):
        self.id, self.owner, self.workspace, self.command = sid, owner, workspace, command
        self.proc = proc
        self.lock = threading.Lock()
        self.out = _BgStream(proc.stdout, self.lock)
        self.err = _BgStream(proc.stderr, self.lock)
        self.started = time.time()
        self.ended: float | None = None
        self.killed = False
        self.timed_out = False
        self.timer = None
        if timeout:
            self.timer = threading.Timer(float(timeout), self._timeout)
            self.timer.daemon = True
            self.timer.start()

    def _timeout(self):
        if self.poll() is None:
            self.timed_out = True
            self.kill()

    def poll(self):
        code = self.proc.poll()
        if code is not None and self.ended is None:
            self.ended = time.time()
            if self.timer:
                self.timer.cancel()
        return code

    def kill(self):
        if self.proc.poll() is None:
            self.killed = True
            _kill_tree(self.proc)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self.poll()


_BG: dict[str, _BgShell] = {}
_BG_LOCK = threading.Lock()


def _bg_purge():
    """移除結束超過 BG_RETAIN_SEC 秒的背景 shell 紀錄。呼叫時需持有 _BG_LOCK。"""
    now = time.time()
    for sid, sh in list(_BG.items()):
        sh.poll()
        if sh.ended is not None and now - sh.ended > BG_RETAIN_SEC:
            _BG.pop(sid, None)


def _bg_owner(ctx: ToolContext, ws: str) -> str:
    return ctx.bg_owner or ("ws:" + os.path.realpath(ws))


def _bg_get(ctx: ToolContext, shell_id: str) -> _BgShell | None:
    ws = _ws(ctx)
    with _BG_LOCK:
        _bg_purge()
        sh = _BG.get(str(shell_id or "").strip())
    if sh is None or sh.owner != _bg_owner(ctx, ws):
        return None
    return sh


def _bg_start(ctx: ToolContext, command: str, timeout=None) -> dict:
    ws = _ws(ctx)
    ctx.cancel.raise_if()
    owner = _bg_owner(ctx, ws)
    with _BG_LOCK:
        _bg_purge()
        running = [s for s in _BG.values() if s.owner == owner and s.poll() is None]
        if len(running) >= BG_MAX_SHELLS:
            return {"ok": False, "error": f"Too many background shells are running ({len(running)}/{BG_MAX_SHELLS}). "
                                          "Stop one with kill_shell first, or wait for one to finish.",
                    "running": [s.id for s in running]}
    cwd = _cwd_abs(ctx, ws)
    env = _child_env(ws)
    env["PWD"] = cwd
    env["KITE_WORKSPACE"] = os.path.realpath(ws)
    kw = {"start_new_session": True} if os.name == "posix" else {}
    if os.name == "posix":
        cmd, shell = ["/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh", "-c", command], False
    else:
        cmd, shell = command, True
    p = subprocess.Popen(cmd, shell=shell, cwd=cwd, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **kw)
    sid = "bash_" + os.urandom(4).hex()
    sh = _BgShell(sid, owner, os.path.realpath(ws), command, p, timeout)
    with _BG_LOCK:
        _BG[sid] = sh
    return {"ok": True, "shell_id": sid, "status": "running", "pid": p.pid,
            "message": "Started in the background. Use shell_output(shell_id) to read its output and "
                       "kill_shell(shell_id) to stop it. Background shells are stopped when this run ends."}


def shell_output(ctx: ToolContext, shell_id: str, filter: str = "") -> dict:
    """背景 shell 自上次讀取後的新輸出與狀態。filter：只回傳符合正規表示式的行（其餘行會被丟棄）。"""
    sh = _bg_get(ctx, shell_id)
    if sh is None:
        return {"ok": False, "error": f"No background shell with id {shell_id!r} (it may have been cleaned up)."}
    rx = None
    if filter:
        try:
            rx = re.compile(filter)
        except re.error as exc:
            return {"ok": False, "error": f"Invalid filter regex: {exc}"}
    code = sh.poll()
    if code is not None:
        # 行程結束後讓讀取執行緒把剩下的輸出讀完
        sh.out.t.join(2)
        sh.err.t.join(2)
    out, lost_o = sh.out.take()
    err, lost_e = sh.err.take()
    if rx is not None:
        out = "\n".join(ln for ln in out.splitlines() if rx.search(ln))
        err = "\n".join(ln for ln in err.splitlines() if rx.search(ln))
    res = {"ok": True, "shell_id": sh.id, "command": sh.command,
           "status": "running" if code is None else ("killed" if sh.killed else "exited"),
           "exit_code": code, "stdout": out, "stderr": err,
           "elapsed_sec": round((sh.ended or time.time()) - sh.started, 2)}
    limit = int(MAX_RESULT_CHARS * 0.8)
    for key, share in (("stdout", 0.7), ("stderr", 0.25)):
        n = int(limit * share)
        if len(res[key]) > n:
            res[key] = f"…(earlier {len(res[key]) - n} chars of new output omitted)…\n" + res[key][-n:]
    if lost_o or lost_e:
        res["dropped_chars"] = lost_o + lost_e
    if sh.timed_out:
        res["error"] = "Stopped because it exceeded its timeout"
    return res


def kill_shell(ctx: ToolContext, shell_id: str) -> dict:
    sh = _bg_get(ctx, shell_id)
    if sh is None:
        return {"ok": False, "error": f"No background shell with id {shell_id!r} (it may have been cleaned up)."}
    was_running = sh.poll() is None
    sh.kill()
    return {"ok": True, "shell_id": sh.id, "killed": was_running,
            "status": "killed" if was_running else "exited", "exit_code": sh.proc.returncode}


def list_background_shells(owner: str = "") -> list[dict]:
    with _BG_LOCK:
        _bg_purge()
        items = [s for s in _BG.values() if not owner or s.owner == owner]
    return [{"shell_id": s.id, "command": s.command, "running": s.poll() is None,
             "exit_code": s.proc.returncode} for s in items]


def cleanup_background_shells(owner: str) -> int:
    """執行結束時呼叫：停止該擁有者仍在執行的背景 shell（紀錄保留 BG_RETAIN_SEC 秒）。回傳停止的數量。"""
    if not owner:
        return 0
    with _BG_LOCK:
        items = [s for s in _BG.values() if s.owner == owner]
    n = 0
    for s in items:
        if s.poll() is None:
            s.kill()
            n += 1
    with _BG_LOCK:
        _bg_purge()
    return n


@atexit.register
def _bg_kill_all():
    for s in list(_BG.values()):
        try:
            s.kill()
        except Exception:  # noqa: BLE001
            pass


def exit_plan_mode(ctx: ToolContext, plan: str = "") -> dict:
    """Plan 模式：提出實作計畫（agent 迴圈收到成功結果後送出 plan 事件並結束本次執行）。"""
    plan = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
    if not plan.strip():
        return {"ok": False, "error": "plan must not be empty: pass the full implementation plan as markdown."}
    return {"ok": True, "plan_presented": True,
            "message": "The plan was presented to the user. Stop and wait for the user's approval."}


# ---------------------------------------------------------------- 待辦 / 記憶 / skill / 子代理

TODO_STATUSES = ("pending", "in_progress", "completed")


def normalize_todos(todos) -> list[dict]:
    if isinstance(todos, str):
        try:
            todos = json.loads(todos)
        except json.JSONDecodeError:
            todos = [{"content": t.strip()} for t in todos.splitlines() if t.strip()]
    out = []
    for i, t in enumerate(todos or []):
        if isinstance(t, str):
            t = {"content": t}
        if not isinstance(t, dict):
            continue
        content = str(t.get("content") or t.get("task") or t.get("title") or "").strip()
        if not content:
            continue
        st = str(t.get("status") or "pending").strip().lower()
        if st in ("done", "complete"):
            st = "completed"
        if st in ("doing", "in-progress", "active"):
            st = "in_progress"
        out.append({"id": str(t.get("id") or i + 1), "content": content[:500],
                    "status": st if st in TODO_STATUSES else "pending"})
    return out[:100]


def todo_write(ctx: ToolContext, todos) -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "待辦清單不可用"}
    items = normalize_todos(todos)
    ctx.store.set_todos(items)
    done = sum(1 for t in items if t["status"] == "completed")
    return {"ok": True, "todos": items, "summary": f"{done}/{len(items)} 已完成"}


def _tokens(text: str) -> set[str]:
    text = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9_]{2,}", text))
    cjk = re.findall(r"[\u3400-\u9fff\uf900-\ufaff]", text)
    toks.update(cjk)
    toks.update(a + b for a, b in zip(cjk, cjk[1:]))
    return toks


def search_memories(memories: list[dict], query: str, limit: int = 10) -> list[dict]:
    q = _tokens(query)
    scored = []
    for m in memories:
        hay = _tokens((m.get("content") or "") + " " + (m.get("tags") or ""))
        score = len(q & hay)
        if query and query.lower() in (m.get("content") or "").lower():
            score += 5
        if score > 0 or not query:
            scored.append((score, m.get("created_at") or "", m))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [m for _, _, m in scored[:limit]]


def memory_save(ctx: ToolContext, content: str, tags: str = "") -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "長期記憶不可用"}
    content = (content or "").strip()
    if not content:
        return {"ok": False, "error": "content 不能為空"}
    if isinstance(tags, list):
        tags = ",".join(map(str, tags))
    m = ctx.store.save_memory(content[:4000], (tags or "")[:200])
    return {"ok": True, "memory": m}


def memory_search(ctx: ToolContext, query: str = "", limit: int = 10) -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "長期記憶不可用"}
    limit = max(1, min(int(limit or 10), 50))
    hits = search_memories(ctx.store.list_memories(), query, limit)
    return {"ok": True, "query": query, "results": hits, "count": len(hits)}


def memory_delete(ctx: ToolContext, id: str) -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "長期記憶不可用"}
    ok = ctx.store.delete_memory(str(id))
    return {"ok": ok, "deleted": str(id)} if ok else {"ok": False, "error": f"找不到記憶 {id}"}


def load_skill(ctx: ToolContext, name: str, file: str = "") -> dict:
    sk = ctx.skills.get(name)
    if sk is None:
        low = {k.lower(): v for k, v in ctx.skills.items()}
        sk = low.get((name or "").lower())
    if sk is None:
        return {"ok": False, "error": f"找不到 skill：{name}",
                "available": sorted(ctx.skills)[:100]}
    files = sk.get("files") or {}
    if file:
        if file not in files:
            return {"ok": False, "error": f"skill {sk['name']} 沒有檔案 {file}",
                    "files": sorted(files)}
        return {"ok": True, "name": sk["name"], "file": file, "content": files[file]}
    return {"ok": True, "name": sk["name"], "description": sk.get("description", ""),
            "instructions": sk.get("body", ""), "files": sorted(files)}


def spawn_subagent(ctx: ToolContext, task: str, agent: str = "") -> dict:
    if ctx.spawn is None:
        return {"ok": False, "error": "子代理不可用"}
    if not (task or "").strip():
        return {"ok": False, "error": "task 不能為空"}
    return ctx.spawn(agent or "", task, ctx.call_id)


# ---------------------------------------------------------------- 協作主控臺（hub.py）

def _hub_call(fn_name):
    def impl(ctx, **kw):
        import hub as hub_mod      # 延遲匯入：hub.py 會匯入本模組
        try:
            return getattr(hub_mod, fn_name)(ctx, **kw)
        except hub_mod.HubError as exc:
            return {"ok": False, "error": str(exc)}
    return impl


# ---------------------------------------------------------------- 註冊表

def _fn(name, desc, props, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": required or []}}}


_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}

# group：web / calc / file / exec / plan / memory / skill / agent
CATALOG: list[dict] = [
    {"group": "web", "dangerous": False, "impl": lambda ctx, **kw: search_web(**kw),
     "spec": _fn("search_web", "Search the web with DuckDuckGo; returns titles, URLs and snippets. Use it when you need current information or need to verify facts.",
                 {"query": {**_S, "description": "Search query"},
                  "max_results": {**_I, "description": "Number of results, 1-10 (default 5)"}}, ["query"])},
    {"group": "web", "dangerous": False, "impl": web_fetch,
     "spec": _fn("web_fetch", "Fetch a web page and convert it to readable plain text (tags, navigation and footers removed; text is extracted from PDFs). "
                 "If the content is too long, next_start_char is returned; pass it as start_char to read the next part. Private network addresses are blocked.",
                 {"url": {**_S, "description": "http(s) URL"},
                  "max_chars": {**_I, "description": "Maximum characters to return (default 20000)"},
                  "start_char": {**_I, "description": "Character offset to start from (for reading long pages in parts), default 0"},
                  "include_links": {**_B, "description": "Whether to include the list of links on the page (as absolute URLs)"}}, ["url"])},
    {"group": "web", "dangerous": False, "impl": http_request,
     "spec": _fn("http_request", "Send an arbitrary HTTP request (for calling public APIs). Private network addresses are blocked.",
                 {"url": _S, "method": {**_S, "description": "GET/POST/PUT/PATCH/DELETE/HEAD"},
                  "headers": {"type": "object", "description": "Request headers"},
                  "body": {**_S, "description": "Raw request body"},
                  "json_body": {"description": "JSON request body (use either this or body)"},
                  "max_chars": _I}, ["url"])},
    {"group": "calc", "dangerous": False, "impl": lambda ctx, **kw: calculator(**kw),
     "spec": _fn("calculator", "Evaluate a math expression exactly (+ - * / // % **, parentheses, sqrt/sin/cos/log/log10/exp/abs/round/pi/e).",
                 {"expression": {**_S, "description": "Expression, e.g. (2+3)*12.5"}}, ["expression"])},
    {"group": "file", "dangerous": False, "impl": list_files,
     "spec": _fn("list_files", "List files and their sizes in a folder. Relative paths are resolved against the current conversation folder; a leading / means the workspace root.",
                 {"path": {**_S, "description": "Path, default '.' (the current conversation folder); '/' = workspace root"}})},
    {"group": "file", "dangerous": False, "impl": read_file,
     "spec": _fn("read_file", "Read a text file in the workspace (supports paging with start_line / max_lines, up to 3000 lines per call). "
                 "content is in `cat -n` format: each line is the right-aligned line number, a tab, then the line exactly as in the file. "
                 "The number prefix is NOT part of the file. Read a file before editing it.",
                 {"path": _S, "start_line": {**_I, "description": "1-based line to start from (default 1)"},
                  "max_lines": {**_I, "description": "Maximum lines to return (default 400)"}}, ["path"])},
    {"group": "file", "dangerous": True, "impl": write_file,
     "spec": _fn("write_file", "Write a file (overwrite or append; folders are created automatically) and return a download link. Files cannot be placed directly in the workspace root.",
                 {"path": _S, "content": _S, "append": {**_B, "description": "true = append to the end"}},
                 ["path", "content"])},
    {"group": "file", "dangerous": True, "impl": edit_file,
     "spec": _fn("edit_file", "Edit a file by exact string replacement: old_string must match the file content exactly (including whitespace and indentation) "
                 "and be unique (or set replace_all). Never include the line-number prefix from read_file output (number + tab) in old_string or new_string. "
                 "Prefer editing existing files over rewriting them with write_file.",
                 {"path": _S, "old_string": _S, "new_string": _S, "replace_all": _B},
                 ["path", "old_string", "new_string"])},
    {"group": "file", "dangerous": True, "impl": multi_edit,
     "spec": _fn("multi_edit", "Apply several exact string replacements to one file at once (applied in order; if any one fails, the file is left unchanged). "
                 "Same rules as edit_file: match the raw file text, never the read_file line-number prefix.",
                 {"path": _S, "edits": {"type": "array", "items": {"type": "object", "properties": {
                     "old_string": _S, "new_string": _S, "replace_all": _B},
                     "required": ["old_string", "new_string"]}}}, ["path", "edits"])},
    {"group": "file", "dangerous": True, "impl": insert_lines,
     "spec": _fn("insert_lines", "Insert text before line `line` of a text file (line=0 = append at the end). Use read_file to see line numbers first.",
                 {"path": _S, "line": {**_I, "description": "Insert before this line; 0 = end of file"},
                  "text": {**_S, "description": "Text to insert (may span multiple lines)"}}, ["path", "line", "text"])},
    {"group": "file", "dangerous": True, "impl": delete_file,
     "spec": _fn("delete_file", "Delete a file or folder in the workspace (folders require recursive=true).",
                 {"path": _S, "recursive": _B}, ["path"])},
    {"group": "file", "dangerous": True, "impl": move_file,
     "spec": _fn("move_file", "Move or rename a file or folder in the workspace.",
                 {"source": _S, "destination": _S, "overwrite": _B}, ["source", "destination"])},
    {"group": "file", "dangerous": True, "impl": copy_file,
     "spec": _fn("copy_file", "Copy a file or an entire folder. If the destination is an existing folder, the source is copied into it.",
                 {"source": _S, "destination": _S, "overwrite": _B}, ["source", "destination"])},
    {"group": "file", "dangerous": True, "impl": make_dir,
     "spec": _fn("make_dir", "Create a folder (including parent folders). Projects shared across conversations go in /專案/<name> (the projects folder).",
                 {"path": _S}, ["path"])},
    {"group": "file", "dangerous": False, "impl": file_info,
     "spec": _fn("file_info", "Show file or folder info: size, modified time, MIME type, line count, SHA-256; for folders, the file count and total size.",
                 {"path": _S}, ["path"])},
    {"group": "file", "dangerous": False, "impl": read_document,
     "spec": _fn("read_document", "Extract plain text from documents: .docx / .xlsx (every sheet, tab-separated) / .pptx / .odt / .ods / .odp, "
                 "and .pdf (requires pypdf or pdftotext on the server). Read long documents in parts with start_char.",
                 {"path": _S, "max_chars": _I, "start_char": _I}, ["path"])},
    {"group": "file", "dangerous": True, "impl": download_file,
     "spec": _fn("download_file", "Download a file from a URL into the workspace (saved to the current conversation folder by default, named after the URL). "
                 "Size-limited (KITE_DOWNLOAD_MAX_MB, default 50MB); private network addresses are blocked.",
                 {"url": {**_S, "description": "http(s) URL"},
                  "path": {**_S, "description": "Optional: destination path or folder"},
                  "overwrite": _B}, ["url"])},
    {"group": "file", "dangerous": True, "impl": zip_files,
     "spec": _fn("zip_files", "Pack files or folders into a .zip (pure Python, no shell zip command needed; keeps folder structure and non-ASCII file names). "
                 "Use this to pack, compress or export a whole project instead of zip in run_shell. "
                 "Output goes to the current conversation folder by default; returns a download link. Path rules are the same as other file tools (leading / = workspace root, e.g. /專案/<name>).",
                 {"paths": {"type": "array", "items": _S,
                            "description": "Paths of files / folders to pack, e.g. [\"/專案/website\"]"},
                  "output": {**_S, "description": "Optional: output .zip path; default = current conversation folder/<name>.zip"},
                  "overwrite": _B}, ["paths"])},
    {"group": "file", "dangerous": True, "impl": unzip_file,
     "spec": _fn("unzip_file", "Extract a .zip into a folder (default = a folder with the same name next to the archive). Paths that try to escape the destination are blocked, and there are size / file-count limits.",
                 {"path": {**_S, "description": "Path of the .zip file"},
                  "destination": {**_S, "description": "Optional: folder to extract into"},
                  "overwrite": _B}, ["path"])},
    {"group": "file", "dangerous": False, "impl": glob_files,
     "spec": _fn("glob_files", "Find files by wildcard pattern, e.g. **/*.py, *.md.",
                 {"pattern": _S, "path": _S, "max_results": _I}, ["pattern"])},
    {"group": "file", "dangerous": False, "impl": grep_files,
     "spec": _fn("grep_files", "Search file contents in the workspace with a regular expression; returns file names and line numbers.",
                 {"pattern": _S, "path": _S, "glob": {**_S, "description": "Only search matching file names, e.g. *.py"},
                  "ignore_case": _B, "max_results": _I}, ["pattern"])},
    {"group": "exec", "dangerous": True, "impl": run_shell,
     "spec": _fn("run_shell", "Run a shell command (bash; working directory = current conversation folder, $KITE_WORKSPACE = workspace root); "
                 "returns stdout / stderr / exit code. No timeout by default. "
                 "Set run_in_background=true for long-running processes (dev servers, watchers, long builds): it returns a shell_id immediately; "
                 "read its output with shell_output and stop it with kill_shell. Background shells are stopped when the run ends.",
                 {"command": _S, "timeout": {"type": "number", "description": "Optional: seconds; no time limit if omitted"},
                  "run_in_background": {**_B, "description": "Optional: start the command in the background and return a shell_id immediately"},
                  "description": {**_S, "description": "Optional: a short description of what the command does"}},
                 ["command"])},
    {"group": "exec", "dangerous": False, "impl": shell_output,
     "spec": _fn("shell_output", "Read new stdout / stderr from a background shell (started with run_shell run_in_background=true) since the last read, "
                 "plus its status (running / exited / killed) and exit code.",
                 {"shell_id": _S, "filter": {**_S, "description": "Optional: regular expression; only matching lines are returned (non-matching new lines are discarded)"}},
                 ["shell_id"])},
    {"group": "exec", "dangerous": True, "impl": kill_shell,
     "spec": _fn("kill_shell", "Stop a background shell by its shell_id.", {"shell_id": _S}, ["shell_id"])},
    {"group": "exec", "dangerous": True, "impl": run_python,
     "spec": _fn("run_python", "Run Python code (separate process; working directory = current conversation folder) and return its output. Use print() to output results.",
                 {"code": _S, "timeout": {"type": "number", "description": "Optional: seconds; no time limit if omitted"}},
                 ["code"])},
    {"group": "plan", "dangerous": False, "impl": todo_write,
     "spec": _fn("todo_write", "Create or update the to-do list for this task (replaces the whole list). Write a plan before starting a multi-step task, and update the status as each item is done.",
                 {"todos": {"type": "array", "items": {"type": "object", "properties": {
                     "content": _S, "status": {"type": "string", "enum": list(TODO_STATUSES)}},
                     "required": ["content", "status"]}}}, ["todos"])},
    {"group": "plan", "dangerous": False, "impl": exit_plan_mode,
     "spec": _fn("exit_plan_mode", "Plan mode only: present your implementation plan to the user for approval and end this turn. "
                 "Call it once you have finished exploring. The plan is concise markdown: numbered steps, the files to change, and how you will verify the result.",
                 {"plan": {**_S, "description": "The implementation plan (markdown)"}}, ["plan"])},
    {"group": "memory", "dangerous": False, "impl": memory_save,
     "spec": _fn("memory_save", "Save a fact or user preference worth remembering into long-term memory (shared across conversations).",
                 {"content": _S, "tags": {**_S, "description": "Comma-separated tags"}}, ["content"])},
    {"group": "memory", "dangerous": False, "impl": memory_search,
     "spec": _fn("memory_search", "Search long-term memory by keyword. Leave query empty to list recent memories.",
                 {"query": _S, "limit": _I})},
    {"group": "memory", "dangerous": False, "impl": memory_delete,
     "spec": _fn("memory_delete", "Delete one long-term memory by id.", {"id": _S}, ["id"])},
    {"group": "skill", "dangerous": False, "impl": load_skill,
     "spec": _fn("load_skill", "Load a skill's full instructions (the system prompt lists only names and descriptions). Use file to read a file bundled with the skill.",
                 {"name": _S, "file": {**_S, "description": "Optional: path of a file bundled with the skill"}}, ["name"])},
    {"group": "agent", "dangerous": False, "impl": spawn_subagent,
     "spec": _fn("spawn_subagent", "Hand an independent subtask to a subagent (it runs its own tool loop) and return its final result.",
                 {"task": {**_S, "description": "The complete subtask description (the subagent cannot see this conversation)"},
                  "agent": {**_S, "description": "Optional: name or id of the agent to use; defaults to the current agent"}},
                 ["task"])},
    {"group": "hub", "dangerous": False, "impl": _hub_call("tool_agents"),
     "spec": _fn("hub_agents", "Collaboration hub: list who you can work with: local agents, agents on other instances / remote agents (name@connection), rooms, and the members of the current room.",
                 {})},
    {"group": "hub", "dangerous": False, "impl": _hub_call("tool_ask"),
     "spec": _fn("hub_ask", "Collaboration hub: send a question or subtask to another agent (a local agent, a room member, or agent@connection on another instance) and wait for its reply. "
                 "The other agent cannot see this conversation, so make message self-contained.",
                 {"target": {**_S, "description": "Target: an agent name, a room member name, or agent-name@connection-name"},
                  "message": {**_S, "description": "The complete question or task"}}, ["target", "message"])},
    {"group": "hub", "dangerous": False, "impl": _hub_call("tool_post"),
     "spec": _fn("hub_post", "Collaboration hub: post a message to a room (mention members with @name; mentioned agents will reply). When running inside a room, posts to the current room by default.",
                 {"content": _S, "room": {**_S, "description": "Optional: room name or id (required when not running inside a room)"}}, ["content"])},
    {"group": "hub", "dangerous": False, "impl": _hub_call("tool_create_task"),
     "spec": _fn("hub_create_task", "Collaboration hub: create a task and assign it to a member / agent (an agent assignee starts working automatically and posts the result to the room when done). "
                 "No assignee = an open task waiting for an external agent to claim it. wait=true waits for the task to finish and returns the result.",
                 {"title": _S, "description": {**_S, "description": "Full description (the assignee cannot see this conversation)"},
                  "assignee": {**_S, "description": "Member name, agent name or agent@connection; empty = open for anyone to claim"},
                  "room": {**_S, "description": "Optional: room name or id"},
                  "depends_on": {"type": "array", "items": _S, "description": "Optional: ids of prerequisite tasks"},
                  "wait": _B}, ["title"])},
    {"group": "hub", "dangerous": False, "impl": _hub_call("tool_tasks"),
     "spec": _fn("hub_tasks", "Collaboration hub: view the task list and results (current room by default).",
                 {"status": {**_S, "description": "Optional: pending / running / waiting / done / failed / cancelled"},
                  "room": {**_S, "description": "Optional: room name or id"}})},
]

TOOL_INDEX = {t["spec"]["function"]["name"]: t for t in CATALOG}
TOOLS = [t["spec"] for t in CATALOG]  # 相容舊程式
WORKSPACE_GROUPS = {"file", "exec"}


def server_disabled_tools(mode: str, has_password: bool) -> dict[str, str]:
    """伺服器政策停用的工具：name -> 原因。"""
    off: dict[str, str] = {}
    if truthy(os.environ.get("KITE_DISABLE_SHELL")):
        for n in ("run_shell", "run_python", "shell_output", "kill_shell"):
            off[n] = "Disabled by KITE_DISABLE_SHELL"
    for n in (os.environ.get("KITE_DISABLE_TOOLS") or "").split(","):
        n = n.strip()
        if n:
            for name in TOOL_INDEX:
                if fnmatch.fnmatch(name, n):
                    off[name] = "Disabled by KITE_DISABLE_TOOLS"
    if mode == "browser" and not has_password:
        for name, t in TOOL_INDEX.items():
            if t["group"] in WORKSPACE_GROUPS:
                off.setdefault(name, "Browser mode without KITE_PASSWORD: server-side file and code execution tools are disabled")
    return off


def hub_available() -> bool:
    """協作主控臺（伺服器模式）是否已啟動；沒有時 hub_* 工具不提供給模型。"""
    import hub as hub_mod
    return hub_mod.HUB_INSTANCE.get("hub") is not None


def agent_allows(enabled_tools, name: str) -> bool:
    """enabled_tools 為 None / 空值 = 全部允許；否則為名稱或萬用字元清單。"""
    if enabled_tools is None:
        return True
    if isinstance(enabled_tools, str):
        try:
            enabled_tools = json.loads(enabled_tools)
        except json.JSONDecodeError:
            enabled_tools = [x.strip() for x in enabled_tools.split(",") if x.strip()]
        if enabled_tools is None:
            return True
    return any(fnmatch.fnmatch(name, p) for p in enabled_tools)


def catalog_info(disabled: dict[str, str]) -> list[dict]:
    return [{"name": n, "group": t["group"], "dangerous": t["dangerous"],
             "description": t["spec"]["function"]["description"],
             "available": n not in disabled, "reason": disabled.get(n, "")}
            for n, t in TOOL_INDEX.items()]


def run_tool(name: str, arguments: dict, ctx: ToolContext | None = None) -> str:
    """執行內建工具，一律回傳 JSON 字串。"""
    ctx = ctx or ToolContext()
    t = TOOL_INDEX.get(name)
    if t is None:
        return json.dumps({"ok": False, "error": f"未知工具：{name}"}, ensure_ascii=False)
    args = arguments if isinstance(arguments, dict) else {}
    if "_raw" in args and len(args) == 1:
        return json.dumps({"ok": False, "error": "工具參數不是有效的 JSON，請重試"},
                          ensure_ascii=False)
    try:
        result = t["impl"](ctx, **args)
    except Cancelled:
        result = {"ok": False, "error": "已被使用者停止", "cancelled": True}
    except PermissionError as exc:
        result = {"ok": False, "error": str(exc)}
    except TypeError as exc:
        result = {"ok": False, "error": f"參數錯誤：{exc}"}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": f"工具執行失敗：{type(exc).__name__}: {exc}"}
    return clip_json(result)


def _shrink(obj, n: int):
    if isinstance(obj, str):
        return obj if len(obj) <= n else obj[:n] + f"…（已截斷，原長 {len(obj)} 字）"
    if isinstance(obj, dict):
        return {k: _shrink(v, n) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_shrink(v, n) for v in obj[:200]]
    return obj


def clip_json(result) -> str:
    """序列化工具結果；過長時截斷其中的長字串，保證輸出仍是合法 JSON。"""
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    n = MAX_RESULT_CHARS
    while n > 200:
        n //= 2
        text = json.dumps(_shrink(result, n), ensure_ascii=False, default=str)
        if len(text) <= MAX_RESULT_CHARS:
            return text
    return json.dumps({"ok": False, "error": "結果過大，已省略",
                       "preview": text[: MAX_RESULT_CHARS // 2]}, ensure_ascii=False)

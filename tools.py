"""Agent 工具（function calling）。

內建工具：
  網路：search_web、web_fetch、http_request（皆有 SSRF 防護）
  計算：calculator
  檔案（限 agent 工作區）：list_files、read_file、write_file、edit_file、
        delete_file、move_file、glob_files、grep_files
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
                 file_url=None, call_id: str = ""):
        self.workspace = os.path.abspath(workspace) if workspace else None
        self.cancel = cancel or CancelToken()
        self.store = store          # 記憶 / 待辦存取（agent.py 的 Store）
        self.skills = skills or {}  # name -> {name, description, body, files}
        self.spawn = spawn          # spawn(agent_ref, task, call_id) -> dict
        self.emit = emit or (lambda ev: None)
        self.file_url = file_url or (lambda rel: "/api/files/" + rel)
        self.call_id = call_id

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


# ---------------------------------------------------------------- 網頁抓取

class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "header", "footer", "pre", "blockquote",
             "table", "ul", "ol", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False
        self.links: list[tuple[str, str]] = []
        self._href = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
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
            if txt and len(self.links) < 60 and not self._href.startswith(("#", "javascript:")):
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


def html_to_text(html: str) -> tuple[str, str, list]:
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001
        pass
    return p.title.strip(), p.text(), p.links


def _guarded_request(method: str, url: str, ctx: ToolContext, headers=None,
                     content=None, json_body=None, max_redirects: int = 5,
                     timeout: float = 60.0, max_bytes: int = 5 * 1024 * 1024):
    """每次（含重新導向）都做 SSRF 檢查的請求，回傳 (resp, body_bytes, final_url)。"""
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
              include_links: bool = False) -> dict:
    max_chars = max(500, min(int(max_chars or 20000), 100000))
    try:
        r, body, final = _guarded_request("GET", url, ctx)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"網址被封鎖：{exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"抓取失敗：{exc}"}
    ctype = r.headers.get("content-type", "")
    text = body.decode(r.encoding or "utf-8", "replace") if body else ""
    out = {"ok": r.status_code < 400, "status": r.status_code, "url": final,
           "content_type": ctype}
    if "html" in ctype or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        title, content, links = html_to_text(text)
        out["title"] = title
        out["content"] = content[:max_chars]
        if include_links:
            out["links"] = [{"text": t, "href": h} for t, h in links]
    elif any(k in ctype for k in ("json", "text", "xml", "javascript", "csv")) or not ctype:
        out["content"] = text[:max_chars]
    else:
        out["content"] = f"（二進位內容 {ctype}，{len(body)} bytes，未顯示）"
    if len(out.get("content", "")) >= max_chars:
        out["truncated"] = True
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
    base = safe_path(ws, path)
    if not os.path.exists(base):
        return {"ok": False, "error": f"路徑不存在：{path}"}
    if os.path.isfile(base):
        st = os.stat(base)
        return {"ok": True, "files": [{"name": os.path.basename(base),
                                       "type": "file", "size": st.st_size}]}
    entries = []
    for name in sorted(os.listdir(base)):
        if name == ".kite_tmp":
            continue
        full = os.path.join(base, name)
        isdir = os.path.isdir(full)
        entries.append({"name": name, "type": "dir" if isdir else "file",
                        "size": None if isdir else os.path.getsize(full)})
    return {"ok": True, "path": path, "files": entries[:500],
            "truncated": len(entries) > 500}


def read_file(ctx: ToolContext, path: str, start_line: int = 1,
              max_lines: int = 400) -> dict:
    ws = _ws(ctx)
    full = safe_path(ws, path)
    if not os.path.isfile(full):
        return {"ok": False, "error": f"檔案不存在：{path}"}
    size = os.path.getsize(full)
    if size > MAX_FILE_BYTES * 5:
        return {"ok": False, "error": f"檔案過大（{size} bytes）"}
    with open(full, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8000]:
        return {"ok": False, "error": "這是二進位檔，無法以文字讀取",
                "size": size, "download_url": ctx.file_url(_rel(ws, full))}
    lines = raw.decode("utf-8", "replace").splitlines()
    start_line = max(1, int(start_line or 1))
    max_lines = max(1, min(int(max_lines or 400), 3000))
    chunk = lines[start_line - 1: start_line - 1 + max_lines]
    numbered = "\n".join(f"{i + start_line:>5}| {line}" for i, line in enumerate(chunk))
    return {"ok": True, "path": path, "total_lines": len(lines),
            "returned_lines": f"{start_line}~{start_line + len(chunk) - 1}",
            "content": numbered[:MAX_RESULT_CHARS - 300]}


def write_file(ctx: ToolContext, path: str, content: str, append: bool = False) -> dict:
    ws = _ws(ctx)
    full = safe_path(ws, path)
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "請指定檔名"}
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        return {"ok": False, "error": "內容過大（>2MB）"}
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "a" if append else "w", encoding="utf-8") as f:
        n = f.write(content)
    rel = _rel(ws, full)
    return {"ok": True, "path": rel, "chars_written": n,
            "mode": "append" if append else "write", "download_url": ctx.file_url(rel)}


def edit_file(ctx: ToolContext, path: str, old_string: str, new_string: str,
              replace_all: bool = False) -> dict:
    ws = _ws(ctx)
    full = safe_path(ws, path)
    if not os.path.isfile(full):
        return {"ok": False, "error": f"檔案不存在：{path}"}
    with open(full, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if not old_string:
        return {"ok": False, "error": "old_string 不能為空"}
    n = text.count(old_string)
    if n == 0:
        return {"ok": False, "error": "找不到 old_string（必須與檔案內容完全一致，含空白與縮排）"}
    if n > 1 and not replace_all:
        return {"ok": False, "error": f"old_string 出現 {n} 次，請提供更多上下文讓它唯一，或設 replace_all=true"}
    text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)
    return {"ok": True, "path": _rel(ws, full), "replacements": n if replace_all else 1}


def delete_file(ctx: ToolContext, path: str, recursive: bool = False) -> dict:
    ws = _ws(ctx)
    full = safe_path(ws, path)
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "不能刪除整個工作區"}
    if not os.path.lexists(full):
        return {"ok": False, "error": f"不存在：{path}"}
    if os.path.isdir(full) and not os.path.islink(full):
        if not recursive and os.listdir(full):
            return {"ok": False, "error": "資料夾不是空的，要刪除請設 recursive=true"}
        shutil.rmtree(full)
    else:
        os.remove(full)
    return {"ok": True, "deleted": _rel(ws, full)}


def move_file(ctx: ToolContext, source: str, destination: str,
              overwrite: bool = False) -> dict:
    ws = _ws(ctx)
    src, dst = safe_path(ws, source), safe_path(ws, destination)
    root = os.path.realpath(ws)
    if src == root or dst == root:
        return {"ok": False, "error": "路徑不合法"}
    if not os.path.exists(src):
        return {"ok": False, "error": f"來源不存在：{source}"}
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    if os.path.exists(dst) and not overwrite:
        return {"ok": False, "error": "目的地已存在，要覆蓋請設 overwrite=true"}
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    return {"ok": True, "from": _rel(ws, src), "to": _rel(ws, dst)}


def _walk(ws: str, base: str):
    for dp, dns, fns in os.walk(base):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "__pycache__", ".kite_tmp", ".venv")]
        for fn in fns:
            yield os.path.join(dp, fn)


def glob_files(ctx: ToolContext, pattern: str, path: str = ".",
               max_results: int = 200) -> dict:
    ws = _ws(ctx)
    base = safe_path(ws, path)
    max_results = max(1, min(int(max_results or 200), 2000))
    pat = pattern or "*"
    out = []
    for full in _walk(ws, base):
        rel = os.path.relpath(full, base).replace(os.sep, "/")
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(full), pat) or (
                pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:])):
            out.append(_rel(ws, full))
            if len(out) >= max_results:
                break
    return {"ok": True, "pattern": pat, "matches": out, "count": len(out)}


def grep_files(ctx: ToolContext, pattern: str, path: str = ".", glob: str = "",
               ignore_case: bool = False, max_results: int = 100) -> dict:
    ws = _ws(ctx)
    base = safe_path(ws, path)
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
                hits.append({"file": _rel(ws, full), "line": i, "text": line.strip()[:300]})
                if len(hits) >= max_results:
                    return {"ok": True, "matches": hits, "truncated": True}
    return {"ok": True, "matches": hits, "count": len(hits)}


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
    p = subprocess.Popen(cmd, shell=shell, cwd=ws, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=_child_env(ws), **kw)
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


def run_shell(ctx: ToolContext, command: str, timeout: float | None = None) -> dict:
    if not (command or "").strip():
        return {"ok": False, "error": "command 不能為空"}
    if os.name == "posix":
        return _run_process(ctx, ["/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh",
                                  "-c", command], shell=False, timeout=timeout)
    return _run_process(ctx, command, shell=True, timeout=timeout)


def run_python(ctx: ToolContext, code: str, timeout: float | None = None) -> dict:
    ws = _ws(ctx)
    tmpdir = os.path.join(ws, ".kite_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    fn = os.path.join(tmpdir, f"run_{os.urandom(6).hex()}.py")
    with open(fn, "w", encoding="utf-8") as f:
        f.write(code or "")
    try:
        return _run_process(ctx, [sys.executable, fn], shell=False, timeout=timeout)
    finally:
        try:
            os.remove(fn)
        except OSError:
            pass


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
     "spec": _fn("search_web", "用 DuckDuckGo 搜尋網路，回傳標題 / 網址 / 摘要。需要最新資訊或查證時使用。",
                 {"query": {**_S, "description": "搜尋關鍵字"},
                  "max_results": {**_I, "description": "結果數量 1-10，預設 5"}}, ["query"])},
    {"group": "web", "dangerous": False, "impl": web_fetch,
     "spec": _fn("web_fetch", "抓取網頁並轉成純文字（HTML 會去除標籤）。禁止連線私有網段。",
                 {"url": {**_S, "description": "http(s) 網址"},
                  "max_chars": {**_I, "description": "最多回傳字數，預設 20000"},
                  "include_links": {**_B, "description": "是否附上頁面連結清單"}}, ["url"])},
    {"group": "web", "dangerous": False, "impl": http_request,
     "spec": _fn("http_request", "發送任意 HTTP 請求（呼叫公開 API 用）。禁止連線私有網段。",
                 {"url": _S, "method": {**_S, "description": "GET/POST/PUT/PATCH/DELETE/HEAD"},
                  "headers": {"type": "object", "description": "請求標頭"},
                  "body": {**_S, "description": "原始請求內容"},
                  "json_body": {"description": "JSON 請求內容（與 body 擇一）"},
                  "max_chars": _I}, ["url"])},
    {"group": "calc", "dangerous": False, "impl": lambda ctx, **kw: calculator(**kw),
     "spec": _fn("calculator", "精確計算數學運算式（+ - * / // % **、括號、sqrt/sin/cos/log/log10/exp/abs/round/pi/e）。",
                 {"expression": {**_S, "description": "運算式，例如 (2+3)*12.5"}}, ["expression"])},
    {"group": "file", "dangerous": False, "impl": list_files,
     "spec": _fn("list_files", "列出工作區資料夾中的檔案與大小。", {"path": {**_S, "description": "相對路徑，預設 '.'"}})},
    {"group": "file", "dangerous": False, "impl": read_file,
     "spec": _fn("read_file", "讀取工作區內的文字檔，回傳帶行號的內容（可分頁）。",
                 {"path": _S, "start_line": _I, "max_lines": _I}, ["path"])},
    {"group": "file", "dangerous": True, "impl": write_file,
     "spec": _fn("write_file", "寫入工作區內的檔案（覆寫或附加），回傳下載連結。",
                 {"path": _S, "content": _S, "append": {**_B, "description": "true=附加到結尾"}},
                 ["path", "content"])},
    {"group": "file", "dangerous": True, "impl": edit_file,
     "spec": _fn("edit_file", "精確字串取代來編輯檔案：old_string 必須與檔案內容完全一致且唯一（或設 replace_all）。",
                 {"path": _S, "old_string": _S, "new_string": _S, "replace_all": _B},
                 ["path", "old_string", "new_string"])},
    {"group": "file", "dangerous": True, "impl": delete_file,
     "spec": _fn("delete_file", "刪除工作區內的檔案或資料夾（資料夾需 recursive=true）。",
                 {"path": _S, "recursive": _B}, ["path"])},
    {"group": "file", "dangerous": True, "impl": move_file,
     "spec": _fn("move_file", "移動或重新命名工作區內的檔案 / 資料夾。",
                 {"source": _S, "destination": _S, "overwrite": _B}, ["source", "destination"])},
    {"group": "file", "dangerous": False, "impl": glob_files,
     "spec": _fn("glob_files", "用萬用字元找檔案，例如 **/*.py、*.md。",
                 {"pattern": _S, "path": _S, "max_results": _I}, ["pattern"])},
    {"group": "file", "dangerous": False, "impl": grep_files,
     "spec": _fn("grep_files", "在工作區檔案內容中搜尋正規表示式，回傳檔名與行號。",
                 {"pattern": _S, "path": _S, "glob": {**_S, "description": "只搜尋符合的檔名，如 *.py"},
                  "ignore_case": _B, "max_results": _I}, ["pattern"])},
    {"group": "exec", "dangerous": True, "impl": run_shell,
     "spec": _fn("run_shell", "在工作區執行 shell 指令（bash），回傳 stdout / stderr / exit code。預設不設逾時。",
                 {"command": _S, "timeout": {"type": "number", "description": "選填：秒數，不填則不限時"}},
                 ["command"])},
    {"group": "exec", "dangerous": True, "impl": run_python,
     "spec": _fn("run_python", "在工作區執行 Python 程式碼（以獨立行程執行），回傳輸出。用 print() 輸出結果。",
                 {"code": _S, "timeout": {"type": "number", "description": "選填：秒數，不填則不限時"}},
                 ["code"])},
    {"group": "plan", "dangerous": False, "impl": todo_write,
     "spec": _fn("todo_write", "建立或更新本次任務的待辦清單（整份取代）。多步驟任務開始前先列計畫，完成一項就更新狀態。",
                 {"todos": {"type": "array", "items": {"type": "object", "properties": {
                     "content": _S, "status": {"type": "string", "enum": list(TODO_STATUSES)}},
                     "required": ["content", "status"]}}}, ["todos"])},
    {"group": "memory", "dangerous": False, "impl": memory_save,
     "spec": _fn("memory_save", "把值得長期記住的事實或使用者偏好存入長期記憶（跨對話）。",
                 {"content": _S, "tags": {**_S, "description": "逗號分隔標籤"}}, ["content"])},
    {"group": "memory", "dangerous": False, "impl": memory_search,
     "spec": _fn("memory_search", "搜尋長期記憶（關鍵字）。query 留空則列出最近的記憶。",
                 {"query": _S, "limit": _I})},
    {"group": "memory", "dangerous": False, "impl": memory_delete,
     "spec": _fn("memory_delete", "依 id 刪除一筆長期記憶。", {"id": _S}, ["id"])},
    {"group": "skill", "dangerous": False, "impl": load_skill,
     "spec": _fn("load_skill", "載入 skill 的完整說明（系統提示中只列出名稱與描述）。也可用 file 讀取 skill 附帶的檔案。",
                 {"name": _S, "file": {**_S, "description": "選填：skill 內的附帶檔案路徑"}}, ["name"])},
    {"group": "agent", "dangerous": False, "impl": spawn_subagent,
     "spec": _fn("spawn_subagent", "把獨立的子任務交給子代理執行（它有自己的工具迴圈），回傳最終結果。",
                 {"task": {**_S, "description": "交代完整的子任務內容（子代理看不到目前對話）"},
                  "agent": {**_S, "description": "選填：要使用的 agent 名稱或 id，預設同目前 agent"}},
                 ["task"])},
]

TOOL_INDEX = {t["spec"]["function"]["name"]: t for t in CATALOG}
TOOLS = [t["spec"] for t in CATALOG]  # 相容舊程式
WORKSPACE_GROUPS = {"file", "exec"}


def server_disabled_tools(mode: str, has_password: bool) -> dict[str, str]:
    """伺服器政策停用的工具：name -> 原因。"""
    off: dict[str, str] = {}
    if truthy(os.environ.get("KITE_DISABLE_SHELL")):
        for n in ("run_shell", "run_python"):
            off[n] = "已由 KITE_DISABLE_SHELL 停用"
    for n in (os.environ.get("KITE_DISABLE_TOOLS") or "").split(","):
        n = n.strip()
        if n:
            for name in TOOL_INDEX:
                if fnmatch.fnmatch(name, n):
                    off[name] = "已由 KITE_DISABLE_TOOLS 停用"
    if mode == "browser" and not has_password:
        for name, t in TOOL_INDEX.items():
            if t["group"] in WORKSPACE_GROUPS:
                off.setdefault(name, "瀏覽器模式未設定 KITE_PASSWORD：伺服器端檔案與程式執行工具停用")
    return off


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

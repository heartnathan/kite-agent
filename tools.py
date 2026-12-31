"""Agent tools (function calling).

Built-in tools:
  Web: search_web, web_fetch, http_request (all with SSRF protection)
  Math: calculator
  Files (limited to the agent workspace): list_files, read_file, write_file, edit_file, multi_edit,
        insert_lines, delete_file, move_file, copy_file, make_dir, file_info,
        glob_files, grep_files, read_document (plain text of docx / xlsx / pptx / pdf),
        download_file (URL → workspace, with a size limit and SSRF protection)

Workspace rules (since 2.4.0; English folder names since 2.8):
  - Each conversation has its own folder "chats/<title>·<last 8 chars of id>", and relative tool paths are based on it (cwd);
    paths starting with / refer to the workspace root (e.g. /projects/report/a.md).
  - The workspace root holds folders only: creating / uploading / moving regular files directly into the root is refused.
  Execution: run_shell, run_python (cwd = workspace, no timeout by default, can be ended with the Stop button)
  Planning: todo_write (to-do list shown in the UI)
  Memory: memory_save, memory_search, memory_delete
  Skills: load_skill
  Subagents: spawn_subagent
Tools from remote MCP servers are added dynamically as mcp__<server>__<tool> (see agent.py).

run_tool(name, arguments, ctx) always returns a JSON string (the tool message for the LLM).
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
import wsfs
from runctl import Cancelled, CancelToken

DATA_DIR = os.environ.get("DATA_DIR", "./data")
WORKSPACE = os.path.join(os.path.abspath(DATA_DIR), "agent_workspace")
# 改版前的磁碟工作區位置（伺服器模式改存資料庫後，只在啟動時用來一次性匯入舊檔案，見 web.py）
LEGACY_WORKSPACE = WORKSPACE


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


MAX_RESULT_CHARS = _env_int("KITE_TOOL_OUTPUT_CHARS", 20000)
MAX_FILE_BYTES = 2 * 1024 * 1024  # read / write content limit 2MB
DOWNLOAD_MAX_BYTES = int(float(os.environ.get("KITE_DOWNLOAD_MAX_MB", "50") or 50) * 1024 * 1024)

# Fixed folders at the workspace root
CONV_DIR = "chats"        # one subfolder per conversation
PROJ_DIR = "projects"     # project folders created by the user / agents (shared across conversations)
ROOT_DIRS = (CONV_DIR, PROJ_DIR)
HIDDEN_NAMES = (".kite_tmp",)

# Folder names used before 2.8 (Chinese). Workspaces created by older versions are migrated on first
# use (renamed when it is safe); until then, or when renaming is impossible, paths are aliased both ways.
LEGACY_ROOT_DIRS = {CONV_DIR: "對話", PROJ_DIR: "專案"}
COLLAB_DIR = "collab"     # collaboration room folders: /projects/collab/<room>·<id8> (hub.py)
# Legacy names of subfolders, keyed by their parent root folder.
LEGACY_SUBDIRS: dict[str, dict[str, str]] = {PROJ_DIR: {COLLAB_DIR: "協作"}}
_MIGRATED: set[str] = set()
_MIGRATE_LOCK = threading.Lock()


def _legacy_migration_enabled() -> bool:
    return (os.environ.get("KITE_LEGACY_DIR_MIGRATION", "on").strip().lower()
            not in ("0", "off", "false", "no"))


def _pick_name(parent: str, new: str, old: str, given: str) -> str:
    """Which of new / old a path component should use inside parent.
    Both exist: keep what was given. Only old exists: old. Otherwise: new."""
    fs = wsfs.fs_for(parent)
    ne = fs.lexists(os.path.join(parent, new))
    oe = fs.lexists(os.path.join(parent, old))
    if ne and oe:
        return given
    return old if oe else new


def _alias_parts(root: str, parts: list[str]) -> list[str]:
    if not parts:
        return parts
    for new, old in LEGACY_ROOT_DIRS.items():
        if parts[0] in (new, old):
            parts[0] = _pick_name(root, new, old, parts[0])
            subs = LEGACY_SUBDIRS.get(new) or {}
            if len(parts) > 1 and subs:
                parent = os.path.join(root, parts[0])
                for snew, sold in subs.items():
                    if parts[1] in (snew, sold):
                        parts[1] = _pick_name(parent, snew, sold, parts[1])
                        break
            break
    return parts


def canonical_rel(ws: str, rel: str) -> str:
    """Map a workspace-relative path to the folder names this workspace actually uses
    (chats/… ↔ the legacy name, in either direction). Other paths are returned unchanged."""
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel:
        return rel
    return "/".join(_alias_parts(os.path.realpath(ws), rel.split("/")))


def _migrate_pair(parent: str, new: str, old: str) -> str:
    o, n = os.path.join(parent, old), os.path.join(parent, new)
    if not os.path.isdir(o) or os.path.islink(o) or os.path.lexists(n):
        return ""
    try:
        os.rename(o, n)
        return f"renamed {old} -> {new}"
    except OSError:
        pass
    try:      # e.g. the legacy folder is a mount point: keep it and point the new name at it
        os.symlink(old, n, target_is_directory=True)
        return f"linked {new} -> {old}"
    except OSError:
        return f"kept {old} (could not rename)"


def migrate_legacy_layout(ws: str) -> list[str]:
    """Rename the pre-2.8 Chinese folders (對話 / 專案 / 專案/協作) to their English names when the
    old folder exists and the new one does not. Never merges or overwrites. Returns what was done."""
    done: list[str] = []
    if not _legacy_migration_enabled():
        return done
    root = os.path.realpath(ws)
    for new, old in LEGACY_ROOT_DIRS.items():
        r = _migrate_pair(root, new, old)
        if r:
            done.append(r)
        parent = os.path.join(root, _pick_name(root, new, old, new))
        for snew, sold in (LEGACY_SUBDIRS.get(new) or {}).items():
            r = _migrate_pair(parent, snew, sold)
            if r:
                done.append(r)
    for d in done:
        print(f"Workspace {root}: {d}")
    return done


def ensure_workspace(path: str | None = None):
    path = path or WORKSPACE
    if wsfs.fs_for(path).is_db:
        return      # 資料庫工作區：根目錄永遠存在；舊資料夾名稱在匯入時就已改好（wsfs.import_disk_workspace）
    os.makedirs(path, exist_ok=True)
    key = os.path.realpath(path)
    if key in _MIGRATED:
        return
    with _MIGRATE_LOCK:
        if key not in _MIGRATED:
            try:
                migrate_legacy_layout(path)
            except OSError as exc:
                print(f"Workspace {key}: legacy folder migration skipped: {exc}")
            _MIGRATED.add(key)


def truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- search

_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8,zh;q=0.7",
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


# Endpoints of the hosted search APIs. The env overrides exist for regional endpoints
# (e.g. https://eu.s.jina.ai/) and for offline tests.
TAVILY_ENDPOINT = os.environ.get("KITE_TAVILY_ENDPOINT", "").strip() or "https://api.tavily.com/search"
JINA_SEARCH_ENDPOINT = os.environ.get("KITE_JINA_SEARCH_ENDPOINT", "").strip() or "https://s.jina.ai/"
SEARCH_TIMEOUT = 25.0


class SearchError(Exception):
    pass


def _search_post_get(method: str, url: str, *, headers=None, json_body=None, params=None,
                     timeout: float = SEARCH_TIMEOUT, cancel=None):
    """One outbound search request under the same SSRF rules as web_fetch: http(s) only, no cloud metadata,
    no private / loopback addresses (KITE_ALLOW_PRIVATE_URLS=1 allows them, e.g. a SearXNG on your LAN),
    checked on the IP actually dialled (no DNS rebinding), and no redirects followed."""
    allow_private = netguard.env_allow_private()
    try:
        netguard.check_url(url, allow_private=allow_private)
    except netguard.BlockedURL as exc:
        raise SearchError(f"URL blocked: {exc}") from None

    def ip_check(ip):
        netguard.check_ip(ip, allow_private=allow_private)

    transport = netguard.pinned_transport(ip_check=ip_check, trust_env=True)
    with httpx.Client(timeout=timeout, follow_redirects=False, transport=transport, trust_env=False) as c:
        hid = cancel.register(c.close) if cancel is not None else None
        try:
            r = c.request(method, url, headers={"User-Agent": _SEARCH_HEADERS["User-Agent"], **(headers or {})},
                          json=json_body, params=params)
        except netguard.BlockedURL as exc:
            raise SearchError(f"URL blocked: {exc}") from None
        except httpx.HTTPError as exc:
            if cancel is not None and cancel.is_set():
                raise Cancelled() from exc
            raise SearchError(f"Search request failed: {exc}") from exc
        finally:
            if hid is not None:
                cancel.unregister(hid)
    if r.is_redirect:
        raise SearchError(f"The search endpoint redirected (HTTP {r.status_code}); redirects are not followed")
    if r.status_code >= 400:
        detail = r.text[:300]
        try:
            j = r.json()
            d = j.get("detail") if isinstance(j, dict) else None
            detail = (d.get("error") if isinstance(d, dict) else d) or j.get("message") or j.get("error") or detail
        except Exception:  # noqa: BLE001
            pass
        raise SearchError(f"Search API error (HTTP {r.status_code}): {str(detail)[:300]}")
    try:
        return r.json()
    except ValueError:
        raise SearchError("The search API did not return JSON (for SearXNG, enable the json format in settings.yml)") from None


def _results(items, title_k, url_k, snip_k, max_results):
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not it.get(url_k):
            continue
        out.append({"title": _clean_html(str(it.get(title_k) or ""))[:300],
                    "url": str(it.get(url_k))[:500],
                    "snippet": _clean_html(str(it.get(snip_k) or ""))[:500]})
        if len(out) >= max_results:
            break
    return out


def _search_tavily(query, max_results, cfg, cancel=None):
    # POST https://api.tavily.com/search, Authorization: Bearer tvly-…, {query, max_results}
    # → {"results": [{title, url, content, score, ...}]}
    key = (cfg.get("tavily_key") or "").strip()
    if not key:
        raise SearchError("Tavily needs an API key (Settings → Web search)")
    data = _search_post_get("POST", TAVILY_ENDPOINT, headers={"Authorization": f"Bearer {key}"},
                            json_body={"query": query, "max_results": max_results, "search_depth": "basic"},
                            cancel=cancel)
    return _results((data or {}).get("results"), "title", "url", "content", max_results)


def _search_jina(query, max_results, cfg, cancel=None):
    # POST https://s.jina.ai/, Authorization: Bearer …, Accept: application/json, X-Respond-With: no-content
    # (snippets only, no page crawl), {q, num} → {"code", "status", "data": [{title, url, description, content}]}
    key = (cfg.get("jina_key") or "").strip()
    if not key:
        raise SearchError("Jina search needs an API key (Settings → Web search)")
    data = _search_post_get("POST", JINA_SEARCH_ENDPOINT,
                            headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                     "X-Respond-With": "no-content"},
                            json_body={"q": query, "num": max_results}, cancel=cancel)
    items = (data or {}).get("data")
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and not it.get("description"):
            it["description"] = (it.get("content") or "")[:500]
    return _results(items, "title", "url", "description", max_results)


def _search_searxng(query, max_results, cfg, cancel=None):
    # GET {base}/search?q=…&format=json → {"query", "results": [{url, title, content, engine, ...}], ...}
    base = (cfg.get("searxng_url") or "").strip().rstrip("/")
    if not base:
        raise SearchError("SearXNG needs its base URL (Settings → Web search)")
    if base.endswith("/search"):
        base = base[:-len("/search")]
    headers = {"Accept": "application/json"}
    key = (cfg.get("searxng_key") or "").strip()
    if key:
        headers["Authorization"] = key if " " in key else f"Bearer {key}"
    data = _search_post_get("GET", base + "/search", headers=headers,
                            params={"q": query, "format": "json"}, cancel=cancel)
    return _results((data or {}).get("results"), "title", "url", "content", max_results)


SEARCH_IMPLS = {"tavily": _search_tavily, "jina": _search_jina, "searxng": _search_searxng}
SEARCH_LABELS = {"duckduckgo": "DuckDuckGo", "tavily": "Tavily", "jina": "Jina", "searxng": "SearXNG"}


def search_web(query: str, max_results: int = 5, config: dict | None = None, cancel=None) -> dict:
    """Web search with the provider chosen in Settings (DuckDuckGo by default, no key needed).
    Output shape is the same for every provider: {ok, query, provider, results: [{title, url, snippet}]}."""
    if not query or not query.strip():
        return {"ok": False, "error": "query must not be empty"}
    max_results = max(1, min(int(max_results or 5), 10))
    cfg = config or {}
    prov = cfg.get("provider") or "duckduckgo"
    impl = SEARCH_IMPLS.get(prov)
    if impl is not None:
        try:
            results = impl(query, max_results, cfg, cancel)
        except SearchError as exc:
            return {"ok": False, "provider": prov, "error": f"{SEARCH_LABELS[prov]}: {exc}"}
        out = {"ok": True, "query": query, "provider": prov, "results": results}
        if not results:
            out["note"] = "No results found; try different keywords"
        return out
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
        return {"ok": False, "error": f"Search request failed: {exc}"}

    # result structure: <a class="result__a" href="...">title</a>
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

    # href may be //duckduckgo.com/l/?uddg=<urlencoded> or a direct link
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
        return {"ok": True, "query": query, "provider": "duckduckgo", "results": [],
                "note": "No results found; try different keywords"}
    return {"ok": True, "query": query, "provider": "duckduckgo", "results": results}


# ---------------------------------------------------------------- math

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
            raise ValueError("this function does not accept keyword arguments")
        args = [_eval_node(a) for a in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    if isinstance(node, ast.Name) and node.id in ("pi", "e"):
        return math.pi if node.id == "pi" else math.e
    raise ValueError(f"unsupported operation: {ast.dump(node)[:80]}")


def calculator(expression: str) -> dict:
    """Safe calculator: supports + - * / // % **, parentheses, sqrt/sin/cos/log/exp and more."""
    try:
        tree = ast.parse(expression.strip(), mode="eval")
        value = _eval_node(tree)
        if isinstance(value, float) and math.isinf(value):
            return {"ok": False, "error": "The result is infinite"}
        if isinstance(value, float) and abs(value) > 1e15:
            return {"ok": False, "error": "The result is too large"}
        return {"ok": True, "expression": expression, "result": value}
    except ZeroDivisionError:
        return {"ok": False, "error": "Division by zero"}
    except Exception as exc:
        return {"ok": False, "error": f"Cannot calculate: {exc}"}



# ---------------------------------------------------------------- tool execution context

class ToolContext:
    """The environment available to tools during one agent run."""

    def __init__(self, workspace: str | None = WORKSPACE,
                 cancel: CancelToken | None = None, store=None,
                 skills: dict | None = None, spawn=None, emit=None,
                 file_url=None, call_id: str = "", cwd: str = "", hub_ctx: dict | None = None,
                 bg_owner: str = ""):
        self.workspace = os.path.abspath(workspace) if workspace else None
        # the current conversation folder (relative to the workspace root, e.g. "chats/report·1a2b3c4d"); empty string = root
        self.cwd = (cwd or "").replace("\\", "/").strip("/")
        self.cancel = cancel or CancelToken()
        self.store = store          # memory / to-do access (agent.py's Store)
        self.skills = skills or {}  # name -> {name, description, body, files}
        self.spawn = spawn          # spawn(agent_ref, task, call_id) -> dict
        self.emit = emit or (lambda ev: None)
        self.file_url = file_url or (lambda rel: "/api/files/" + rel)
        self.call_id = call_id
        self.hub_ctx = hub_ctx      # collaboration hub: {hub, room_id, member_id, depth}
        self.bg_owner = bg_owner or ""   # owner of background shells (one top-level run; shared with subagents)
        self.mcp_skill_loader = None     # callable(name, file) -> dict for skills served by MCP servers (source "mcp")
        self.cache_mirror = None         # wsfs.CacheMirror while a real-process tool runs on a database workspace

    def for_call(self, call_id: str) -> "ToolContext":
        c = ToolContext.__new__(ToolContext)
        c.__dict__.update(self.__dict__)
        c.call_id = call_id
        return c


def _ws(ctx: ToolContext) -> str:
    if not ctx.workspace:
        raise PermissionError("No workspace is available in this mode")
    ensure_workspace(ctx.workspace)
    return ctx.workspace


def safe_path(ws: str, rel: str) -> str:
    """Turn a relative path into an absolute path inside the workspace; blocks .. and symlink escapes.
    Legacy root folder names are aliased to the ones this workspace uses (see canonical_rel)."""
    rel = (rel or ".").replace("\\", "/")
    if rel.startswith("/"):
        rel = rel.lstrip("/")
    root = os.path.realpath(ws)
    if rel:
        rel = "/".join(_alias_parts(root, rel.split("/")))
    p = os.path.realpath(os.path.join(root, rel))
    if p != root and not p.startswith(root + os.sep):
        raise PermissionError("Path is outside the workspace")
    return p


def _rel(ws: str, full: str) -> str:
    return os.path.relpath(full, os.path.realpath(ws)).replace(os.sep, "/")


def resolve_path(ws: str, cwd: str, rel: str) -> str:
    """Path resolution for tools: relative paths are based on cwd (the conversation folder); a leading /
    means the workspace root. Everything goes through safe_path (.. and symlinks cannot leave the workspace)."""
    rel = (rel or ".").replace("\\", "/")
    if rel.startswith("/"):
        return safe_path(ws, rel)
    base = (cwd or "").strip("/")
    return safe_path(ws, f"{base}/{rel}" if base else rel)


def _p(ctx: "ToolContext", ws: str, rel: str) -> str:
    return resolve_path(ws, ctx.cwd, rel)


def _disp(ctx: "ToolContext", ws: str, full: str) -> str:
    """Path shown to the LLM: relative inside cwd, otherwise a workspace path starting with / (both can be passed back to tools as is)."""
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
    """Whether the target sits directly in the workspace root (the root may only contain folders)."""
    return os.path.dirname(full) == os.path.realpath(ws)


def root_file_error(ctx: "ToolContext | None", full: str) -> dict:
    name = os.path.basename(full)
    cwd = ctx.cwd if ctx else ""
    hint = (f"Put it in the current conversation folder (just use the relative path {name}; it is saved to /{cwd}/{name})"
            if cwd else f"Put it inside a folder, e.g. /{PROJ_DIR}/<project name>/{name}")
    return {"ok": False, "error": f"The workspace root may only contain folders, not the file \"{name}\". {hint}"}


def not_found(ctx: "ToolContext | None", ws: str, rel: str, full: str, what: str = "File") -> dict:
    """"Not found" error: includes the workspace path it resolved to and the path rules; suggests a
    same-named path in the root / projects folder when there is one."""
    rel = str(rel or "")
    shown = "/" + _rel(ws, full) if full != os.path.realpath(ws) else "/"
    cwd = (ctx.cwd if ctx else "") or ""
    msg = f"{what} not found: {rel} (resolved to workspace path {shown}). "
    out = {"ok": False, "resolved_path": shown}
    if cwd:
        msg += (f"Relative paths are based on the current conversation folder /{cwd}; start with / to refer to "
                f"the workspace root, e.g. /{PROJ_DIR}/<name>/file. ")
    cands = []
    r = rel.replace("\\", "/").lstrip("/")
    if r and not r.startswith(".."):
        tries = [r] if not rel.startswith("/") else []
        if r.split("/", 1)[0] not in (*LEGACY_ROOT_DIRS, *LEGACY_ROOT_DIRS.values()):
            tries.append(f"{PROJ_DIR}/{r}")
        for t in tries:
            try:
                p = safe_path(ws, t)
            except PermissionError:
                continue
            if p != full and wsfs.fs_for(ws).exists(p):
                cands.append("/" + _rel(ws, p))
    if cands:
        msg += "Found a path with the same name: " + ", ".join(cands) + " — did you mean that?"
        out["did_you_mean"] = cands
    else:
        msg += "Use list_files or glob_files to check where it actually is."
    out["error"] = msg
    return out


_BAD_NAME = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


def clean_folder_name(name: str, default: str = "Untitled", limit: int = 40) -> str:
    """Turn a title into a safe folder name (strips path separators and control characters)."""
    n = _BAD_NAME.sub(" ", str(name or ""))
    n = re.sub(r"\s+", " ", n).strip().strip(".").strip()
    n = n.replace("·", "・")
    return (n[:limit].strip() or default)


def conversation_dir(ws: str, session_id: str, title: str = "") -> str:
    """Make sure the conversation folder exists and return its path relative to the workspace root,
    "chats/<title>·<id8>" (or the legacy folder name in a workspace that still uses it).

    Identified by the last 8 characters of the id, so a renamed conversation keeps its folder."""
    sid = re.sub(r"[^A-Za-z0-9]", "", str(session_id or ""))
    tag = "·" + (sid[-8:] if sid else "00000000")
    ensure_workspace(ws)
    conv = canonical_rel(ws, CONV_DIR)
    base = safe_path(ws, conv)
    fs = wsfs.fs_for(ws)
    fs.makedirs(base, exist_ok=True)
    try:
        if fs.is_db:
            for e in fs.entries(base):
                if e["name"].endswith(tag) and e["is_dir"]:
                    return f"{conv}/{e['name']}"
        else:
            for n in os.listdir(base):
                if n.endswith(tag) and os.path.isdir(os.path.join(base, n)) \
                        and not os.path.islink(os.path.join(base, n)):
                    return f"{conv}/{n}"
    except OSError:
        pass
    name = clean_folder_name(title, "Untitled chat") + tag
    full = safe_path(ws, f"{conv}/{name}")
    fs.makedirs(full, exist_ok=True)
    return f"{conv}/{name}"


def _cwd_abs(ctx: "ToolContext", ws: str) -> str:
    if not ctx.cwd:
        return os.path.realpath(ws)
    full = safe_path(ws, ctx.cwd)
    wsfs.fs_for(ws).makedirs(full, exist_ok=True)
    return full


# ---------------------------------------------------------------- web fetching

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
    """Request with an SSRF check on every hop (including redirects); returns (resp, body_bytes, final_url).

    sink: optional function receiving the content chunk by chunk (return False = stop reading); when given, content is not kept in memory."""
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
            raise ValueError("Too many redirects")
        except httpx.HTTPError as exc:
            if ctx.cancel.is_set():
                raise Cancelled() from exc
            raise
        finally:
            ctx.cancel.unregister(hid)


def web_fetch(ctx: ToolContext, url: str, max_chars: int = 20000,
              include_links: bool = False, start_char: int = 0) -> dict:
    """Web page → readable plain text (drops scripts / navigation / footers); extracts text from PDFs; long pages can be read in parts with start_char."""
    from urllib.parse import urljoin
    try:
        r, body, final = _guarded_request("GET", url, ctx, max_bytes=10 * 1024 * 1024)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"URL blocked: {exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"Fetch failed: {exc}"}
    ctype = r.headers.get("content-type", "")
    out = {"ok": r.status_code < 400, "status": r.status_code, "url": final,
           "content_type": ctype}
    low = ctype.lower()
    if "pdf" in low or body[:5] == b"%PDF-":
        try:
            text = _pdf_text(body)
        except ValueError as exc:
            out["content"] = f"(PDF, {len(body)} bytes: {exc}; use download_file to save it to the workspace)"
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
        out["content"] = f"(binary content {ctype}, {len(body)} bytes, not shown; use download_file to save it to the workspace)"
    return out


def http_request(ctx: ToolContext, url: str, method: str = "GET",
                 headers: dict | None = None, body: str | None = None,
                 json_body=None, max_chars: int = 20000) -> dict:
    method = (method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        return {"ok": False, "error": f"Unsupported method: {method}"}
    try:
        r, data, final = _guarded_request(
            method, url, ctx, headers=headers if isinstance(headers, dict) else None,
            content=body.encode("utf-8") if isinstance(body, str) else None,
            json_body=json_body)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"URL blocked: {exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"Request failed: {exc}"}
    keep = {k: v for k, v in r.headers.items()
            if k.lower() in ("content-type", "content-length", "location",
                             "date", "etag", "last-modified", "retry-after")}
    text = data.decode(r.encoding or "utf-8", "replace")
    return {"ok": r.status_code < 400, "status": r.status_code, "url": final,
            "headers": keep, "body": text[:max(200, min(int(max_chars or 20000), 100000))]}


# ---------------------------------------------------------------- files

def list_files(ctx: ToolContext, path: str = ".") -> dict:
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    base = _p(ctx, ws, path)
    if not fs.exists(base):
        return not_found(ctx, ws, path, base, "Path")
    if fs.isfile(base):
        st = fs.stat(base)
        return {"ok": True, "files": [{"name": os.path.basename(base),
                                       "type": "file", "size": st.st_size}]}
    entries = []
    if fs.is_db:    # 資料庫：一次查詢取得整層
        for e in sorted(fs.entries(base), key=lambda e: e["name"]):
            if e["name"] in HIDDEN_NAMES or e["name"].startswith(".kite_save_"):
                continue
            entries.append({"name": e["name"], "type": "dir" if e["is_dir"] else "file",
                            "size": None if e["is_dir"] else e["size"]})
        return {"ok": True, "path": _disp(ctx, ws, base), "files": entries[:500],
                "truncated": len(entries) > 500}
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
    fs = wsfs.fs_for(ws)
    full = _p(ctx, ws, path)
    if not fs.isfile(full):
        if fs.isdir(full):
            return {"ok": False, "error": f"{path} is a folder, not a file (use list_files to see its contents)"}
        return not_found(ctx, ws, path, full)
    size = fs.getsize(full)
    if size > MAX_FILE_BYTES * 5:
        return {"ok": False, "error": f"File is too large ({size} bytes)"}
    raw = fs.read_bytes(full)
    if b"\x00" in raw[:8000]:
        hint = "; use read_document for document files" if _ext_of(full) in DOC_EXTS else ""
        return {"ok": False, "error": "This is a binary file and cannot be read as text" + hint,
                "size": size, "download_url": ctx.file_url(_rel(ws, full))}
    lines = raw.decode("utf-8", "replace").splitlines()
    start_line = max(1, int(start_line or 1))
    max_lines = max(1, min(int(max_lines or 400), 3000))
    chunk = lines[start_line - 1: start_line - 1 + max_lines]
    # cat -n style (same as Claude Code's Read): right-aligned line number + tab + original content
    numbered = "\n".join(f"{i + start_line:>6}\t{line}" for i, line in enumerate(chunk))
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
            "total_lines": len(lines),
            "returned_lines": f"{start_line}~{start_line + len(chunk) - 1}",
            "content": numbered[:MAX_RESULT_CHARS - 300],
            "line_format": "cat -n (line number, tab, content)"}


def write_file(ctx: ToolContext, path: str, content: str, append: bool = False) -> dict:
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    full = _p(ctx, ws, path)
    if full == os.path.realpath(ws) or fs.isdir(full):
        return {"ok": False, "error": "Specify a file name (this is a folder)"}
    if is_root_file_target(ws, full) and not fs.isfile(full):
        return root_file_error(ctx, full)
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        return {"ok": False, "error": "Content is too large (>2MB)"}
    fs.makedirs(os.path.dirname(full), exist_ok=True)
    if fs.is_db:
        data = content.encode("utf-8")
        if append and fs.isfile(full):
            data = fs.read_bytes(full) + data
        fs.write_bytes(full, data)
        n = len(content)
    else:
        with open(full, "a" if append else "w", encoding="utf-8") as f:
            n = f.write(content)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "chars_written": n,
            "mode": "append" if append else "write", "download_url": ctx.file_url(rel)}


def _read_text_for_edit(full: str) -> str:
    fs = wsfs.fs_for(full)
    if fs.getsize(full) > MAX_FILE_BYTES * 5:
        raise ValueError("File is too large to edit")
    raw = fs.read_bytes(full)
    if b"\x00" in raw[:8000]:
        raise ValueError("This is a binary file and cannot be edited as text")
    return raw.decode("utf-8", "replace")


def _atomic_write(full: str, text: str):
    fs = wsfs.fs_for(full)
    if fs.is_db:     # 資料庫寫入本身就是整檔替換（新 blob 寫完才切換）
        fs.write_bytes(full, text.encode("utf-8"))
        return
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
        return text, 0, "old_string must not be empty"
    n = text.count(old)
    if n == 0:
        return text, 0, "old_string not found (it must match the file content exactly, including whitespace and indentation)"
    if n > 1 and not replace_all:
        return text, 0, f"old_string appears {n} times; include more context to make it unique, or set replace_all=true"
    return (text.replace(old, new) if replace_all else text.replace(old, new, 1)), (n if replace_all else 1), ""


def edit_file(ctx: ToolContext, path: str, old_string: str, new_string: str,
              replace_all: bool = False) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    fs = wsfs.fs_for(ws)
    if not fs.isfile(full):
        if fs.isdir(full):
            return {"ok": False, "error": f"{path} is a folder, not a file (use list_files to see its contents)"}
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
    """Apply several replacements at once (in order; written only if all succeed)."""
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    fs = wsfs.fs_for(ws)
    if not fs.isfile(full):
        if fs.isdir(full):
            return {"ok": False, "error": f"{path} is a folder, not a file (use list_files to see its contents)"}
        return not_found(ctx, ws, path, full)
    if not isinstance(edits, list) or not edits:
        return {"ok": False, "error": "edits must be a non-empty array: [{old_string, new_string, replace_all?}]"}
    if len(edits) > 100:
        return {"ok": False, "error": "At most 100 replacements at once"}
    try:
        text = _read_text_for_edit(full)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    total = 0
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict):
            return {"ok": False, "error": f"Edit {i} is malformed (an object is required)"}
        text, n, err = _apply_edit(text, str(e.get("old_string") or ""),
                                   str(e.get("new_string") if e.get("new_string") is not None else ""),
                                   bool(e.get("replace_all")))
        if err:
            return {"ok": False, "error": f"Edit {i} failed; the file was not modified: {err}"}
        total += n
    _atomic_write(full, text)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "edits": len(edits),
            "replacements": total, "download_url": ctx.file_url(rel)}


def insert_lines(ctx: ToolContext, path: str, line: int, text: str) -> dict:
    """Insert text before line `line` (line=0 or beyond the last line = append at the end)."""
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    fs = wsfs.fs_for(ws)
    if not fs.isfile(full):
        if fs.isdir(full):
            return {"ok": False, "error": f"{path} is a folder, not a file (use list_files to see its contents)"}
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
        return {"ok": False, "error": "line must not be negative"}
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
        return {"ok": False, "error": "Cannot delete the whole workspace"}
    if ctx.cwd and full == safe_path(ws, ctx.cwd):
        return {"ok": False, "error": "Cannot delete the current conversation folder itself (you can delete the files in it)"}
    fs = wsfs.fs_for(ws)
    if not fs.lexists(full):
        return not_found(ctx, ws, path, full, "Path")
    if fs.isdir(full) and not fs.islink(full):
        if not recursive and fs.listdir(full):
            return {"ok": False, "error": "The folder is not empty; set recursive=true to delete it"}
        fs.rmtree(full)
    else:
        fs.remove(full)
    return {"ok": True, "deleted": _disp(ctx, ws, full)}


def _check_dest(ctx, ws, src, dst, overwrite):
    root = os.path.realpath(ws)
    fs = wsfs.fs_for(ws)
    if src == root or dst == root:
        return None, {"ok": False, "error": "Invalid path"}
    if not fs.exists(src):
        return None, {"ok": False, "error": "Source does not exist"}
    if fs.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    if dst == src or (fs.isdir(src) and dst.startswith(src + os.sep)):
        return None, {"ok": False, "error": "The destination cannot be the source itself or a subfolder of it"}
    if not fs.isdir(src) and is_root_file_target(ws, dst):
        return None, root_file_error(ctx, dst)
    if fs.isdir(dst) and not fs.islink(dst):
        return None, {"ok": False, "error": "A folder with the same name already exists at the destination (folders are never overwritten; rename or delete it first)"}
    if fs.lexists(dst) and not overwrite:
        return None, {"ok": False, "error": "The destination already exists; set overwrite=true to overwrite it"}
    return dst, None


def move_file(ctx: ToolContext, source: str, destination: str,
              overwrite: bool = False) -> dict:
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    src, dst = _p(ctx, ws, source), _p(ctx, ws, destination)
    if not fs.exists(src):
        return not_found(ctx, ws, source, src, "Source")
    dst, err = _check_dest(ctx, ws, src, dst, overwrite)
    if err:
        return err
    fs.makedirs(os.path.dirname(dst), exist_ok=True)
    if fs.is_db:
        fs.move(src, dst)
    else:
        shutil.move(src, dst)
    out = {"ok": True, "from": _disp(ctx, ws, src), "to": _disp(ctx, ws, dst), "ws_path": _rel(ws, dst)}
    if fs.isfile(dst):
        out["download_url"] = ctx.file_url(_rel(ws, dst))
    return out


def copy_file(ctx: ToolContext, source: str, destination: str,
              overwrite: bool = False) -> dict:
    """Copy a file or folder (symlinks inside folders are copied as links, so nothing outside the workspace is pulled in)."""
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    src, dst = _p(ctx, ws, source), _p(ctx, ws, destination)
    if not fs.exists(src):
        return not_found(ctx, ws, source, src, "Source")
    dst, err = _check_dest(ctx, ws, src, dst, overwrite)
    if err:
        return err
    fs.makedirs(os.path.dirname(dst), exist_ok=True)
    if fs.is_db:
        if fs.isdir(src):
            n = 0

            def _count(k):
                nonlocal n
                ctx.cancel.raise_if()
                n += k
                if n > 20000:
                    raise ValueError("Too many files (>20000)")
            fs.copytree(src, dst, ignore_names=HIDDEN_NAMES, on_names=_count)
        else:
            fs.copy2(src, dst)
    elif os.path.isdir(src):
        n = 0

        def _ignore(d, names):
            nonlocal n
            ctx.cancel.raise_if()
            n += len(names)
            if n > 20000:
                raise ValueError("Too many files (>20000)")
            return [x for x in names if x in HIDDEN_NAMES]
        shutil.copytree(src, dst, symlinks=True, ignore=_ignore)
    else:
        shutil.copy2(src, dst)
    rel = _rel(ws, dst)
    out = {"ok": True, "from": _disp(ctx, ws, src), "to": _disp(ctx, ws, dst), "ws_path": rel}
    if fs.isfile(dst):
        out["download_url"] = ctx.file_url(rel)
    return out


def make_dir(ctx: ToolContext, path: str) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "Specify a folder name"}
    fs = wsfs.fs_for(ws)
    if fs.exists(full) and not fs.isdir(full):
        return {"ok": False, "error": "A file with the same name already exists"}
    existed = fs.isdir(full)
    fs.makedirs(full, exist_ok=True)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
            "created": not existed}


def _ext_of(path: str) -> str:
    return os.path.splitext(path)[1].lower().lstrip(".")


def file_info(ctx: ToolContext, path: str = ".") -> dict:
    """File / folder info: size, modified time, type, line count, SHA-256, folder content stats."""
    import hashlib
    import mimetypes
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    full = _p(ctx, ws, path)
    if not fs.lexists(full):
        return not_found(ctx, ws, path, full, "Path")
    st = fs.stat(full)
    out = {"ok": True, "path": _disp(ctx, ws, full), "ws_path": _rel(ws, full),
           "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}
    if fs.isdir(full):
        files = dirs = total = 0
        sizes = {r["path"]: r["size"] for r in fs.rows_under(full) if not r["is_dir"]} if fs.is_db else None
        for dp, dns, fns in fs.walk(full):
            ctx.cancel.raise_if()
            dns[:] = [d for d in dns if d not in HIDDEN_NAMES]
            dirs += len(dns)
            for fn in fns:
                files += 1
                try:
                    if sizes is not None:
                        total += int(sizes.get(fs.rel(os.path.join(dp, fn))) or 0)
                    else:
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
        with (open(full, "rb") if not fs.is_db else _NullCtx()) as f:
            first = True
            src = fs.iter_bytes(full) if fs.is_db else iter(lambda: f.read(1024 * 1024), b"")
            for chunk in src:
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


class _NullCtx:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


def _walk(ws: str, base: str):
    for dp, dns, fns in wsfs.fs_for(ws).walk(base):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "__pycache__", ".kite_tmp", ".venv")]
        for fn in fns:
            yield os.path.join(dp, fn)


def glob_files(ctx: ToolContext, pattern: str, path: str = ".",
               max_results: int = 200) -> dict:
    ws = _ws(ctx)
    base = _p(ctx, ws, path)
    if not wsfs.fs_for(ws).exists(base):
        return not_found(ctx, ws, path, base, "Path")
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
    fs = wsfs.fs_for(ws)
    base = _p(ctx, ws, path)
    if not fs.exists(base):
        return not_found(ctx, ws, path, base, "Path")
    try:
        rx = re.compile(pattern, re.I if ignore_case else 0)
    except re.error as exc:
        return {"ok": False, "error": f"Invalid regular expression: {exc}"}
    max_results = max(1, min(int(max_results or 100), 1000))
    files = [base] if fs.isfile(base) else _walk(ws, base)
    hits = []
    for full in files:
        ctx.cancel.raise_if()
        if glob and not fnmatch.fnmatch(os.path.basename(full), glob):
            continue
        try:
            if fs.getsize(full) > MAX_FILE_BYTES * 5:
                continue
            raw = fs.read_bytes(full)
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


# ---------------------------------------------------------------- zip / unzip (pure Python zipfile; no system zip command needed)

ZIP_MAX_BYTES = int(float(os.environ.get("KITE_ZIP_MAX_MB", "200") or 200) * 1024 * 1024)
ZIP_MAX_FILES = _env_int("KITE_ZIP_MAX_FILES", 20000)
_ZIP_SKIP_DIRS = {".kite_tmp", "__pycache__"}


def _zip_skip_name(name: str) -> bool:
    return name in HIDDEN_NAMES or name.startswith(".kite_save_")


def collect_zip_entries(ws: str, sources: list[str], skip: set[str] | None = None,
                        cancel=None) -> tuple[list[tuple[str, str]], list[str], int]:
    """Expand sources (absolute paths, files or folders) into [(absolute path, name inside the archive)].

    Folders keep their structure (with the folder name as the top level); symlinks pointing outside the workspace are always skipped;
    paths in skip (e.g. the output file itself) are skipped. Raises ValueError past the count or size limits."""
    root = os.path.realpath(ws)
    fs = wsfs.fs_for(ws)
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
        if os.path.realpath(full) in skip or not inside(full) or not fs.isfile(full):
            return
        base, n = arc, 2
        while arc in used:
            stem, ext = os.path.splitext(base)
            arc, n = f"{stem} ({n}){ext}", n + 1
        used.add(arc)
        total += fs.getsize(full)
        if len(entries) + 1 > ZIP_MAX_FILES:
            raise ValueError(f"More than {ZIP_MAX_FILES} files (KITE_ZIP_MAX_FILES)")
        if total > ZIP_MAX_BYTES:
            raise ValueError(f"Total size exceeds {ZIP_MAX_BYTES // 1024 // 1024}MB (KITE_ZIP_MAX_MB)")
        entries.append((full, arc))

    for src in sources:
        name = os.path.basename(src.rstrip(os.sep)) or "workspace"
        if fs.isdir(src):
            top = name if os.path.realpath(src) != root else ""
            for dp, dns, fns in fs.walk(src):
                dns[:] = sorted(d for d in dns if d not in _ZIP_SKIP_DIRS and not _zip_skip_name(d)
                                and not (fs.islink(os.path.join(dp, d))))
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


def write_zip(target, entries, dir_entries=(), cancel=None, fs=None):
    """Write a zip (target may be a path or a writable file object). File names are always UTF-8.
    fs = the workspace backend the entries live in (wsfs.DBFS: contents are read from the database)."""
    import zipfile
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for d in dir_entries:
            z.writestr(zipfile.ZipInfo(d), b"")
        for full, arc in entries:
            if cancel is not None:
                cancel.raise_if()
            if fs is not None and fs.is_db:
                st = fs.stat(full)
                info = zipfile.ZipInfo(arc, date_time=time.localtime(st.st_mtime)[:6])
                info.external_attr = (st.st_mode & 0xFFFF) << 16
                info.file_size = st.st_size
                info.compress_type = z.compression
                info._compresslevel = z.compresslevel    # 同 ZipFile.write 的壓縮等級
                with z.open(info, "w", force_zip64=st.st_size > 2 ** 31) as w:
                    for chunk in fs.iter_bytes(full):
                        if cancel is not None:
                            cancel.raise_if()
                        w.write(chunk)
            else:
                z.write(full, arc)


def zip_files(ctx: ToolContext, paths, output: str = "", overwrite: bool = False) -> dict:
    """Pack files / folders into a .zip (keeps folder structure, UTF-8 file names). Output goes to the current conversation folder by default."""
    ws = _ws(ctx)
    root = os.path.realpath(ws)
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "paths must be a non-empty array, e.g. [\"/projects/website\"] or [\"report.md\", \"images\"]"}
    fs = wsfs.fs_for(ws)
    sources = []
    for p in paths:
        full = _p(ctx, ws, str(p))
        if not fs.exists(full):
            return not_found(ctx, ws, str(p), full, "Path to pack")
        sources.append(full)
    # output location: default = the current conversation folder; without one, next to the first source
    if len(sources) == 1:
        nm = os.path.basename(sources[0].rstrip(os.sep)) if sources[0] != root else "workspace"
        default_name = (os.path.splitext(nm)[0] if fs.isfile(sources[0]) else nm) + ".zip"
    else:
        default_name = "archive.zip"
    if output:
        out = _p(ctx, ws, str(output))
        if fs.isdir(out):
            out = os.path.join(out, default_name)
        elif not out.lower().endswith(".zip"):
            out += ".zip"
    else:
        base = _cwd_abs(ctx, ws) if ctx.cwd else os.path.dirname(sources[0].rstrip(os.sep))
        out = os.path.join(base, default_name)
    out = safe_path(ws, _rel(ws, out))
    if out == root:
        return {"ok": False, "error": "Specify an output file name"}
    if is_root_file_target(ws, out):
        return root_file_error(ctx, out)
    if fs.isdir(out):
        return {"ok": False, "error": f"The output location is a folder: {_disp(ctx, ws, out)}"}
    if fs.lexists(out) and not overwrite:
        return {"ok": False, "error": f"Output file already exists: {_disp(ctx, ws, out)}; set overwrite=true to overwrite it, or choose another output name"}
    try:
        entries, dirs, total = collect_zip_entries(ws, sources, skip={out}, cancel=ctx.cancel)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not entries and not dirs:
        return {"ok": False, "error": "Nothing to pack (the sources are empty, or contain only skipped temp files / links outside the workspace)"}
    fs.makedirs(os.path.dirname(out), exist_ok=True)
    if fs.is_db:   # 在記憶體中打包，直接存進資料庫
        import io
        buf = io.BytesIO()
        write_zip(buf, entries, dirs, cancel=ctx.cancel, fs=fs)
        try:
            fs.write_bytes(out, buf.getbuffer())
        except wsfs.FileTooLarge as exc:
            return {"ok": False, "error": str(exc.strerror)}
        del buf
    else:
        tmp = os.path.join(os.path.dirname(out), f".kite_save_{os.urandom(4).hex()}")
        try:
            write_zip(tmp, entries, dirs, cancel=ctx.cancel)
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    rel = _rel(ws, out)
    return {"ok": True, "path": _disp(ctx, ws, out), "ws_path": rel, "files": len(entries),
            "folders_only": len(dirs), "original_bytes": total, "zip_bytes": fs.getsize(out),
            "sample": [a for _, a in entries[:20]], "download_url": ctx.file_url(rel)}


def _zip_member_name(info) -> str:
    """Fix file names not flagged as UTF-8 (Chinese archives made on Windows often use Big5 / GBK)."""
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
    """Extract a .zip into a folder (default = a folder next to the archive with the same name). Blocks zip-slip, symlinks and zip bombs."""
    import stat as _stat
    import zipfile
    ws = _ws(ctx)
    fs = wsfs.fs_for(ws)
    root = os.path.realpath(ws)
    src = _p(ctx, ws, path)
    if not fs.isfile(src):
        return not_found(ctx, ws, path, src, "Archive")
    if destination:
        dest = _p(ctx, ws, str(destination))
    else:
        dest = os.path.join(os.path.dirname(src), os.path.splitext(os.path.basename(src))[0] or "extracted")
        dest = safe_path(ws, _rel(ws, dest))
    if dest == root:
        return {"ok": False, "error": f"Cannot extract directly into the workspace root (the root may only contain folders); specify a folder, e.g. /{PROJ_DIR}/<name>"}
    if fs.exists(dest) and not fs.isdir(dest):
        return {"ok": False, "error": f"The destination is a file: {_disp(ctx, ws, dest)}"}
    try:
        if fs.is_db:
            import io
            z = zipfile.ZipFile(io.BytesIO(fs.read_bytes(src)))
        else:
            z = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as exc:
        return {"ok": False, "error": f"Not a valid zip file: {exc}"}
    plan, skipped, total = [], [], 0
    with z:
        infos = z.infolist()
        if len(infos) > ZIP_MAX_FILES:
            return {"ok": False, "error": f"The archive has {len(infos)} files, more than the limit of {ZIP_MAX_FILES} (KITE_ZIP_MAX_FILES)"}
        for info in infos:
            name = _zip_member_name(info).replace("\\", "/")
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if name.startswith("/") or ".." in parts or (parts and re.match(r"^[A-Za-z]:", parts[0])):
                return {"ok": False, "error": f"The archive contains an unsafe path \"{name}\" (tries to write outside the destination); the whole extraction was refused"}
            if not parts:
                continue
            mode = info.external_attr >> 16
            if _stat.S_ISLNK(mode):
                skipped.append(name)
                continue
            target = os.path.realpath(os.path.join(dest, *parts))
            if target != os.path.realpath(dest) and not target.startswith(os.path.realpath(dest) + os.sep):
                return {"ok": False, "error": f"The archive contains an unsafe path \"{name}\" (tries to write outside the destination); the whole extraction was refused"}
            if not (target == root or target.startswith(root + os.sep)):
                return {"ok": False, "error": "Path is outside the workspace"}
            if info.flag_bits & 0x1:
                return {"ok": False, "error": "The archive is password protected and cannot be extracted"}
            is_dir = info.is_dir()
            if not is_dir:
                total += info.file_size
                if total > ZIP_MAX_BYTES:
                    return {"ok": False, "error": f"Total extracted size exceeds {ZIP_MAX_BYTES // 1024 // 1024}MB (KITE_ZIP_MAX_MB)"}
            plan.append((info, target, is_dir))
        if fs.is_db:
            _have = {r["path"] for r in fs.rows_under(root)} if plan else set()
            conflicts = [t for _, t, d in plan if not d and fs.rel(t) in _have]
        else:
            conflicts = [t for _, t, d in plan if not d and os.path.lexists(t)]
        if conflicts and not overwrite:
            return {"ok": False, "error": f"{len(conflicts)} files with the same name already exist at the destination (e.g. {_disp(ctx, ws, conflicts[0])}); "
                                          "set overwrite=true to overwrite them, or choose another destination"}
        written, count = 0, 0
        for info, target, is_dir in plan:
            ctx.cancel.raise_if()
            if is_dir:
                if fs.exists(target) and not fs.isdir(target):
                    return {"ok": False, "error": f"A folder has the same name as an existing file: {_disp(ctx, ws, target)}"}
                fs.makedirs(target, exist_ok=True)
                continue
            if fs.isdir(target):
                return {"ok": False, "error": f"A file has the same name as an existing folder: {_disp(ctx, ws, target)}"}
            try:
                fs.makedirs(os.path.dirname(target), exist_ok=True)
            except OSError as exc:
                if not fs.is_db:
                    raise
                return {"ok": False, "error": f"Extraction aborted: {exc}", "extracted_files": count}
            if fs.is_db:
                def _member(info=info):
                    nonlocal written
                    with z.open(info) as fi:
                        while True:
                            chunk = fi.read(1024 * 256)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > ZIP_MAX_BYTES:    # zip bomb lying about sizes in its headers
                                raise ValueError(f"Total extracted size exceeds {ZIP_MAX_BYTES // 1024 // 1024}MB (KITE_ZIP_MAX_MB)")
                            yield chunk
                try:
                    fs.write_chunks(target, _member())
                    count += 1
                except (ValueError, zipfile.BadZipFile, RuntimeError, wsfs.FileTooLarge) as exc:
                    return {"ok": False, "error": f"Extraction aborted: {exc}", "extracted_files": count}
                continue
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
                        if written > ZIP_MAX_BYTES:    # zip bomb lying about sizes in its headers
                            raise ValueError(f"Total extracted size exceeds {ZIP_MAX_BYTES // 1024 // 1024}MB (KITE_ZIP_MAX_MB)")
                        fo.write(chunk)
                os.replace(tmp, target)
                count += 1
            except (ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                return {"ok": False, "error": f"Extraction aborted: {exc}", "extracted_files": count}
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
    rel = _rel(ws, dest)
    out = {"ok": True, "path": _disp(ctx, ws, dest), "ws_path": rel, "files": count, "bytes": written,
           "sample": [_disp(ctx, ws, t) for _, t, d in plan if not d][:20]}
    if skipped:
        out["skipped_symlinks"] = skipped[:20]
    return out


# ---------------------------------------------------------------- documents (plain-text extraction, standard library only)

DOC_EXTS = {"docx", "xlsx", "pptx", "pdf", "odt", "ods", "odp"}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_ZIP_XML_MAX = 30 * 1024 * 1024   # max size of one extracted XML part (zip bomb guard)


def _zip_xml(z, name):
    import xml.etree.ElementTree as ET
    info = z.getinfo(name)
    if info.file_size > _ZIP_XML_MAX:
        raise ValueError(f"{name} is too large when extracted")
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
        out.append(f"## Sheet: {names.get(sn, os.path.basename(sn))}")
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
                out.append(f"… (only the first {max_rows} rows are shown)")
                break
    return "\n".join(out)


def _pptx_text(z) -> str:
    slides = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
    slides.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
    out = []
    for i, sn in enumerate(slides, 1):
        out.append(f"## Slide {i}")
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
    """PDF text: uses pypdf when installed, otherwise tries the system's pdftotext; reports unsupported when neither exists."""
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
                    raise ValueError("The PDF is password protected and cannot be read")
            text = "\n\n".join(f"## Page {i}\n" + (pg.extract_text() or "") for i, pg in enumerate(r.pages, 1))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"The PDF is damaged or in an unsupported format: {type(exc).__name__}")
        if not re.sub(r"## Page \d+|\s", "", text):
            return text + "\n\n(This PDF has no extractable text; it may be scanned images)"
        return text
    exe = shutil.which("pdftotext")
    if exe:
        p = subprocess.run([exe, "-layout", "-", "-"], input=data, capture_output=True, timeout=60)
        if p.returncode == 0:
            return p.stdout.decode("utf-8", "replace")
    raise ValueError("The server has no PDF text extractor (pypdf or pdftotext), so the PDF content cannot be read")


def extract_document_text(data: bytes, ext: str) -> str:
    import io
    import zipfile
    ext = ext.lower()
    if ext == "pdf":
        return _pdf_text(data)
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("The file is damaged or not an Office document (legacy .doc / .xls / .ppt are not supported; save it in the newer format)")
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
            raise ValueError(f"Incomplete document structure: {exc}")
    raise ValueError(f"Unsupported format: .{ext} (supported: {', '.join(sorted(DOC_EXTS))})")


def read_document(ctx: ToolContext, path: str, max_chars: int = 20000, start_char: int = 0) -> dict:
    ws = _ws(ctx)
    full = _p(ctx, ws, path)
    fs = wsfs.fs_for(ws)
    if not fs.isfile(full):
        if fs.isdir(full):
            return {"ok": False, "error": f"{path} is a folder, not a file (use list_files to see its contents)"}
        return not_found(ctx, ws, path, full)
    ext = _ext_of(full)
    if ext not in DOC_EXTS:
        return {"ok": False, "error": f"read_document only supports {', '.join(sorted(DOC_EXTS))}; use read_file for plain text files"}
    size = fs.getsize(full)
    if size > DOWNLOAD_MAX_BYTES:
        return {"ok": False, "error": f"File is too large ({size} bytes)"}
    data = fs.read_bytes(full)     # 在記憶體中擷取（PDF 用 pypdf 或 pdftotext 的 stdin，不落地）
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
    """Download a URL into the workspace (the current conversation folder by default). Every redirect gets an SSRF check; aborts past the size limit."""
    from urllib.parse import unquote, urlparse
    ws = _ws(ctx)
    name = os.path.basename(unquote(urlparse(str(url or "")).path).replace("\\", "/"))
    name = clean_folder_name(name, "download", 120) if name not in (".", "..") else "download"
    target = path or name
    fs = wsfs.fs_for(ws)
    full = _p(ctx, ws, target)
    if fs.isdir(full):
        full = safe_path(ws, _rel(ws, os.path.join(full, name)))
    if full == os.path.realpath(ws):
        return {"ok": False, "error": "Specify a file name"}
    if is_root_file_target(ws, full):
        return root_file_error(ctx, full)
    if fs.exists(full) and not overwrite:
        return {"ok": False, "error": f"File already exists: {_disp(ctx, ws, full)}; set overwrite=true to overwrite it"}
    fs.makedirs(os.path.dirname(full), exist_ok=True)
    if fs.is_db:
        return _download_to_db(ctx, ws, fs, url, full)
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
            return {"ok": False, "error": f"The file exceeds the download limit of {DOWNLOAD_MAX_BYTES // 1024 // 1024}MB; aborted"}
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}, not saved"}
        os.replace(tmp, full)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"URL blocked: {exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"Download failed: {exc}"}
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "size": state["n"],
            "url": final, "content_type": r.headers.get("content-type", ""),
            "download_url": ctx.file_url(rel)}


def _download_to_db(ctx: ToolContext, ws: str, fs, url: str, full: str) -> dict:
    """download_file 的資料庫版：在記憶體中收（上限 DOWNLOAD_MAX_BYTES），成功才寫進資料庫。"""
    state = {"n": 0, "over": False}
    parts: list[bytes] = []

    def sink(chunk: bytes) -> bool:
        state["n"] += len(chunk)
        if state["n"] > DOWNLOAD_MAX_BYTES:
            state["over"] = True
            return False
        parts.append(chunk)
        return True
    try:
        r, _, final = _guarded_request("GET", url, ctx, sink=sink, timeout=120.0)
        if state["over"]:
            return {"ok": False, "error": f"The file exceeds the download limit of {DOWNLOAD_MAX_BYTES // 1024 // 1024}MB; aborted"}
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}, not saved"}
        fs.write_chunks(full, parts)
    except netguard.BlockedURL as exc:
        return {"ok": False, "error": f"URL blocked: {exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"Download failed: {exc}"}
    except wsfs.FileTooLarge as exc:
        return {"ok": False, "error": str(exc.strerror)}
    rel = _rel(ws, full)
    return {"ok": True, "path": _disp(ctx, ws, full), "ws_path": rel, "size": state["n"],
            "url": final, "content_type": r.headers.get("content-type", ""),
            "download_url": ctx.file_url(rel)}


# ---------------------------------------------------------------- code execution

_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|"
                         r"DATABASE_URL|AUTH|CREDENTIAL|PRIVATE)", re.I)


def _child_env(ws: str) -> dict:
    """Child process environment: removes every variable that looks like a secret (Turso token, KITE_PASSWORD…)."""
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env["HOME"] = ws
    env["PWD"] = ws
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _Capture:
    """Reads child process output, keeping only the head and tail so memory is not exhausted."""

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
        return h + f"\n… ({skipped} bytes omitted) …\n" + self.tail.decode("utf-8", "replace")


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
        res["error"] = f"Exceeded {timeout} seconds; terminated"
    if ctx.cancel.is_set():
        res["error"] = "Stopped by the user"
        res["cancelled"] = True
    return res


_CMD_NOT_FOUND = re.compile(r"(?:^|\n)(?:[^\n]*?: )?(?:line \d+: )?([\w.+-]+): (?:command )?not found", re.I)
_ARCHIVE_CMDS = {"zip", "unzip", "7z", "7za", "rar", "unrar"}


def _explain_failure(ctx: ToolContext, res: dict, kind: str) -> dict:
    """Add a clear error when the exit code is non-zero: tells "command not found" apart from "file not found" so it is not misread."""
    if res.get("ok") or res.get("error"):
        return res
    code = res.get("exit_code")
    err = res.get("stderr") or ""
    msg = f"{kind} failed (exit code {code}); see stderr for details. "
    m = _CMD_NOT_FOUND.search(err)
    if code == 127 and m:
        name = m.group(1)
        msg = f"Command not found: \"{name}\" (it is not installed in this environment; this is not a missing file). "
        if name in _ARCHIVE_CMDS:
            msg += "To pack files use the built-in zip_files tool; to extract use unzip_file."
        else:
            msg += "Use run_python or another built-in tool instead."
        res["missing_command"] = name
    elif "No such file or directory" in err or "FileNotFoundError" in err:
        where = f"/{ctx.cwd}" if ctx.cwd else "the workspace root"
        msg += (f"stderr mentions a missing file: the working directory is {where}, and relative paths are based on it; "
                f"workspace-root paths are available as $KITE_WORKSPACE/… (e.g. \"$KITE_WORKSPACE/{PROJ_DIR}/xxx\").")
    res["error"] = msg
    return res


def run_shell(ctx: ToolContext, command: str, timeout: float | None = None,
              run_in_background: bool = False, description: str = "") -> dict:
    if not (command or "").strip():
        return {"ok": False, "error": "command must not be empty"}
    if run_in_background is True or str(run_in_background).lower() == "true":
        return _bg_start(ctx, command, timeout)
    if os.name == "posix":
        res = _run_process(ctx, ["/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh",
                                 "-c", command], shell=False, timeout=timeout)
    else:
        res = _run_process(ctx, command, shell=True, timeout=timeout)
    return _explain_failure(ctx, res, "Command")


def run_python(ctx: ToolContext, code: str, timeout: float | None = None) -> dict:
    ws = _ws(ctx)
    tmpdir = os.path.join(ws, ".kite_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    fn = os.path.join(tmpdir, f"run_{os.urandom(6).hex()}.py")
    with open(fn, "w", encoding="utf-8") as f:
        f.write(code or "")
    try:
        return _explain_failure(ctx, _run_process(ctx, [sys.executable, fn], shell=False,
                                                  timeout=timeout), "Python program")
    finally:
        try:
            os.remove(fn)
        except OSError:
            pass


# ---------------------------------------------------------------- background shells (Claude Code's run_in_background / BashOutput / KillShell)

BG_MAX_SHELLS = _env_int("KITE_BG_SHELLS", 8)            # max background shells running at once per top-level run
BG_MAX_OUTPUT = _env_int("KITE_BG_OUTPUT_CHARS", 1_000_000)   # max characters kept per stream per shell
BG_RETAIN_SEC = _env_int("KITE_BG_RETAIN_SEC", 600)       # how long records are kept after exit (seconds)


class _BgStream:
    """One output stream of a background process: read continuously, keep the last BG_MAX_OUTPUT characters, remember how far it was read."""

    def __init__(self, stream, lock: threading.Lock):
        self.lock = lock
        self.buf = ""
        self.base = 0        # position of buf[0] in the whole output (number of characters dropped before it)
        self.read_pos = 0    # position already returned to the model (absolute)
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
        """Return (new output since the last read, number of characters lost to the limit)."""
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
    """Drop records of background shells that ended more than BG_RETAIN_SEC seconds ago. Caller must hold _BG_LOCK."""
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
    mirror = getattr(ctx, "cache_mirror", None)
    if mirror is not None:
        # 資料庫工作區：背景程式結束（或被 kill_shell / 執行結束時停止）後，把它產生的檔案寫回資料庫
        mirror.acquire()        # 背景程式還在跑時鏡像不能被清掉

        def _sync_on_exit():
            p.wait()
            try:
                mirror.push()
            except Exception as exc:  # noqa: BLE001
                print(f"Background shell {sid}: could not save its files to the database: {exc}")
            finally:
                mirror.release()
        threading.Thread(target=_sync_on_exit, daemon=True).start()
    return {"ok": True, "shell_id": sid, "status": "running", "pid": p.pid,
            "message": "Started in the background. Use shell_output(shell_id) to read its output and "
                       "kill_shell(shell_id) to stop it. Background shells are stopped when this run ends."}


def shell_output(ctx: ToolContext, shell_id: str, filter: str = "") -> dict:
    """New output and status of a background shell since the last read. filter: return only lines matching the regex (other lines are discarded)."""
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
        # after the process exits, let the reader threads finish reading the remaining output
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
    """Called when a run ends: stops this owner's background shells that are still running (records kept for BG_RETAIN_SEC seconds). Returns how many were stopped."""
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
    """Plan mode: propose an implementation plan (on a successful result the agent loop sends a plan event and ends the run)."""
    plan = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
    if not plan.strip():
        return {"ok": False, "error": "plan must not be empty: pass the full implementation plan as markdown."}
    return {"ok": True, "plan_presented": True,
            "message": "The plan was presented to the user. Stop and wait for the user's approval."}


# ---------------------------------------------------------------- to-dos / memory / skills / subagents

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
        return {"ok": False, "error": "The to-do list is not available"}
    items = normalize_todos(todos)
    ctx.store.set_todos(items)
    done = sum(1 for t in items if t["status"] == "completed")
    return {"ok": True, "todos": items, "summary": f"{done}/{len(items)} done"}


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
        return {"ok": False, "error": "Long-term memory is not available"}
    content = (content or "").strip()
    if not content:
        return {"ok": False, "error": "content must not be empty"}
    if isinstance(tags, list):
        tags = ",".join(map(str, tags))
    m = ctx.store.save_memory(content[:4000], (tags or "")[:200])
    return {"ok": True, "memory": m}


def _store_search_config(ctx) -> dict | None:
    fn = getattr(getattr(ctx, "store", None), "search_config", None)
    try:
        return fn() if fn else None
    except Exception:  # noqa: BLE001
        return None


def memory_search(ctx: ToolContext, query: str = "", limit: int = 10) -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "Long-term memory is not available"}
    limit = max(1, min(int(limit or 10), 50))
    fn = getattr(ctx.store, "search_memories", None)
    hits = fn(query, limit) if fn else search_memories(ctx.store.list_memories(), query, limit)
    return {"ok": True, "query": query, "results": hits, "count": len(hits)}


def memory_delete(ctx: ToolContext, id: str) -> dict:
    if ctx.store is None:
        return {"ok": False, "error": "Long-term memory is not available"}
    ok = ctx.store.delete_memory(str(id))
    return {"ok": ok, "deleted": str(id)} if ok else {"ok": False, "error": f"Memory not found: {id}"}


def load_skill(ctx: ToolContext, name: str, file: str = "") -> dict:
    sk = ctx.skills.get(name)
    if sk is None:
        low = {k.lower(): v for k, v in ctx.skills.items()}
        sk = low.get((name or "").lower())
    if sk is None:
        return {"ok": False, "error": f"Skill not found: {name}",
                "available": sorted(ctx.skills)[:100]}
    if sk.get("source") == "mcp":
        # served by an MCP server: fetched lazily and verified by mcp_client.MCPManager.load_skill
        loader = getattr(ctx, "mcp_skill_loader", None)
        if loader is None:
            return {"ok": False, "error": f"Skill {sk['name']} comes from an MCP server that is not connected in this run"}
        return loader(sk["name"], file or "")
    files = sk.get("files") or {}
    if file:
        if file not in files:
            return {"ok": False, "error": f"Skill {sk['name']} has no file {file}",
                    "files": sorted(files)}
        return {"ok": True, "name": sk["name"], "file": file, "content": files[file]}
    out = {"ok": True, "name": sk["name"], "description": sk.get("description", ""),
           "instructions": sk.get("body", ""), "files": sorted(files)}
    # optional Agent Skills fields, only when the skill sets them
    for key in ("license", "compatibility", "allowed_tools", "metadata"):
        if sk.get(key):
            out[key] = sk[key]
    return out


def spawn_subagent(ctx: ToolContext, task: str, agent: str = "") -> dict:
    if ctx.spawn is None:
        return {"ok": False, "error": "Subagents are not available"}
    if not (task or "").strip():
        return {"ok": False, "error": "task must not be empty"}
    return ctx.spawn(agent or "", task, ctx.call_id)


# ---------------------------------------------------------------- collaboration hub (hub.py)

def _hub_call(fn_name):
    def impl(ctx, **kw):
        import hub as hub_mod      # deferred import: hub.py imports this module
        try:
            return getattr(hub_mod, fn_name)(ctx, **kw)
        except hub_mod.HubError as exc:
            return {"ok": False, "error": str(exc)}
    return impl


# ---------------------------------------------------------------- registry

def _fn(name, desc, props, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": required or []}}}


_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}

# group: web / calc / file / exec / plan / memory / skill / agent
CATALOG: list[dict] = [
    {"group": "web", "dangerous": False, "impl": lambda ctx, **kw: search_web(
        **{k: v for k, v in kw.items() if k in ("query", "max_results")},
        config=_store_search_config(ctx), cancel=ctx.cancel),
     "spec": _fn("search_web", "Search the web (DuckDuckGo, or the search provider chosen in Settings); returns titles, URLs and snippets. Use it when you need current information or need to verify facts.",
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
     "spec": _fn("make_dir", "Create a folder (including parent folders). Projects shared across conversations go in /projects/<name> (the projects folder).",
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
                 "Output goes to the current conversation folder by default; returns a download link. Path rules are the same as other file tools (leading / = workspace root, e.g. /projects/<name>).",
                 {"paths": {"type": "array", "items": _S,
                            "description": "Paths of files / folders to pack, e.g. [\"/projects/website\"]"},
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
     "spec": _fn("memory_search", "Search long-term memory (by meaning when an embedding model is set in Settings, otherwise by keyword). Leave query empty to list recent memories.",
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
TOOLS = [t["spec"] for t in CATALOG]  # for older code
WORKSPACE_GROUPS = {"file", "exec"}


def server_disabled_tools(mode: str, has_password: bool) -> dict[str, str]:
    """Tools disabled by server policy: name -> reason."""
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
    """Whether the collaboration hub (server mode) is running; without it the hub_* tools are not offered to the model."""
    import hub as hub_mod
    return hub_mod.HUB_INSTANCE.get("hub") is not None


def agent_allows(enabled_tools, name: str) -> bool:
    """enabled_tools None / empty = everything allowed; otherwise a list of names or wildcards."""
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


# Tools that start real processes: with a database workspace they run in a temporary mirror of it
# (wsfs.CacheMirror) that is synced from the database before the call and back right after it.
REAL_FS_TOOLS = {"run_shell", "run_python", "shell_output", "kill_shell"}


def run_tool(name: str, arguments: dict, ctx: ToolContext | None = None) -> str:
    """Run a built-in tool; always returns a JSON string."""
    ctx = ctx or ToolContext()
    t = TOOL_INDEX.get(name)
    if t is None:
        return json.dumps({"ok": False, "error": f"Unknown tool: {name}"}, ensure_ascii=False)
    args = arguments if isinstance(arguments, dict) else {}
    if "_raw" in args and len(args) == 1:
        return json.dumps({"ok": False, "error": "Tool arguments are not valid JSON; please retry"},
                          ensure_ascii=False)
    fs = wsfs.fs_for(ctx.workspace) if ctx.workspace else wsfs.DISK
    if fs.is_db and name in REAL_FS_TOOLS:
        return clip_json(_run_in_mirror(fs, t, ctx, args))
    return clip_json(_call_tool(t, ctx, args))


def _run_in_mirror(fs, t, ctx: ToolContext, args: dict) -> dict:
    mirror = fs.mirror()
    mirror.acquire()
    try:
        mirror.pull()
    except Exception as exc:  # noqa: BLE001
        mirror.release()
        return {"ok": False, "error": f"Could not prepare the temporary workspace for this command: {type(exc).__name__}: {exc}"}
    c = ctx.for_call(ctx.call_id)
    c.workspace = os.path.abspath(mirror.root)
    c.cache_mirror = mirror
    result = None
    try:
        result = _call_tool(t, c, args)
    finally:
        try:
            sync = mirror.push()
        except Exception as exc:  # noqa: BLE001
            sync = {"error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict):
            if sync.get("error"):
                result["files_not_saved"] = "Could not save the files this command changed to the database: " + sync["error"]
            elif sync.get("skipped"):
                result["files_not_saved"] = sync["skipped"][:20]
        mirror.release()
    return result


def _call_tool(t, ctx: ToolContext, args: dict) -> dict:
    try:
        result = t["impl"](ctx, **args)
    except Cancelled:
        result = {"ok": False, "error": "Stopped by the user", "cancelled": True}
    except PermissionError as exc:
        result = {"ok": False, "error": str(exc)}
    except TypeError as exc:
        result = {"ok": False, "error": f"Invalid arguments: {exc}"}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": f"Tool execution failed: {type(exc).__name__}: {exc}"}
    return result


def _shrink(obj, n: int):
    if isinstance(obj, str):
        return obj if len(obj) <= n else obj[:n] + f"… (truncated; original length {len(obj)} characters)"
    if isinstance(obj, dict):
        return {k: _shrink(v, n) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_shrink(v, n) for v in obj[:200]]
    return obj


def clip_json(result) -> str:
    """Serialize a tool result; when too long, truncate its long strings so the output stays valid JSON."""
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    n = MAX_RESULT_CHARS
    while n > 200:
        n //= 2
        text = json.dumps(_shrink(result, n), ensure_ascii=False, default=str)
        if len(text) <= MAX_RESULT_CHARS:
            return text
    return json.dumps({"ok": False, "error": "Result too large; omitted",
                       "preview": text[: MAX_RESULT_CHARS // 2]}, ensure_ascii=False)

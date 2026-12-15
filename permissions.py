"""權限模式：每個對話 / 任務各自選擇，決定哪些工具可用、哪些操作要先問使用者。

三種模式：
  readonly（👁 只讀）：只提供不會修改任何東西的工具；執行時再檢查一次（http_request 只允許 GET/HEAD；
                       MCP 只提供 annotations.readOnlyHint=true 的工具，且每次呼叫都要使用者核准，
                       除非使用者在該伺服器設定開啟「信任唯讀標註」——MCP 規格明定 annotations 只是提示、不是安全保證）。
  smart   （🧠 智能，預設）：全部自動執行，只有「高風險」操作會暫停，在對話中跳出核准卡片問使用者一次。
  root    （⚡ root）：全部工具、不檢查、不詢問（仍受伺服器停用工具與 SSRF 防護限制）。

本模組只做判斷（純函式，方便單元測試）；真正的暫停 / 等待在 runctl.ApprovalGate。
"""
from __future__ import annotations

import ast
import os
import re
import shlex

MODES = ("readonly", "smart", "root")
DEFAULT_MODE = "smart"
_RANK = {"readonly": 0, "smart": 1, "root": 2}
MODE_LABELS = {"readonly": "👁 只讀", "smart": "🧠 智能", "root": "⚡ root"}

# 只讀模式提供給 LLM 的內建工具（http_request 另外限制方法）
READONLY_TOOLS = {
    "search_web", "web_fetch", "http_request", "calculator", "list_files", "read_file",
    "glob_files", "grep_files", "load_skill", "memory_search", "todo_write", "spawn_subagent",
    "file_info", "read_document", "hub_agents", "hub_tasks",
}
SAFE_HTTP_METHODS = {"GET", "HEAD"}
RISKY_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def normalize_mode(mode, default: str = DEFAULT_MODE) -> str:
    m = str(mode or "").strip().lower()
    return m if m in MODES else default


def stricter(a: str, b: str) -> str:
    """回傳兩個模式中較嚴格的那個（子代理不能提權）。"""
    a, b = normalize_mode(a), normalize_mode(b)
    return a if _RANK[a] <= _RANK[b] else b


# ---------------------------------------------------------------- MCP

_MCP_RISKY_NAME = re.compile(
    r"(^|[_\-.])(delete|del|remove|rm|drop|destroy|purge|truncate|wipe|erase|kill|terminate|"
    r"revoke|uninstall|reset|shutdown|format)([_\-.]|$)", re.I)


def mcp_tool_name(fn_name: str) -> str:
    """mcp__<伺服器>__<工具> → <工具>（呼叫端有原始工具名稱時請直接傳原始名稱）。"""
    if fn_name.startswith("mcp__"):
        parts = fn_name.split("__", 2)
        if len(parts) == 3 and parts[2]:
            return parts[2]
    return fn_name


def mcp_is_readonly(annotations: dict | None) -> bool:
    return bool((annotations or {}).get("readOnlyHint") is True)


def mcp_risk(tool_name: str, annotations: dict | None) -> str | None:
    """MCP 工具在智能模式是否需要核准：回傳原因或 None。
    tool_name 必須是 MCP 伺服器上的工具名稱（不含 mcp__<伺服器>__ 前綴），避免伺服器名稱（例如 del）誤判。"""
    ann = annotations or {}
    if ann.get("readOnlyHint") is True:
        return None
    if ann.get("destructiveHint") is True:
        return "MCP 工具標示為破壞性操作（destructiveHint）"
    if ann.get("destructiveHint") is False:
        return None
    if _MCP_RISKY_NAME.search(tool_name or ""):
        return "MCP 工具沒有唯讀標示，且名稱看起來會刪除或移除資料"
    return None


# ---------------------------------------------------------------- shell 分類器

_WRAPPERS = {"nohup", "time", "env", "command", "exec", "nice", "ionice", "stdbuf", "builtin", "xargs"}
_SYSTEM_DIRS = ("/etc", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/sys", "/proc",
                "/dev", "/var/lib", "/root", "/opt")
_PKG_REMOVE = re.compile(r"^(remove|purge|autoremove|uninstall|erase|del)$")


def _segments(cmd: str) -> list[str]:
    # 依指令分隔符號切段：; && || | & 換行、子殼層 $( ) 與反引號
    return [s for s in re.split(r"\|\||&&|[;\n|&`]|\$\(|[()]", cmd) if s.strip()]


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg, comments=True)
    except ValueError:
        return seg.split()


def _strip_prefix(words: list[str]) -> list[str]:
    """去掉開頭的環境變數設定與無害的包裝指令（nohup、env、time…）。"""
    i = 0
    while i < len(words):
        w = words[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
            continue
        if os.path.basename(w) in _WRAPPERS:
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
            continue
        break
    return words[i:]


def _outside(p: str) -> bool:
    """路徑是否指向工作區以外（絕對路徑、家目錄、上層目錄、環境變數）。"""
    return p.startswith(("/", "~", "$")) or p == ".." or p.startswith("../") or "/../" in p


def _sys_path(p: str) -> bool:
    return any(p == d or p.startswith(d + "/") for d in _SYSTEM_DIRS)


def _has_glob(p: str) -> bool:
    return any(c in p for c in "*?[")


def _flags(words: list[str]) -> str:
    return "".join(w[1:] for w in words if w.startswith("-") and not w.startswith("--"))


def _classify_words(words: list[str]) -> tuple[str, str] | None:
    words = _strip_prefix(words)
    if not words:
        return None
    prog = os.path.basename(words[0])
    args = words[1:]
    targets = [a for a in args if not a.startswith("-")]
    fl = _flags(args)
    longs = {a for a in args if a.startswith("--")}

    if prog in ("sudo", "doas", "pkexec"):
        return "shell:sudo", f"使用 {prog} 取得系統管理員權限"
    if prog == "su":
        return "shell:sudo", "使用 su 切換使用者"
    if prog == "rm":
        recursive = "r" in fl.lower() or "--recursive" in longs
        if any(t in ("/", "/*", "~", "~/", "*", ".", "..") for t in targets) and recursive:
            return "shell:rm", "遞迴刪除根目錄、家目錄或整個目錄"
        if any(_outside(t) for t in targets):
            return "shell:rm", "刪除工作區以外的路徑"
        if recursive and any(_has_glob(t) for t in targets):
            return "shell:rm", "使用萬用字元遞迴刪除"
        if "--no-preserve-root" in longs:
            return "shell:rm", "rm --no-preserve-root"
        return None
    if prog in ("rmdir", "shred", "unlink", "wipefs") and any(_outside(t) for t in targets):
        return "shell:rm", f"{prog} 工作區以外的路徑"
    if prog == "shred":
        return "shell:rm", "shred 會不可逆地抹除檔案"
    if prog.startswith("mkfs") or prog in ("fdisk", "sfdisk", "parted", "mkswap", "wipefs"):
        return "shell:disk", f"{prog} 會修改磁碟或分割區"
    if prog == "dd" and any(a.startswith(("if=", "of=")) for a in args):
        return "shell:disk", "dd 直接讀寫裝置或檔案"
    if prog in ("shutdown", "reboot", "halt", "poweroff"):
        return "shell:power", f"{prog} 會關機或重新開機"
    if prog in ("init", "telinit") and targets[:1] in (["0"], ["6"]):
        return "shell:power", "init 0/6 會關機或重新開機"
    if prog == "systemctl" and targets[:1] and targets[0] in (
            "reboot", "poweroff", "halt", "stop", "disable", "mask", "kill", "isolate"):
        return "shell:service", f"systemctl {targets[0]} 會停止或改變系統服務"
    if prog in ("pkill", "killall", "killall5"):
        return "shell:kill", f"{prog} 會依名稱終止行程"
    if prog == "kill" and (re.search(r"(^|\s)-(9|KILL|SIGKILL)(\s|$)", " ".join(args))
                           or "-1" in targets or "1" in targets or "--" in args):
        return "shell:kill", "kill -9 強制終止行程"
    if prog in ("chmod", "chown", "chgrp"):
        recursive = "R" in fl or "--recursive" in longs
        if any(t == "/" or t == "/*" for t in targets):
            return "shell:chmod", f"{prog} 套用到根目錄"
        if recursive and any(_outside(t) for t in targets):
            return "shell:chmod", f"{prog} -R 套用到工作區以外的路徑"
        if any(_sys_path(t) for t in targets):
            return "shell:chmod", f"{prog} 修改系統目錄"
        return None
    if prog in ("pip", "pip3") or (prog.startswith("python") and args[:2] == ["-m", "pip"]):
        sub = targets[1:] if prog.startswith("python") else targets
        sub = [t for t in sub if t != "pip"]
        if sub[:1] == ["uninstall"]:
            return "shell:pkg_remove", "pip uninstall 移除套件"
        return None
    if prog in ("apt", "apt-get", "aptitude", "yum", "dnf", "apk", "pacman", "zypper", "brew",
                "snap", "port", "rpm", "dpkg"):
        if targets[:1] and _PKG_REMOVE.match(targets[0]):
            return "shell:pkg_remove", f"{prog} {targets[0]} 移除系統套件"
        if prog == "pacman" and re.search(r"-R", " ".join(args)):
            return "shell:pkg_remove", "pacman -R 移除系統套件"
        if prog in ("rpm", "dpkg") and re.search(r"(^|\s)(-e|-r|-P|--erase|--remove|--purge)(\s|$)", " ".join(args)):
            return "shell:pkg_remove", f"{prog} 移除系統套件"
        return None
    if prog == "git" and targets[:1] == ["push"]:
        if "f" in fl or "--force" in longs or "--force-with-lease" in longs or \
                any(t.startswith("+") for t in targets[1:]) or "--mirror" in longs or "--delete" in longs:
            return "shell:git_force", "git push 強制覆寫或刪除遠端分支"
        return None
    if prog in ("tee", "cp", "mv", "ln", "install", "rsync") and any(_sys_path(t) for t in targets):
        return "shell:sys_write", f"{prog} 寫入系統目錄"
    if prog == "mv" and any(t in ("/", "~", "/*") for t in targets):
        return "shell:rm", "移動根目錄或家目錄"
    if prog == "sed" and ("i" in fl or any(a.startswith("--in-place") for a in args)) \
            and any(_sys_path(t) for t in targets):
        return "shell:sys_write", "sed -i 修改系統檔案"
    if prog == "find" and ("-delete" in args or ("-exec" in args and "rm" in args)) \
            and any(_outside(t) for t in targets[:1]):
        return "shell:rm", "find 刪除工作區以外的檔案"
    if prog == "crontab" and "r" in fl:
        return "shell:service", "crontab -r 刪除所有排程"
    if prog in ("iptables", "ip6tables", "nft", "ufw") and ("F" in fl or "flush" in targets or "disable" in targets):
        return "shell:service", f"{prog} 清除防火牆規則"
    if prog in ("userdel", "usermod", "useradd", "passwd", "chpasswd", "visudo"):
        return "shell:sudo", f"{prog} 修改系統帳號"
    return None


_FORK_BOMB = re.compile(r"(\S+)\s*\(\)\s*\{[^}]*\1\s*\|\s*\1\s*&")
_PIPE_TO_SH = re.compile(
    r"\b(curl|wget|fetch)\b[^|;&\n]*\|\s*(sudo\s+)?(env\s+)?(ba|z|da|k|c)?sh\b|"
    r"\b(curl|wget)\b[^|;&\n]*\|\s*(sudo\s+)?python[0-9.]*\b")
_SH_FROM_NET = re.compile(r"\b(ba|z)?sh\b[^\n]*(<\(|\$\(|`)\s*(curl|wget)\b")
_REDIRECT_SYS = re.compile(r"(^|[^<>&0-9])(\d?>>?|&>>?)\s*['\"]?(/[^\s'\";|&]*)")


def classify_shell(command: str) -> tuple[str, str] | None:
    """判斷 shell 指令是否高風險：回傳 (類別, 原因) 或 None。只看「指令」位置，`echo sudo` 不算。"""
    cmd = command or ""
    if not cmd.strip():
        return None
    if _FORK_BOMB.search(cmd):
        return "shell:forkbomb", "fork bomb（會耗盡系統資源）"
    if _PIPE_TO_SH.search(cmd) or _SH_FROM_NET.search(cmd):
        return "shell:pipe_sh", "從網路下載內容後直接交給 shell 執行"
    for m in _REDIRECT_SYS.finditer(cmd):
        path = m.group(3)
        if _sys_path(path) and not path.startswith(("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/")):
            return "shell:sys_write", f"重新導向寫入系統路徑 {path}"
    for seg in _segments(cmd):
        r = _classify_words(_words(seg))
        if r:
            return r
    # 解析不了的巢狀殼層（bash -c "..."、sh -c '...'）：再拆一次
    for m in re.finditer(r"\b(?:ba|z|da)?sh\s+-c\s+(['\"])(.*?)\1", cmd, re.S):
        r = classify_shell(m.group(2))
        if r:
            return r
    return None


# ---------------------------------------------------------------- Python 分類器（盡力而為）

_SHELL_CALLS = {"system", "popen", "run", "call", "check_call", "check_output", "Popen",
                "getoutput", "getstatusoutput", "spawnl", "spawnlp", "spawnv", "spawnvp",
                "execl", "execlp", "execv", "execvp", "execve"}
_REMOVE_CALLS = {"remove", "unlink", "rmdir", "removedirs"}


def _dotted(node) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _const_str(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    if isinstance(node, ast.Call) and _dotted(node.func) in ("Path", "pathlib.Path") and node.args:
        return _const_str(node.args[0])
    return None


def _cmd_from_arg(node) -> str | None:
    s = _const_str(node)
    if s is not None:
        return s
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [_const_str(e) for e in node.elts]
        if items and all(i is not None for i in items):
            return shlex.join(items)
    return None


def classify_python(code: str) -> tuple[str, str] | None:
    """判斷 Python 程式碼是否含高風險操作：shutil.rmtree、刪除工作區外的絕對路徑、
    以 subprocess / os.system 執行危險指令、寫入系統目錄。"""
    code = code or ""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    if tree is None:
        if re.search(r"\brmtree\s*\(", code):
            return "python:rmtree", "使用 shutil.rmtree 遞迴刪除資料夾"
        for lit in re.findall(r"[\"']([^\"'\n]{2,300})[\"']", code):
            r = classify_shell(lit)
            if r and re.search(r"\b(subprocess|os\.system|os\.popen)\b", code):
                return "python:" + r[0].split(":", 1)[1], "Python 執行危險指令：" + r[1]
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _dotted(node.func)
        last = name.rsplit(".", 1)[-1]
        if last == "rmtree":
            return "python:rmtree", "使用 shutil.rmtree 遞迴刪除資料夾"
        if last in _REMOVE_CALLS:
            target = _const_str(node.args[0]) if node.args else None
            if target is None and isinstance(node.func, ast.Attribute):
                target = _const_str(node.func.value)       # Path("/x").unlink()
            if target is not None and _outside(target):
                return "python:remove", f"刪除工作區以外的路徑 {target}"
        if last in _SHELL_CALLS and (name.startswith(("os.", "subprocess.", "commands.", "pty."))
                                     or name in _SHELL_CALLS):
            if node.args:
                cmd = _cmd_from_arg(node.args[0])
                if cmd:
                    r = classify_shell(cmd)
                    if r:
                        return "python:" + r[0].split(":", 1)[1], "Python 執行危險指令：" + r[1]
        if last in ("chmod", "chown") and node.args:
            target = _const_str(node.args[0])
            if target is not None and (target == "/" or _sys_path(target)):
                return "python:chmod", f"修改系統路徑權限 {target}"
        if name in ("open", "io.open") and node.args:
            target = _const_str(node.args[0])
            mode = _const_str(node.args[1]) if len(node.args) > 1 else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode = _const_str(kw.value)
            if target and _sys_path(target) and mode and any(c in mode for c in "wax+"):
                return "python:sys_write", f"寫入系統檔案 {target}"
    return None


# ---------------------------------------------------------------- 整體判斷

def builtin_risk(name: str, args: dict, workspace: str | None = None,
                 cwd: str = "") -> tuple[str, str] | None:
    """內建工具在智能模式是否需要核准：回傳 (類別, 原因) 或 None。"""
    args = args if isinstance(args, dict) else {}
    if name == "run_shell":
        return classify_shell(str(args.get("command") or ""))
    if name == "run_python":
        return classify_python(str(args.get("code") or ""))
    if name == "http_request":
        m = str(args.get("method") or "GET").upper()
        if m in RISKY_HTTP_METHODS:
            return f"http:{m}", f"HTTP {m} 請求可能會修改遠端資料"
        return None
    if name == "memory_delete":
        return "memory_delete", "刪除長期記憶"
    if name == "delete_file":
        if args.get("recursive"):
            return "delete_file:dir", "遞迴刪除資料夾"
        p = str(args.get("path") or "")
        if _has_glob(p):
            return "delete_file:dir", "刪除多個檔案"
        if workspace:
            try:
                import tools as _tools
                full = _tools.resolve_path(workspace, cwd, p)
                if os.path.isdir(full) and not os.path.islink(full):
                    return "delete_file:dir", "刪除資料夾"
            except Exception:  # noqa: BLE001
                pass
        return None
    return None


def readonly_refusal(name: str, args: dict, *, is_mcp: bool = False,
                     annotations: dict | None = None) -> str | None:
    """只讀模式下這個呼叫是否要拒絕：回傳給 LLM 的錯誤訊息或 None。"""
    if is_mcp:
        if mcp_is_readonly(annotations):
            return None
        return f"目前是「只讀」權限模式：MCP 工具 {name} 沒有標示為唯讀（readOnlyHint），已拒絕執行。請只使用讀取類工具，或請使用者切換權限模式。"
    if name not in READONLY_TOOLS:
        return f"目前是「只讀」權限模式：工具 {name} 會修改檔案、資料或執行程式，已拒絕執行。請只使用讀取類工具，或請使用者切換權限模式。"
    if name == "http_request":
        m = str((args or {}).get("method") or "GET").upper()
        if m not in SAFE_HTTP_METHODS:
            return f"目前是「只讀」權限模式：http_request 只允許 GET / HEAD，{m} 已拒絕。"
    return None


def offered_in_readonly(name: str, *, is_mcp: bool = False, annotations: dict | None = None) -> bool:
    if is_mcp:
        return mcp_is_readonly(annotations)
    return name in READONLY_TOOLS


MCP_READONLY_UNTRUSTED = ("只讀模式：這個 MCP 工具自稱唯讀（readOnlyHint），但 annotations 只是伺服器提供的提示、"
                          "不是安全保證；此伺服器沒有開啟「信任唯讀標註」，所以需要你核准")


def evaluate(mode: str, name: str, args: dict, *, is_mcp: bool = False,
             annotations: dict | None = None, workspace: str | None = None, cwd: str = "",
             mcp_tool: str | None = None, mcp_trusted: bool = False):
    """回傳 ("allow", None) / ("deny", 訊息) / ("ask", (類別, 原因))。

    mcp_tool：MCP 伺服器上的原始工具名稱（風險名稱判斷只看它）；
    mcp_trusted：使用者是否對該伺服器開啟「信任唯讀標註」。"""
    mode = normalize_mode(mode)
    if mode == "root":
        return "allow", None
    if mode == "readonly":
        msg = readonly_refusal(name, args, is_mcp=is_mcp, annotations=annotations)
        if msg:
            return "deny", msg
        if is_mcp and not mcp_trusted:
            return "ask", (f"mcp-ro:{name}", MCP_READONLY_UNTRUSTED)
        return "allow", None
    if is_mcp:
        reason = mcp_risk(mcp_tool or mcp_tool_name(name), annotations)
        return ("ask", (f"mcp:{name}", reason)) if reason else ("allow", None)
    risk = builtin_risk(name, args, workspace, cwd)
    return ("ask", risk) if risk else ("allow", None)


DENIED_MESSAGE = ("使用者拒絕了這個操作（{reason}）。不要再用同樣或類似的方式嘗試；"
                  "請改用較安全的做法，或先向使用者說明原因並詢問。")


def prompt_note(mode: str) -> str:
    mode = normalize_mode(mode)
    if mode == "readonly":
        return "權限模式：👁 只讀。只能搜尋、讀取與查詢，不能寫檔、刪除、執行程式或修改任何資料；需要修改時請向使用者說明。"
    if mode == "root":
        return "權限模式：⚡ root。所有工具都會直接執行、不會詢問使用者，動手前請格外謹慎。"
    return ("權限模式：🧠 智能。一般操作會自動執行；刪除工作區外的檔案、sudo、強制推送等高風險操作會先請使用者核准，"
            "若被拒絕請改用其他做法或詢問使用者。")

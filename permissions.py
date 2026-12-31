"""Permission modes: chosen per conversation / task; they decide which tools are available and which actions ask the user first.

Modes:
  readonly (👁 read-only): only tools that never modify anything; checked again at run time (http_request allows only GET/HEAD;
                       MCP offers only tools with annotations.readOnlyHint=true, and every call needs the user's approval
                       unless the user turned on "trust read-only hints" for that server — the MCP spec says annotations are hints, not security guarantees).
  smart   (🧠 smart, default): everything runs automatically; only high-risk actions pause and show an approval card in the conversation, asking the user once.
  root    (⚡ root): every tool, no checks, no questions (still subject to server-disabled tools and SSRF protection).
  plan    (📝 Plan): Claude Code-style planning mode: the same tools as readonly (explore and research only),
                       plus exit_plan_mode(plan); the run ends once the model calls it to propose an implementation plan.

This module only decides (pure functions, easy to unit test); the actual pausing / waiting lives in runctl.ApprovalGate.
"""
from __future__ import annotations

import ast
import os
import re
import shlex

MODES = ("readonly", "smart", "root", "plan")
DEFAULT_MODE = "smart"
_RANK = {"readonly": 0, "plan": 0, "smart": 1, "root": 2}
MODE_LABELS = {"readonly": "👁 Read-only", "smart": "🧠 Smart", "root": "⚡ root", "plan": "📝 Plan"}
READONLY_LIKE = ("readonly", "plan")   # only tools that never modify anything
PLAN_TOOL = "exit_plan_mode"

# built-in tools offered to the LLM in read-only mode (http_request is further limited by method)
READONLY_TOOLS = {
    "search_web", "web_fetch", "http_request", "calculator", "list_files", "read_file",
    "glob_files", "grep_files", "load_skill", "memory_search", "todo_write", "spawn_subagent",
    "file_info", "read_document", "hub_agents", "hub_tasks", "shell_output",
}
SAFE_HTTP_METHODS = {"GET", "HEAD"}
RISKY_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def normalize_mode(mode, default: str = DEFAULT_MODE) -> str:
    m = str(mode or "").strip().lower()
    return m if m in MODES else default


def is_readonly_like(mode) -> bool:
    """readonly and plan can both use read-only tools only."""
    return normalize_mode(mode) in READONLY_LIKE


def hub_cap(mode) -> str:
    """Permission cap for the collaboration hub (it only knows readonly / smart / root): plan counts as readonly."""
    mode = normalize_mode(mode)
    return "readonly" if mode == "plan" else mode


def stricter(a: str, b: str) -> str:
    """Return the stricter of two modes (subagents cannot escalate)."""
    a, b = normalize_mode(a), normalize_mode(b)
    return a if _RANK[a] <= _RANK[b] else b


# ---------------------------------------------------------------- MCP

_MCP_RISKY_NAME = re.compile(
    r"(^|[_\-.])(delete|del|remove|rm|drop|destroy|purge|truncate|wipe|erase|kill|terminate|"
    r"revoke|uninstall|reset|shutdown|format)([_\-.]|$)", re.I)


def mcp_tool_name(fn_name: str) -> str:
    """mcp__<server>__<tool> → <tool> (pass the original tool name directly when the caller has it)."""
    if fn_name.startswith("mcp__"):
        parts = fn_name.split("__", 2)
        if len(parts) == 3 and parts[2]:
            return parts[2]
    return fn_name


def mcp_is_readonly(annotations: dict | None) -> bool:
    return bool((annotations or {}).get("readOnlyHint") is True)


def mcp_risk(tool_name: str, annotations: dict | None) -> str | None:
    """Whether an MCP tool needs approval in smart mode: returns the reason or None.
    tool_name must be the tool's name on the MCP server (without the mcp__<server>__ prefix), so a server name (e.g. del) cannot cause a false match."""
    ann = annotations or {}
    if ann.get("readOnlyHint") is True:
        return None
    if ann.get("destructiveHint") is True:
        return "The MCP tool is marked as destructive (destructiveHint)"
    if ann.get("destructiveHint") is False:
        return None
    if _MCP_RISKY_NAME.search(tool_name or ""):
        return "The MCP tool is not marked read-only, and its name suggests it deletes or removes data"
    return None


# ---------------------------------------------------------------- shell classifier

_WRAPPERS = {"nohup", "time", "env", "command", "exec", "nice", "ionice", "stdbuf", "builtin", "xargs"}
_SYSTEM_DIRS = ("/etc", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/sys", "/proc",
                "/dev", "/var/lib", "/root", "/opt")
_PKG_REMOVE = re.compile(r"^(remove|purge|autoremove|uninstall|erase|del)$")


def _segments(cmd: str) -> list[str]:
    # split into segments on command separators: ; && || | & newline, subshells $( ) and backticks
    return [s for s in re.split(r"\|\||&&|[;\n|&`]|\$\(|[()]", cmd) if s.strip()]


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg, comments=True)
    except ValueError:
        return seg.split()


def _strip_prefix(words: list[str]) -> list[str]:
    """Strip leading environment variable assignments and harmless wrappers (nohup, env, time…)."""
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
    """Whether a path points outside the workspace (absolute path, home directory, parent directory, environment variable)."""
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
        return "shell:sudo", f"Uses {prog} to gain administrator privileges"
    if prog == "su":
        return "shell:sudo", "Uses su to switch users"
    if prog == "rm":
        recursive = "r" in fl.lower() or "--recursive" in longs
        if any(t in ("/", "/*", "~", "~/", "*", ".", "..") for t in targets) and recursive:
            return "shell:rm", "Recursively deletes the root directory, the home directory, or a whole directory"
        if any(_outside(t) for t in targets):
            return "shell:rm", "Deletes a path outside the workspace"
        if recursive and any(_has_glob(t) for t in targets):
            return "shell:rm", "Recursive delete with a wildcard"
        if "--no-preserve-root" in longs:
            return "shell:rm", "rm --no-preserve-root"
        return None
    if prog in ("rmdir", "shred", "unlink", "wipefs") and any(_outside(t) for t in targets):
        return "shell:rm", f"{prog} on a path outside the workspace"
    if prog == "shred":
        return "shell:rm", "shred irreversibly wipes files"
    if prog.startswith("mkfs") or prog in ("fdisk", "sfdisk", "parted", "mkswap", "wipefs"):
        return "shell:disk", f"{prog} modifies disks or partitions"
    if prog == "dd" and any(a.startswith(("if=", "of=")) for a in args):
        return "shell:disk", "dd reads and writes devices or files directly"
    if prog in ("shutdown", "reboot", "halt", "poweroff"):
        return "shell:power", f"{prog} shuts down or reboots the machine"
    if prog in ("init", "telinit") and targets[:1] in (["0"], ["6"]):
        return "shell:power", "init 0/6 shuts down or reboots the machine"
    if prog == "systemctl" and targets[:1] and targets[0] in (
            "reboot", "poweroff", "halt", "stop", "disable", "mask", "kill", "isolate"):
        return "shell:service", f"systemctl {targets[0]} stops or changes system services"
    if prog in ("pkill", "killall", "killall5"):
        return "shell:kill", f"{prog} kills processes by name"
    if prog == "kill" and (re.search(r"(^|\s)-(9|KILL|SIGKILL)(\s|$)", " ".join(args))
                           or "-1" in targets or "1" in targets or "--" in args):
        return "shell:kill", "kill -9 force-kills processes"
    if prog in ("chmod", "chown", "chgrp"):
        recursive = "R" in fl or "--recursive" in longs
        if any(t == "/" or t == "/*" for t in targets):
            return "shell:chmod", f"{prog} applied to the root directory"
        if recursive and any(_outside(t) for t in targets):
            return "shell:chmod", f"{prog} -R applied to a path outside the workspace"
        if any(_sys_path(t) for t in targets):
            return "shell:chmod", f"{prog} modifies a system directory"
        return None
    if prog in ("pip", "pip3") or (prog.startswith("python") and args[:2] == ["-m", "pip"]):
        sub = targets[1:] if prog.startswith("python") else targets
        sub = [t for t in sub if t != "pip"]
        if sub[:1] == ["uninstall"]:
            return "shell:pkg_remove", "pip uninstall removes packages"
        return None
    if prog in ("apt", "apt-get", "aptitude", "yum", "dnf", "apk", "pacman", "zypper", "brew",
                "snap", "port", "rpm", "dpkg"):
        if targets[:1] and _PKG_REMOVE.match(targets[0]):
            return "shell:pkg_remove", f"{prog} {targets[0]} removes system packages"
        if prog == "pacman" and re.search(r"-R", " ".join(args)):
            return "shell:pkg_remove", "pacman -R removes system packages"
        if prog in ("rpm", "dpkg") and re.search(r"(^|\s)(-e|-r|-P|--erase|--remove|--purge)(\s|$)", " ".join(args)):
            return "shell:pkg_remove", f"{prog} removes system packages"
        return None
    if prog == "git" and targets[:1] == ["push"]:
        if "f" in fl or "--force" in longs or "--force-with-lease" in longs or \
                any(t.startswith("+") for t in targets[1:]) or "--mirror" in longs or "--delete" in longs:
            return "shell:git_force", "git push force-overwrites or deletes a remote branch"
        return None
    if prog in ("tee", "cp", "mv", "ln", "install", "rsync") and any(_sys_path(t) for t in targets):
        return "shell:sys_write", f"{prog} writes to a system directory"
    if prog == "mv" and any(t in ("/", "~", "/*") for t in targets):
        return "shell:rm", "Moves the root or home directory"
    if prog == "sed" and ("i" in fl or any(a.startswith("--in-place") for a in args)) \
            and any(_sys_path(t) for t in targets):
        return "shell:sys_write", "sed -i modifies a system file"
    if prog == "find" and ("-delete" in args or ("-exec" in args and "rm" in args)) \
            and any(_outside(t) for t in targets[:1]):
        return "shell:rm", "find deletes files outside the workspace"
    if prog == "crontab" and "r" in fl:
        return "shell:service", "crontab -r deletes all scheduled jobs"
    if prog in ("iptables", "ip6tables", "nft", "ufw") and ("F" in fl or "flush" in targets or "disable" in targets):
        return "shell:service", f"{prog} flushes firewall rules"
    if prog in ("userdel", "usermod", "useradd", "passwd", "chpasswd", "visudo"):
        return "shell:sudo", f"{prog} modifies system accounts"
    return None


_FORK_BOMB = re.compile(r"(\S+)\s*\(\)\s*\{[^}]*\1\s*\|\s*\1\s*&")
_PIPE_TO_SH = re.compile(
    r"\b(curl|wget|fetch)\b[^|;&\n]*\|\s*(sudo\s+)?(env\s+)?(ba|z|da|k|c)?sh\b|"
    r"\b(curl|wget)\b[^|;&\n]*\|\s*(sudo\s+)?python[0-9.]*\b")
_SH_FROM_NET = re.compile(r"\b(ba|z)?sh\b[^\n]*(<\(|\$\(|`)\s*(curl|wget)\b")
_REDIRECT_SYS = re.compile(r"(^|[^<>&0-9])(\d?>>?|&>>?)\s*['\"]?(/[^\s'\";|&]*)")


def classify_shell(command: str) -> tuple[str, str] | None:
    """Whether a shell command is high risk: returns (category, reason) or None. Only the command position counts, so `echo sudo` does not."""
    cmd = command or ""
    if not cmd.strip():
        return None
    if _FORK_BOMB.search(cmd):
        return "shell:forkbomb", "fork bomb (exhausts system resources)"
    if _PIPE_TO_SH.search(cmd) or _SH_FROM_NET.search(cmd):
        return "shell:pipe_sh", "Downloads content from the network and pipes it straight into a shell"
    for m in _REDIRECT_SYS.finditer(cmd):
        path = m.group(3)
        if _sys_path(path) and not path.startswith(("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/")):
            return "shell:sys_write", f"Redirects output into system path {path}"
    for seg in _segments(cmd):
        r = _classify_words(_words(seg))
        if r:
            return r
    # nested shells we could not parse (bash -c "...", sh -c '...'): split once more
    for m in re.finditer(r"\b(?:ba|z|da)?sh\s+-c\s+(['\"])(.*?)\1", cmd, re.S):
        r = classify_shell(m.group(2))
        if r:
            return r
    return None


# ---------------------------------------------------------------- Python classifier (best effort)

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
    """Whether Python code contains high-risk operations: shutil.rmtree, deleting absolute paths outside the workspace,
    running dangerous commands via subprocess / os.system, writing to system directories."""
    code = code or ""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    if tree is None:
        if re.search(r"\brmtree\s*\(", code):
            return "python:rmtree", "Uses shutil.rmtree to delete a folder recursively"
        for lit in re.findall(r"[\"']([^\"'\n]{2,300})[\"']", code):
            r = classify_shell(lit)
            if r and re.search(r"\b(subprocess|os\.system|os\.popen)\b", code):
                return "python:" + r[0].split(":", 1)[1], "Python runs a dangerous command: " + r[1]
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _dotted(node.func)
        last = name.rsplit(".", 1)[-1]
        if last == "rmtree":
            return "python:rmtree", "Uses shutil.rmtree to delete a folder recursively"
        if last in _REMOVE_CALLS:
            target = _const_str(node.args[0]) if node.args else None
            if target is None and isinstance(node.func, ast.Attribute):
                target = _const_str(node.func.value)       # Path("/x").unlink()
            if target is not None and _outside(target):
                return "python:remove", f"Deletes path outside the workspace: {target}"
        if last in _SHELL_CALLS and (name.startswith(("os.", "subprocess.", "commands.", "pty."))
                                     or name in _SHELL_CALLS):
            if node.args:
                cmd = _cmd_from_arg(node.args[0])
                if cmd:
                    r = classify_shell(cmd)
                    if r:
                        return "python:" + r[0].split(":", 1)[1], "Python runs a dangerous command: " + r[1]
        if last in ("chmod", "chown") and node.args:
            target = _const_str(node.args[0])
            if target is not None and (target == "/" or _sys_path(target)):
                return "python:chmod", f"Changes permissions of system path {target}"
        if name in ("open", "io.open") and node.args:
            target = _const_str(node.args[0])
            mode = _const_str(node.args[1]) if len(node.args) > 1 else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode = _const_str(kw.value)
            if target and _sys_path(target) and mode and any(c in mode for c in "wax+"):
                return "python:sys_write", f"Writes system file {target}"
    return None


# ---------------------------------------------------------------- overall decision

def builtin_risk(name: str, args: dict, workspace: str | None = None,
                 cwd: str = "") -> tuple[str, str] | None:
    """Whether a built-in tool needs approval in smart mode: returns (category, reason) or None."""
    args = args if isinstance(args, dict) else {}
    if name == "run_shell":
        return classify_shell(str(args.get("command") or ""))
    if name == "run_python":
        return classify_python(str(args.get("code") or ""))
    if name == "http_request":
        m = str(args.get("method") or "GET").upper()
        if m in RISKY_HTTP_METHODS:
            return f"http:{m}", f"An HTTP {m} request may modify remote data"
        return None
    if name == "memory_delete":
        return "memory_delete", "Deletes a long-term memory"
    if name == "delete_file":
        if args.get("recursive"):
            return "delete_file:dir", "Deletes a folder recursively"
        p = str(args.get("path") or "")
        if _has_glob(p):
            return "delete_file:dir", "Deletes multiple files"
        if workspace:
            try:
                import tools as _tools
                import wsfs as _wsfs
                full = _tools.resolve_path(workspace, cwd, p)
                _fs = _wsfs.fs_for(workspace)
                if _fs.isdir(full) and not _fs.islink(full):
                    return "delete_file:dir", "Deletes a folder"
            except Exception:  # noqa: BLE001
                pass
        return None
    return None


def readonly_refusal(name: str, args: dict, *, is_mcp: bool = False,
                     annotations: dict | None = None) -> str | None:
    """Whether this call must be refused in read-only mode: returns the error message for the LLM, or None."""
    if is_mcp:
        if mcp_is_readonly(annotations):
            return None
        return f"The permission mode is read-only: MCP tool {name} is not marked read-only (readOnlyHint), so it was refused. Use only read tools, or ask the user to switch the permission mode."
    if name not in READONLY_TOOLS:
        return f"The permission mode is read-only: tool {name} modifies files or data or runs code, so it was refused. Use only read tools, or ask the user to switch the permission mode."
    if name == "http_request":
        m = str((args or {}).get("method") or "GET").upper()
        if m not in SAFE_HTTP_METHODS:
            return f"The permission mode is read-only: http_request only allows GET / HEAD; {m} was refused."
    return None


def offered_in_readonly(name: str, *, is_mcp: bool = False, annotations: dict | None = None) -> bool:
    if is_mcp:
        return mcp_is_readonly(annotations)
    return name in READONLY_TOOLS


def offered_in_mode(mode: str, name: str, *, is_mcp: bool = False,
                    annotations: dict | None = None) -> bool:
    """Whether this mode offers the tool to the model (readonly / plan offer read-only tools only; exit_plan_mode only in plan)."""
    mode = normalize_mode(mode)
    if not is_mcp and name == PLAN_TOOL:
        return mode == "plan"
    if mode in READONLY_LIKE:
        return offered_in_readonly(name, is_mcp=is_mcp, annotations=annotations)
    return True


MCP_READONLY_UNTRUSTED = ("Read-only mode: this MCP tool claims to be read-only (readOnlyHint), but annotations are only hints from the server, "
                          "not a security guarantee. \"Trust read-only hints\" is not enabled for this server, so it needs your approval")


def evaluate(mode: str, name: str, args: dict, *, is_mcp: bool = False,
             annotations: dict | None = None, workspace: str | None = None, cwd: str = "",
             mcp_tool: str | None = None, mcp_trusted: bool = False):
    """Returns ("allow", None) / ("deny", message) / ("ask", (category, reason)).

    mcp_tool: the original tool name on the MCP server (risky-name checks look only at it);
    mcp_trusted: whether the user turned on "trust read-only hints" for that server."""
    mode = normalize_mode(mode)
    if not is_mcp and name == PLAN_TOOL:
        if mode == "plan":
            return "allow", None
        return "deny", "exit_plan_mode is only available in plan mode."
    if mode == "root":
        return "allow", None
    if mode in READONLY_LIKE:
        msg = readonly_refusal(name, args, is_mcp=is_mcp, annotations=annotations)
        if msg and mode == "plan":
            msg = msg.replace("The permission mode is read-only", "Plan mode is active (read-only until the plan is approved)")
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


DENIED_MESSAGE = ("The user denied this operation ({reason}). Do not try again in the same or a similar way; "
                  "use a safer approach, or explain why to the user and ask first.")


def prompt_note(mode: str) -> str:
    mode = normalize_mode(mode)
    if mode == "plan":
        return ("Permission mode: 📝 plan. You may only explore and research (search, read, query); you must not modify files, "
                "run code, or change any data. When you are ready, present your plan with exit_plan_mode.")
    if mode == "readonly":
        return "Permission mode: 👁 read-only. You may only search, read and query; you cannot write or delete files, run code, or change any data. If a change is needed, explain it to the user."
    if mode == "root":
        return "Permission mode: ⚡ root. Every tool runs immediately without asking the user, so be especially careful before acting."
    return ("Permission mode: 🧠 smart. Normal operations run automatically; high-risk operations such as deleting files outside the workspace, sudo, or force-pushing first ask the user for approval. "
            "If one is denied, take another approach or ask the user.")

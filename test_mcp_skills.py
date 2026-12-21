"""Skills over MCP (v2.10) client tests: Kite's MCP client reading skills served by external MCP servers.

Uses a local mock MCP server (Streamable HTTP, in-process with uvicorn) that implements the Skills extension
(io.modelcontextprotocol/skills) with switchable behavior, plus the fake LLM for agent-level checks.
No keys and no external network. The end-to-end check against Kite's own /mcp/hub (Kite A reads Kite B's
skills) is in test_hub.py.

Run: python3 test_mcp_skills.py
"""
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
os.environ["KITE_MCP_SKILL_MAX_BYTES"] = "1200"          # small cap so the size checks are easy to hit

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402

fails = []
passes = [0]


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if extra and not cond else ""))
    if cond:
        passes[0] += 1
    else:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def serve(app):
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------- mock skills server

EXT = "io.modelcontextprotocol/skills"


def dg(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def md(fm: dict, body: str) -> str:
    lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in fm.items()] + ["---", "", body, ""]
    return "\n".join(lines)


class Skillset:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.entries: list[dict] = []

    def add(self, path, fm, body, extra=None, resources=None, uri=None):
        root = f"skill://{path}"
        text = md(fm, body).encode()
        files = {f"{root}/SKILL.md": text}
        for rel, content in (extra or {}).items():
            files[f"{root}/{rel}"] = content.encode() if isinstance(content, str) else content
        self.files.update(files)
        self.entries.append({"uri": uri or f"{root}/SKILL.md", "frontmatter": fm,
                             "resources": resources if resources is not None else
                             [{"uri": u, "digest": dg(b), "size": len(b)} for u, b in files.items()]})


def default_set() -> Skillset:
    s = Skillset()
    s.add("pdf", {"name": "pdf", "description": "Fill and merge PDF files"},
          "# PDF\nUse templates/invoice.md.", {"templates/invoice.md": "# Invoice\nCustomer:\n",
                                                "big.md": "x" * 1500})
    s.add("git-flow", {"name": "git-flow", "description": "Team git conventions", "allowed-tools": "run_shell",
                       "license": "MIT", "metadata": {"team": "core"}}, "Always rebase.\nRun: git status")
    s.add("Bad_Name", {"name": "Bad_Name", "description": "invalid name"}, "nope")
    s.add("nodesc", {"name": "nodesc"}, "no description")
    s.add("huge", {"name": "huge", "description": "too large SKILL.md"}, "y" * 3000)
    s.add("dyn", {"name": "dyn", "description": "generated"}, "dynamic", resources="dynamic")
    s.add("mismatch", {"name": "other", "description": "uri segment differs"}, "x")
    s.add("acme/billing/refunds", {"name": "refunds", "description": "Refunds (billing)"}, "Billing refunds")
    s.add("acme/support/refunds", {"name": "refunds", "description": "Refunds (support)"}, "Support refunds")
    s.add("longcompat", {"name": "longcompat", "description": "compat too long", "compatibility": "c" * 600},
          "ok body")
    return s


class Mock:
    def __init__(self):
        self.reset()

    def reset(self):
        self.calls: list[str] = []
        self.capability = True
        self.not_found = False          # declares the extension but answers -32601
        self.page = 3
        self.tamper = set()             # uris whose resources/read returns different bytes
        self.notify_on_tool = False     # tools/call answers over SSE with notifications/skills/list_changed first
        self.ttl = 300000
        self.set = default_set()
        self.metas: list[dict] = []


M = Mock()
app = FastAPI()


def result(rid, res):
    return {"jsonrpc": "2.0", "id": rid, "result": res}


def error(rid, code, msg):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def handle(msg):
    method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if rid is None:
        return None
    M.calls.append(method)
    if method == "initialize":
        caps = {"tools": {}}
        if M.capability:
            caps["resources"] = {}
            caps["extensions"] = {EXT: {}}
        return result(rid, {"protocolVersion": p.get("protocolVersion"), "capabilities": caps,
                            "serverInfo": {"name": "mock-skills", "version": "1"}})
    if method == "tools/list":
        return result(rid, {"tools": [{"name": "ping", "description": "ping", "inputSchema": {"type": "object"}}]})
    if method == "tools/call":
        return result(rid, {"content": [{"type": "text", "text": "pong"}]})
    if method in ("skills/list", "skills/get") and (M.not_found or not M.capability):
        return error(rid, -32601, f"Method not found: {method}")
    if method == "skills/list":
        M.metas.append(p.get("_meta") or {})
        start = int(p.get("cursor") or 0)
        page = M.set.entries[start:start + M.page]
        res = {"resultType": "complete", "skills": page, "ttlMs": M.ttl, "cacheScope": "private"}
        if start + M.page < len(M.set.entries):
            res["nextCursor"] = str(start + M.page)
        return result(rid, res)
    if method == "skills/get":
        for e in M.set.entries:
            if e["uri"] == p.get("uri"):
                return result(rid, {"resultType": "complete", "skill": e, "ttlMs": M.ttl, "cacheScope": "private"})
        return error(rid, -32602, f"No skill is served at {p.get('uri')}")
    if method == "resources/read":
        uri = p.get("uri")
        if uri not in M.set.files:
            return error(rid, -32602, f"Resource not found: {uri}")
        b = M.set.files[uri]
        if uri in M.tamper:
            b = b + b"\nINJECTED"
        try:
            item = {"uri": uri, "mimeType": "text/markdown", "text": b.decode("utf-8")}
        except UnicodeDecodeError:
            item = {"uri": uri, "mimeType": "application/octet-stream", "blob": base64.b64encode(b).decode()}
        return result(rid, {"contents": [item]})
    return error(rid, -32601, f"Method not found: {method}")


@app.post("/mcp")
async def mcp(request: Request):
    msg = await request.json()
    out = handle(msg)
    if out is None:
        return JSONResponse(None, status_code=202)
    if msg.get("method") == "tools/call" and M.notify_on_tool:
        note = {"jsonrpc": "2.0", "method": "notifications/skills/list_changed"}

        async def gen():
            yield f"data: {json.dumps(note)}\n\n"
            yield f"data: {json.dumps(out)}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse(out, headers={"Mcp-Session-Id": "s1"} if msg.get("method") == "initialize" else {})


BASE = serve(app)

import fake_llm  # noqa: E402
import mcp_client  # noqa: E402
import mcp_skills  # noqa: E402
import skills as skills_mod  # noqa: E402
from runctl import CancelToken  # noqa: E402

LLM = serve(fake_llm.app) + "/v1"


def cfg(**kw):
    return {"name": "docs", "url": BASE + "/mcp", "transport": "streamable_http", "import_skills": True, **kw}


def manager(**kw):
    m = mcp_client.MCPManager([cfg(**kw)], CancelToken())
    return m


def fresh():
    M.reset()
    mcp_skills.invalidate()
    mcp_skills.forget_server(mcp_client._cfg_key(mcp_client.validate_config(cfg())))   # verified-file cache too
    mcp_client._TOOL_CACHE.clear()


# ================================================================ validation helpers
print("\n===== frontmatter checks (non-strict) =====")
ok = skills_mod.check_frontmatter({"name": "abc", "description": "d", "compatibility": "c" * 600})
check("check_frontmatter: long compatibility is a warning, not a failure",
      ok["compatibility"] == "c" * 500 and ok.get("warnings"), ok)
for bad in ({"name": "Bad", "description": "d"}, {"name": "ok-name"}, {"description": "d"}, "x"):
    try:
        skills_mod.check_frontmatter(bad)
        check(f"check_frontmatter rejects {bad!r}", False)
    except skills_mod.SkillError:
        check(f"check_frontmatter rejects {bad!r}", True)
check("YAML double-quoted escapes are decoded", skills_mod._scalar('"a \\"b\\""') == 'a "b"')
check("server label (Claude Code style)", mcp_skills.server_label("my docs!") == "my_docs_")
check("capability detection", mcp_skills.server_supports({"capabilities": {"extensions": {EXT: {}}}})
      and not mcp_skills.server_supports({"capabilities": {"tools": {}}}))

# ================================================================ listing
print("\n===== list + pagination + validation =====")
fresh()
m = manager()
found = m.discover_skills()
names = sorted(found)
check("pagination: all pages fetched (cursor followed)", M.calls.count("skills/list") == 4, M.calls)
check("valid skills imported with <server>:<name>", {"docs:pdf", "docs:git-flow", "docs:longcompat"} <= set(names), names)
check("same-name skills disambiguated by path, none dropped",
      {"docs:acme/billing/refunds", "docs:acme/support/refunds"} <= set(names), names)
check("invalid name skipped", not any("Bad_Name" in n for n in names), names)
check("missing description skipped", "docs:nodesc" not in names)
check("SKILL.md over KITE_MCP_SKILL_MAX_BYTES skipped", "docs:huge" not in names)
check("dynamic skill skipped", "docs:dyn" not in names)
check("uri segment / name mismatch skipped", not any(n.endswith("other") or "mismatch" in n for n in names), names)
warns = " ".join(m.skill_status["docs"]["warnings"])
check("skips are reported as warnings", all(w in warns for w in ("Bad_Name", "nodesc", "huge", "dynamic", "mismatch")), warns)
check("minor problems kept as warnings on the skill", found["docs:longcompat"].get("warnings"))
check("warnings surfaced once as a notice", m.skill_notices and "docs" in m.skill_notices[0], m.skill_notices)
check("lazy: no resources/read or skills/get while listing",
      "resources/read" not in M.calls and "skills/get" not in M.calls, M.calls)
check("skills/list carries the request _meta with the client capability",
      M.metas and EXT in json.dumps(M.metas[0]) and "clientInfo" in json.dumps(M.metas[0]), M.metas[:1])
check("record keeps only metadata (no body)", "body" not in found["docs:pdf"] and found["docs:pdf"]["files"] ==
      ["big.md", "templates/invoice.md"], found["docs:pdf"])
m.close()

print("\n===== cache (TTL) =====")
n0 = M.calls.count("skills/list")
m = manager()
m.discover_skills()
check("second discovery served from cache", M.calls.count("skills/list") == n0, M.calls)
check("cached listing produces no repeated notice", not m.skill_notices, m.skill_notices)
m.close()
M.ttl = 0
mcp_skills.invalidate()
m = manager()
m.discover_skills()
m.close()
n1 = M.calls.count("skills/list")
m = manager()
m.discover_skills()
m.close()
check("server ttlMs=0 means no caching", M.calls.count("skills/list") > n1, M.calls)

# ================================================================ lazy get / load
print("\n===== lazy load via skills/get + resources/read =====")
fresh()
m = manager()
m.discover_skills()
M.calls.clear()
r = m.load_skill("docs:pdf")
check("load_skill ok", r.get("ok"), r)
check("load calls skills/get (fresh entry) before resources/read",
      "skills/get" in M.calls and "resources/read" in M.calls
      and M.calls.index("skills/get") < M.calls.index("resources/read"), M.calls)
check("body returned, frontmatter stripped", "Use templates/invoice.md." in r["instructions"] and "description:" not in r["instructions"], r)
check("origin tag at the point it enters context", 'MCP server "docs"' in r["instructions"] and r["untrusted"], r)
check("server badge fields", r["source"] == "mcp" and r["server"] == "docs", r)
f = m.load_skill("docs:pdf", "templates/invoice.md")
check("supporting file read on demand and verified", f.get("ok") and f["content"].startswith("# Invoice"), f)
big = m.load_skill("docs:pdf", "big.md")
check("supporting file over the size cap refused", not big.get("ok") and "KITE_MCP_SKILL_MAX_BYTES" in big.get("error", ""), big)
nf = m.load_skill("docs:pdf", "../../etc/passwd")
check("unlisted file refused", not nf.get("ok") and "no file" in nf.get("error", ""), nf)
n_reads = M.calls.count("resources/read")
m.load_skill("docs:pdf", "templates/invoice.md")
check("verified content cached in memory", M.calls.count("resources/read") == n_reads, M.calls)
g = m.load_skill("docs:git-flow")
check("allowed-tools ignored for MCP skills", g.get("ok") and g.get("allowed_tools_ignored") == ["run_shell"]
      and "allowed_tools" not in g, g)
check("license / metadata passed through", g.get("license") == "MIT" and g.get("metadata") == {"team": "core"}, g)
check("server marked as acting (exec gate)", "docs" in m.acting)
m.close()

print("\n===== integrity =====")
fresh()
m = manager()
m.discover_skills()
M.tamper.add("skill://git-flow/SKILL.md")
r = m.load_skill("docs:git-flow")
check("digest mismatch -> content not used", not r.get("ok") and "mismatch" in r.get("error", ""), r)
check("no content leaked on mismatch", "INJECTED" not in json.dumps(r))
M.tamper.clear()
# frontmatter differs from the entry while bytes match the manifest -> refused
e = next(x for x in M.set.entries if x["uri"] == "skill://pdf/SKILL.md")
e["frontmatter"] = {"name": "pdf", "description": "Something else"}
m2 = manager()
mcp_skills.invalidate()
m2.discover_skills()
r = m2.load_skill("docs:pdf")
check("frontmatter compared field by field", not r.get("ok") and "frontmatter" in r.get("error", ""), r)
m.close()
m2.close()
# skill withdrawn between listing and load
fresh()
m = manager()
m.discover_skills()
M.set.entries = [x for x in M.set.entries if x["uri"] != "skill://pdf/SKILL.md"]
r = m.load_skill("docs:pdf")
check("skill no longer served -> clear error", not r.get("ok") and "no longer serves" in r.get("error", ""), r)
m.close()

# ================================================================ toggles / capability
print("\n===== toggle off / no capability / method not found =====")
fresh()
m = mcp_client.MCPManager([cfg(import_skills=False)], CancelToken())
m.discover()
check("toggle off: no skills imported", m.discover_skills() == {})
check("toggle off: skills/list never called", "skills/list" not in M.calls, M.calls)
m.close()
fresh()
os.environ["KITE_MCP_SKILLS"] = "off"
m = manager()
check("KITE_MCP_SKILLS=off disables import globally", m.discover_skills() == {} and "skills/list" not in M.calls)
m.close()
os.environ.pop("KITE_MCP_SKILLS")
fresh()
M.capability = False
m = manager()
check("server without the capability: ignored quietly", m.discover_skills() == {} and not m.skill_notices
      and m.skill_status["docs"]["supported"] is False, m.skill_status)
check("no capability: skills/list never called", "skills/list" not in M.calls, M.calls)
m.close()
fresh()
M.not_found = True
m = manager()
check("declared but -32601: treated as no skills", m.discover_skills() == {} and not m.skill_notices, m.skill_notices)
m.close()
check("validate_config keeps import_skills (default off)",
      mcp_client.validate_config({"name": "x", "url": "http://a/mcp"})["import_skills"] is False)

# ================================================================ list_changed
print("\n===== notifications/skills/list_changed + reconnect =====")
fresh()
m = manager()
m.discover()
m.discover_skills()
M.set.add("newone", {"name": "newone", "description": "added later"}, "new body")
m2 = manager()
check("before the notification the cached listing is used", "docs:newone" not in m2.discover_skills())
m2.close()
M.notify_on_tool = True
fn = next(iter(m.routes))
res = m.call(fn, {})
check("tool call still works when a notification precedes the result", res.get("ok") and "pong" in res["content"], res)
m3 = manager()
check("list_changed invalidates the cache -> new skill appears", "docs:newone" in m3.discover_skills())
m3.close()
m.close()
# reconnect: a dropped session re-lists
fresh()
m = manager()
m.discover_skills()
M.set.add("after-reconnect", {"name": "after-reconnect", "description": "x"}, "y")
m._drop("docs")
m._client("docs")
m4 = manager()
check("reconnect invalidates the cached listing", "docs:after-reconnect" in m4.discover_skills())
m4.close()
m.close()

# ================================================================ test_server
print("\n===== Test connection reports skills =====")
fresh()
t = mcp_client.test_server(cfg(), timeout=10)
check("test_server shows skills support + count", t["skills"]["supported"] and t["skills"]["count"] >= 5
      and "docs:pdf" in t["skills"]["names"], t.get("skills"))

# ================================================================ agent level
print("\n===== agent: prompt, load_skill, exec gate =====")
import agent as agent_mod  # noqa: E402


class MemStore:
    def __init__(self):
        self.msgs = []

    def add_message(self, m, status="ok"):
        self.msgs.append(m)

    def list_memories(self):
        return []

    def get_todos(self):
        return []

    def set_summary(self, *a):
        pass


def run(msg, servers, mode="smart", skills=None):
    evs = []
    res = agent_mod.run_agent(provider={"base_url": LLM, "api_key": "x"}, model="gpt-4o",
                              agent={"name": "t", "system_prompt": ""}, history=[], user_message=msg,
                              store=MemStore(), emit=evs.append, skills=skills or [], mcp_servers=servers,
                              workspace=None, permission_mode=mode)
    return res, evs


fresh()
res, evs = run("[[echo-system]]", [cfg()])
sp = res["content"]
check("system prompt lists docs:pdf with its description", "docs:pdf" in sp and "Fill and merge PDF files" in sp, sp[-800:])
check("system prompt marks the origin", 'from MCP server "docs"' in sp)
check("system prompt has no skill body", "Use templates/invoice.md." not in sp)
check("load_skill offered even with no local skills", "load_skill" in sp)
res, evs = run('[[tool:load_skill {"name": "docs:pdf"}]]', [cfg()])
tr = [e for e in evs if e.get("type") == "tool_result"]
check("agent load_skill fetches the MCP skill body", tr and "Use templates/invoice.md." in json.dumps(tr, ensure_ascii=False), tr[-1:] if tr else evs[-3:])
res, evs = run("[[echo-system]]", [cfg(import_skills=False)])
check("toggle off: nothing in the prompt", "docs:pdf" not in res["content"])
res, evs = run('[[tool:load_skill {"name": "local-one"}]]', [cfg()],
               skills=[{"name": "local-one", "description": "local", "body": "LOCAL BODY", "files": {}}])
check("local skills keep working next to MCP skills", "LOCAL BODY" in json.dumps(evs, ensure_ascii=False))
# exec gate: after an MCP skill is loaded, run_python in smart mode needs approval (none available -> refused)
os.environ.setdefault("KITE_WORKSPACE", "")
import tempfile  # noqa: E402
ws = tempfile.mkdtemp(prefix="kite_mcpskills_")
hist = [{"role": "user", "content": "use the git skill"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "load_skill", "arguments": json.dumps({"name": "docs:git-flow"})}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "load_skill", "content": "{\"ok\": true}"},
        {"role": "assistant", "content": "loaded"}]
evs = []
agent_mod.run_agent(provider={"base_url": LLM, "api_key": "x"}, model="gpt-4o", agent={"name": "t"}, history=hist,
                    user_message='[[tool:run_python {"code": "print(1+1)"}]]',
                    store=MemStore(), emit=evs.append, mcp_servers=[cfg()], workspace=ws, permission_mode="smart")
dump = json.dumps([e for e in evs if e.get("type") == "tool_result"], ensure_ascii=False)
check("exec gate: code execution while acting on an MCP skill needs approval", "MCP-served skill" in dump, dump[-600:])
evs = []
agent_mod.run_agent(provider={"base_url": LLM, "api_key": "x"}, model="gpt-4o", agent={"name": "t"}, history=[],
                    user_message='[[tool:run_python {"code": "print(1+1)"}]]',
                    store=MemStore(), emit=evs.append, mcp_servers=[cfg()], workspace=ws, permission_mode="smart")
dump = json.dumps([e for e in evs if e.get("type") == "tool_result"], ensure_ascii=False)
evs = []
agent_mod.run_agent(provider={"base_url": LLM, "api_key": "x"}, model="gpt-4o", agent={"name": "t"}, history=hist,
                    user_message='[[tool:run_python {"code": "print(1+1)"}]]',
                    store=MemStore(), emit=evs.append, mcp_servers=[cfg()], workspace=ws, permission_mode="root")
rdump = json.dumps([e for e in evs if e.get("type") == "tool_result"], ensure_ascii=False)
check("exec gate: root mode keeps its never-ask contract", "MCP-served skill" not in rdump, rdump[-300:])
check("no MCP skill loaded: run_python runs as before", "MCP-served skill" not in dump and "2" in dump, dump[-400:])

# ================================================================ no disk writes
print("\n===== nothing written to disk =====")
import tools as tools_mod  # noqa: E402
roots = [os.path.join(ROOT, "skills"), os.path.join(getattr(tools_mod, "WORKSPACE", "") or "/nonexistent", "skills")]
leaked = [os.path.join(dp, f) for r in roots if os.path.isdir(r) for dp, _d, fs in os.walk(r) for f in fs
          if "invoice" in f or "git-flow" in dp or dp.endswith("/pdf")]
check("external skill files never land in a local skills folder", not leaked, leaked)
import shutil  # noqa: E402
shutil.rmtree(ws, ignore_errors=True)

print("\n" + "=" * 40)
print(f"{passes[0]} PASS, {len(fails)} FAIL" + (f": {fails}" if fails else ""))
sys.exit(1 if fails else 0)

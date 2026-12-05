"""本機冒煙測試：不需金鑰、不連任何外部服務。

涵蓋：工具、SSRF、Skills 解析、遠端 MCP（Streamable HTTP / SSE / 自動退回）、資料庫、
agent 迴圈（平行工具、重試、停止、上下文摘要、子代理）、
三種部署組合的 Web API：
  1. 瀏覽器模式、無密碼（伺服器不落地、檔案 / 程式工具停用）
  2. 瀏覽器模式、有密碼（每個瀏覽器獨立工作區）
  3. 伺服器模式（Turso；以假的 Turso 連線測試，金鑰遮罩）
LLM 與 MCP 用本機假伺服器（fake_llm.py / mock_mcp.py）。
"""
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="kitetest_")
os.environ["DATA_DIR"] = TMP
os.environ["LIBSQL_PATH"] = os.path.join(TMP, "unit.db")
os.environ["KITE_LLM_RETRY_DELAY"] = "0.01"
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"
for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD", "KITE_USER",
          "KITE_DISABLE_SHELL", "KITE_DISABLE_TOOLS", "KITE_ALLOW_PRIVATE_URLS"):
    os.environ.pop(k, None)

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  → " + str(extra)[:300]) if extra and not cond else ""))
    if not cond:
        fails.append(name)


def section(t):
    print(f"\n===== {t} =====")


# ---------------------------------------------------------------- 假伺服器
import uvicorn  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _serve(app):
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.05)
    return port


import fake_llm  # noqa: E402
import mock_mcp  # noqa: E402

LLM_PORT = _serve(fake_llm.app)
MCP_PORT = _serve(mock_mcp.app)
LLM_BASE = f"http://127.0.0.1:{LLM_PORT}/v1"
MCP_URL = f"http://127.0.0.1:{MCP_PORT}/mcp"
MCP_HDR = {"Authorization": "Bearer t0k"}


def parse_sse(text):
    evs = []
    for block in text.split("\n\n"):
        data = [l[5:].strip() for l in block.split("\n") if l.startswith("data:")]
        if data:
            try:
                evs.append(json.loads("\n".join(data)))
            except json.JSONDecodeError:
                pass
    return evs


def basic(u, p):
    """程式呼叫用 Bearer 密碼（u 已無作用，保留參數相容舊測試）。"""
    return {"Authorization": "Bearer " + p}


def types_of(evs):
    return [e["type"] for e in evs]


# ================================================================ 工具
section("工具")
import tools  # noqa: E402
from runctl import CancelToken  # noqa: E402

check("工具數量 ≥ 20", len(tools.TOOLS) >= 20, len(tools.TOOLS))
check("calc 基本", tools.calculator("(128*45+3600)/8")["result"] == 1170.0)
check("calc 函數", tools.calculator("sqrt(16)+2**3")["result"] == 12)
check("calc div0 攔截", not tools.calculator("1/0")["ok"])
check("未知工具", "未知工具" in tools.run_tool("nope", {}))
R = lambda n, a, ctx=None: json.loads(tools.run_tool(n, a, ctx))  # noqa: E731
check("路徑越界封鎖", not R("write_file", {"path": "../../x", "content": "x"})["ok"])
check("絕對路徑視為工作區內", R("write_file", {"path": "/abs.txt", "content": "a"})["path"] == "abs.txt")
w = R("write_file", {"path": "notes/a.txt", "content": "hi 翼鸢\nline2\n"})
check("寫檔 + 下載連結", w["ok"] and w["download_url"].startswith("/api/files/"), w)
d = R("read_file", {"path": "notes/a.txt"})
check("讀檔", d["ok"] and "hi 翼鸢" in d["content"])
check("列檔", R("list_files", {"path": "notes"})["files"][0]["name"] == "a.txt")
check("edit 唯一取代", R("edit_file", {"path": "notes/a.txt", "old_string": "line2", "new_string": "第二行"})["ok"])
check("edit 找不到", not R("edit_file", {"path": "notes/a.txt", "old_string": "zzz", "new_string": "x"})["ok"])
R("write_file", {"path": "notes/dup.txt", "content": "a a a"})
check("edit 多處需 replace_all", not R("edit_file", {"path": "notes/dup.txt", "old_string": "a", "new_string": "b"})["ok"])
check("edit replace_all", R("edit_file", {"path": "notes/dup.txt", "old_string": "a", "new_string": "b", "replace_all": True})["replacements"] == 3)
check("glob", "notes/a.txt" in R("glob_files", {"pattern": "**/*.txt"})["matches"])
g = R("grep_files", {"pattern": "第二", "path": "."})
check("grep", g["ok"] and g["matches"][0]["file"] == "notes/a.txt" and g["matches"][0]["line"] == 2, g)
check("move", R("move_file", {"source": "notes/dup.txt", "destination": "moved/dup2.txt"})["ok"])
check("move 後存在", R("read_file", {"path": "moved/dup2.txt"})["ok"])
check("delete 非空資料夾需 recursive", not R("delete_file", {"path": "moved"})["ok"])
check("delete recursive", R("delete_file", {"path": "moved", "recursive": True})["ok"])
check("不能刪工作區", not R("delete_file", {"path": "."})["ok"])
os.symlink("/etc", os.path.join(tools.WORKSPACE, "evil"))
check("符號連結越界封鎖", not R("read_file", {"path": "evil/passwd"})["ok"])

os.environ["FAKE_SECRET_TOKEN"] = "s3cr3t"
sh = R("run_shell", {"command": "echo hello; pwd; echo ${FAKE_SECRET_TOKEN:-none}"})
check("run_shell 輸出", sh["ok"] and "hello" in sh["stdout"], sh)
check("run_shell cwd = 工作區", os.path.realpath(tools.WORKSPACE) in sh["stdout"], sh["stdout"])
check("run_shell 不洩漏密鑰環境變數", "s3cr3t" not in sh["stdout"] and "none" in sh["stdout"])
check("run_shell 非 0 結束碼", R("run_shell", {"command": "exit 3"})["exit_code"] == 3)
py = R("run_python", {"code": "import os\nprint(sum(range(10)))\nprint(os.getcwd())"})
check("run_python", py["ok"] and "45" in py["stdout"], py)
big = R("run_python", {"code": "print('x' * 200000)"})
check("輸出截斷", len(json.dumps(big)) <= tools.MAX_RESULT_CHARS + 100 and "省略" in big["stdout"])
check("可選逾時", "超過" in R("run_shell", {"command": "sleep 5", "timeout": 0.5}).get("error", ""))
tok = CancelToken()
ctx = tools.ToolContext(cancel=tok)
threading.Timer(0.5, tok.cancel).start()
t0 = time.time()
res = R("run_shell", {"command": "sleep 30; echo never"}, ctx)
check("停止按鈕會殺掉子行程（不設逾時）", time.time() - t0 < 5 and res.get("cancelled"), res)

check("web_fetch 擋迴路位址", "封鎖" in R("web_fetch", {"url": "http://127.0.0.1:%d/v1/models" % LLM_PORT})["error"])
check("web_fetch 擋中繼資料位址", "封鎖" in R("web_fetch", {"url": "http://169.254.169.254/latest/meta-data"})["error"])
check("web_fetch 擋非 http", "封鎖" in R("web_fetch", {"url": "file:///etc/passwd"})["error"])
check("http_request 擋私有網段", "封鎖" in R("http_request", {"url": "http://10.0.0.1/"})["error"])
check("http_request 擋 IPv6 迴路", "封鎖" in R("http_request", {"url": "http://[::1]/"})["error"])
title, text, links = tools.html_to_text("<html><head><title>標題</title><style>x{}</style></head><body><h1>大</h1><p>段落<a href='/x'>連結</a></p><script>bad()</script></body></html>")
check("html 轉文字", title == "標題" and "段落" in text and "bad()" not in text and links[0][1] == "/x", (title, text))
check("待辦正規化", tools.normalize_todos([{"content": "a", "status": "done"}, "b"])[0]["status"] == "completed")
mems = [{"id": "1", "content": "使用者喜歡喝烏龍茶", "created_at": "1"}, {"id": "2", "content": "住在高雄", "created_at": "2"}]
check("記憶搜尋（中文）", tools.search_memories(mems, "烏龍茶推薦")[0]["id"] == "1")
check("技能未載入時 load_skill 失敗", not R("load_skill", {"name": "x"})["ok"])
sr = tools.search_web("台北 天氣")
check("search_web 結構", sr.get("ok") is not None and ("results" in sr or "error" in sr))
os.environ["KITE_DISABLE_SHELL"] = "1"
off = tools.server_disabled_tools("server", True)
check("KITE_DISABLE_SHELL 停用 shell/python", "run_shell" in off and "run_python" in off and "write_file" not in off)
os.environ.pop("KITE_DISABLE_SHELL")
off = tools.server_disabled_tools("browser", False)
check("瀏覽器模式無密碼停用檔案與執行工具", {"write_file", "run_shell", "read_file"} <= set(off) and "web_fetch" not in off)
check("瀏覽器模式有密碼不停用", not tools.server_disabled_tools("browser", True))
check("agent 工具白名單（萬用字元）", tools.agent_allows(["mcp__gh__*", "calculator"], "mcp__gh__x") and not tools.agent_allows(["calculator"], "run_shell"))
check("enabled_tools=None 表示全部", tools.agent_allows(None, "run_shell"))

# ================================================================ Skills
section("Skills")
import skills as skills_mod  # noqa: E402

sk = skills_mod.parse_skill_md("---\nname: report\ndescription: 寫報告時使用\n---\n# 步驟\n1. 蒐集")
check("解析 SKILL.md", sk["name"] == "report" and sk["description"] == "寫報告時使用" and "蒐集" in sk["body"])
sk2 = skills_mod.parse_skill_md("---\nname: multi\ndescription: >\n  第一行\n  第二行\n---\n本文")
check("多行 description", "第一行" in sk2["description"] and "第二行" in sk2["description"])
try:
    skills_mod.parse_skill_md("---\ndescription: x\n---\nbody")
    ok = False
except skills_mod.SkillError:
    ok = True
check("缺 name 報錯", ok)
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("pack/a/SKILL.md", "---\nname: alpha\ndescription: A\n---\nalpha body")
    z.writestr("pack/a/ref/notes.md", "參考資料")
    z.writestr("pack/a/bin.exe", "MZ")
    z.writestr("pack/b/SKILL.md", "---\nname: beta\ndescription: B\n---\nbeta body")
ZIP_BYTES = buf.getvalue()
zs = skills_mod.parse_zip(ZIP_BYTES)
check("zip 多個 skill", sorted(s["name"] for s in zs) == ["alpha", "beta"])
check("zip 附帶文字檔（不收二進位）", zs[0]["files"] == {"ref/notes.md": "參考資料"}, zs[0]["files"])
try:
    skills_mod.parse_upload("x.zip", b"notzip")
    ok = False
except skills_mod.SkillError:
    ok = True
check("壞 zip 報錯", ok)
os.makedirs(os.path.join(TMP, "skills", "folder-skill", "scripts"))
with open(os.path.join(TMP, "skills", "folder-skill", "SKILL.md"), "w") as f:
    f.write("---\nname: folder-skill\ndescription: 資料夾匯入\n---\n資料夾內容")
with open(os.path.join(TMP, "skills", "folder-skill", "scripts", "run.py"), "w") as f:
    f.write("print(1)")
fs = skills_mod.load_folder(os.path.join(TMP, "skills"))
check("資料夾 skill", fs and fs[0]["name"] == "folder-skill" and "scripts/run.py" in fs[0]["files"])

# ================================================================ MCP
section("遠端 MCP")
import mcp_client  # noqa: E402

for url, tr, expect in [(MCP_URL, "streamable_http", "streamable_http"),
                        (MCP_URL + "?sse=1", "auto", "streamable_http"),
                        (f"http://127.0.0.1:{MCP_PORT}/sse", "sse", "sse"),
                        (f"http://127.0.0.1:{MCP_PORT}/legacy", "auto", "sse")]:
    r = mcp_client.test_server({"name": "mock", "url": url, "transport": tr, "headers": MCP_HDR})
    check(f"MCP 測試連線 {tr} → {expect}", r["ok"] and r["transport"] == expect and len(r["tools"]) == 3, r)
    with mcp_client.MCPClient({"name": "m", "url": url, "transport": tr, "headers": MCP_HDR}) as c:
        out = mcp_client.tool_result_text(c.call_tool("add", {"a": 2, "b": 3}))
        check(f"MCP 呼叫 {tr}", out == {"ok": True, "content": "5"}, out)
try:
    mcp_client.validate_config({"name": "x", "url": "http://a", "transport": "stdio"})
    ok = False
except mcp_client.MCPError:
    ok = True
check("拒絕 stdio", ok)
try:
    mcp_client.validate_config({"name": "x", "command": "npx", "url": "http://a"})
    ok = False
except mcp_client.MCPError:
    ok = True
check("拒絕 command 設定", ok)
try:
    mcp_client.test_server({"name": "x", "url": MCP_URL})
    ok = False
except mcp_client.MCPError as e:
    ok = "401" in str(e)
check("標頭錯誤回 401", ok)
check("標頭文字解析", mcp_client.parse_headers_text("Authorization: Bearer a\nX-A: b") == {"Authorization": "Bearer a", "X-A": "b"})
mgr = mcp_client.MCPManager([{"name": "my mock", "url": MCP_URL, "headers": MCP_HDR},
                             {"name": "dead", "url": "http://127.0.0.1:1/mcp"},
                             {"name": "off", "url": MCP_URL, "enabled": False}], CancelToken())
mgr.discover()
check("MCPManager 工具命名", "mcp__my_mock__echo" in mgr.routes, list(mgr.routes))
check("MCPManager 停用的伺服器不載入", not any(k.startswith("mcp__off") for k in mgr.routes))
check("MCPManager 失敗伺服器記錄錯誤", "dead" in mgr.errors)
check("MCPManager 路由呼叫", mgr.call("mcp__my_mock__echo", {"text": "嗨"})["content"] == "echo:嗨")
mgr.close()
tok = CancelToken()
mgr = mcp_client.MCPManager([{"name": "m", "url": MCP_URL, "headers": MCP_HDR}], tok)
mgr.discover()
threading.Timer(0.4, tok.cancel).start()
t0 = time.time()
try:
    mgr.call("mcp__m__sleep", {"seconds": 20})
    ok = False
except Exception:  # Cancelled
    ok = True
check("MCP 呼叫可被停止（不設逾時）", ok and time.time() - t0 < 5)
mgr.close()

# ================================================================ 資料庫
section("資料庫（本機 sqlite 單元測試 + Turso 協定）")
import db as db_mod  # noqa: E402
from db import DB, DEFAULT_AGENT  # noqa: E402

udb = DB()
udb.create_agent("builtin", DEFAULT_AGENT)
udb.execute("UPDATE agents SET is_builtin = 1 WHERE id='builtin'")
udb.create_agent("a2", {**DEFAULT_AGENT, "name": "客服", "enabled_tools": ["calculator"]})
check("agent enabled_tools 存取", udb.get_agent("a2")["enabled_tools"] == ["calculator"])
udb.update_agent("a2", {"enabled_tools": None})
check("enabled_tools 清為全部", udb.get_agent("a2")["enabled_tools"] is None)
check("find_agent 依名稱", udb.find_agent("客服")["id"] == "a2")
udb.upsert_skill({"name": "s1", "description": "d", "body": "b", "files": {"x.md": "y"}})
check("skill 存取", udb.get_skill("s1")["files"] == {"x.md": "y"})
udb.set_skill_enabled("s1", False)
check("skill 停用", udb.get_skill("s1")["enabled"] is False)
m = udb.add_memory("記住這個", "t")
check("記憶存取", udb.list_memories()[0]["id"] == m["id"] and udb.delete_memory(m["id"]))
udb.create_session("s1", "builtin")
udb.set_session_state("s1", todos=[{"content": "x", "status": "pending"}])
udb.set_session_state("s1", summary="sum", summary_covered=3)
st = udb.get_session_state("s1")
check("session 狀態", st["todos"][0]["content"] == "x" and st["summary_covered"] == 3)
check("金鑰遮罩", db_mod.mask_key("sk-abcdefghijklmnop1234") == "sk-…1234" and db_mod.mask_key("") == "")
pp = db_mod.public_provider({"id": "p", "api_key": "sk-abcdefghijklmnop1234", "timeout": 3})
check("public_provider 不含金鑰", "api_key" not in pp and pp["api_key_masked"] == "sk-…1234" and pp["has_api_key"])
# 舊資料庫升級：沒有 enabled_tools 欄位
old = os.path.join(TMP, "old.db")
cx = sqlite3.connect(old)
cx.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT DEFAULT '', avatar TEXT DEFAULT '', system_prompt TEXT DEFAULT '', temperature REAL DEFAULT 0.7, max_tokens INTEGER DEFAULT 2048, max_iterations INTEGER DEFAULT 8, is_builtin INTEGER DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
cx.commit()
cx.close()
os.environ["LIBSQL_PATH"] = old
DB().create_agent("x", DEFAULT_AGENT)
os.environ["LIBSQL_PATH"] = os.path.join(TMP, "unit.db")
check("舊資料庫自動補欄位", True)

import httpx  # noqa: E402
seen = {}


def _turso_handler(request):
    seen["body"] = json.loads(request.content)
    seen["auth"] = request.headers.get("authorization")
    return httpx.Response(200, json={"results": [{"type": "ok", "response": {"type": "execute", "result": {
        "cols": [{"name": "a"}], "rows": [[{"type": "integer", "value": "7"}]],
        "affected_row_count": 0, "last_insert_rowid": None}}}, {"type": "ok"}]})


tc = db_mod.TursoConnection("libsql://demo.turso.io", "tok")
tc._client = httpx.Client(transport=httpx.MockTransport(_turso_handler), headers={"Authorization": "Bearer tok"})
cur = tc.cursor().execute("SELECT ?", ("x",))
check("Turso HTTP 協定", cur.fetchall() == [(7,)] and seen["body"]["requests"][0]["stmt"]["args"] == [{"type": "text", "value": "x"}]
      and seen["auth"] == "Bearer tok" and tc._endpoint == "https://demo.turso.io/v2/pipeline")

# ================================================================ Agent 迴圈（mock 串流）
section("Agent 迴圈")
import agent as agent_mod  # noqa: E402
import llm  # noqa: E402

_orig_stream = llm.chat_stream
calls = {"n": 0}


def fake_stream(provider, model, messages, tools=None, **kw):
    calls["n"] += 1
    if calls["n"] == 1:
        yield {"type": "delta", "content": "讓我算一下。\n"}
        yield {"type": "tool_calls", "tool_calls": [
            {"id": "c1", "name": "calculator", "arguments": {"expression": "12*34"}},
            {"id": "c2", "name": "calculator", "arguments": {"expression": "1+1"}}]}
        yield {"type": "finish"}
    else:
        yield {"type": "delta", "content": "答案是 408。"}
        yield {"type": "finish"}


llm.chat_stream = fake_stream
udb.create_provider("pv_test", {"name": "Mock", "base_url": "https://example.invalid/v1", "api_key": "sk-test"})
udb.set_default("pv_test", "mock-model")
ag = udb.get_agent("builtin")
evs = list(agent_mod.run_agent_stream(udb, ag, "s1", "12*34 等於幾"))
tp = types_of(evs)
check("事件流（平行工具）", tp.count("tool_call") == 2 and tp.count("tool_result") == 2 and tp[-1] == "done", tp)
check("最終答案存檔", udb.list_messages("s1")[-1]["content"] == "答案是 408。")
hist = agent_mod.db_history(udb, "s1")
amsg = [m for m in hist if m.get("tool_calls")]
check("平行呼叫合併為一則 assistant", len(amsg) == 1 and len(amsg[0]["tool_calls"]) == 2, amsg)
b = agent_mod.build_messages(udb, ag, "s1")
check("build_messages 配對正確", [m["role"] for m in b][-4:] == ["assistant", "tool", "tool", "assistant"], [m["role"] for m in b])
check("自動標題", udb.get_session("s1")["title"].startswith("12*34"))

san = agent_mod.sanitize_history([
    {"role": "user", "content": "q"},
    {"role": "assistant", "content": None, "tool_calls": [{"id": "x1", "function": {"name": "calculator", "arguments": "{}"}}]},
    {"role": "assistant", "content": "⚠️ err", "kite_status": "error"},
    {"role": "tool", "tool_call_id": "orphan", "content": "?"},
    {"role": "user", "content": "q2"}])
check("sanitize 補上缺少的工具結果、移除錯誤與孤兒", [m["role"] for m in san] == ["user", "assistant", "tool", "user"]
      and san[2]["tool_call_id"] == "x1", san)


def mk_store():
    evs = []
    return agent_mod.Store(evs.append), evs


def run_simple(stream_fn, agent_over=None, **kw):
    llm.chat_stream = stream_fn
    store, evs = mk_store()
    res = agent_mod.run_agent(provider={"base_url": "http://x"}, model="m",
                              agent={**DEFAULT_AGENT, **(agent_over or {})}, history=kw.pop("history", []),
                              user_message=kw.pop("msg", "hi"), store=store, emit=evs.append, **kw)
    return res, evs


att = {"n": 0}


def flaky(provider, model, messages, tools=None, **kw):
    att["n"] += 1
    if att["n"] <= 2:
        yield {"type": "delta", "content": "半"}
        raise llm.LLMError("LLM API 錯誤（503）", 503)
    yield {"type": "delta", "content": "好了"}


res, evs = run_simple(flaky)
check("LLM 錯誤自動重試", res["ok"] and types_of(evs).count("retry") == 2 and evs[-1]["type"] == "done", types_of(evs))
check("重試事件帶 discard（已串流的文字作廢）", [e for e in evs if e["type"] == "retry"][0]["discard"] is True)


def unauthorized(provider, model, messages, tools=None, **kw):
    raise llm.LLMError("LLM API 錯誤（401）", 401)
    yield


res, evs = run_simple(unauthorized)
check("401 不重試直接報錯", not res["ok"] and "retry" not in types_of(evs) and evs[-1]["type"] == "error")


def looping(provider, model, messages, tools=None, **kw):
    yield {"type": "tool_calls", "tool_calls": [{"id": f"l{time.time_ns()}", "name": "calculator", "arguments": {"expression": "1"}}]}


res, evs = run_simple(looping, {"max_iterations": 3})
check("最大工具輪數", res["status"] == "max_iterations" and types_of(evs).count("tool_call") == 3)


def blocked_tool(provider, model, messages, tools=None, **kw):
    if messages[-1]["role"] == "tool":
        yield {"type": "delta", "content": messages[-1]["content"]}
        return
    names = {t["function"]["name"] for t in tools or []}
    yield {"type": "delta", "content": ""}
    blocked_tool.names = names
    yield {"type": "tool_calls", "tool_calls": [{"id": "b1", "name": "run_shell", "arguments": {"command": "ls"}}]}


res, evs = run_simple(blocked_tool, {"enabled_tools": ["calculator"]}, workspace=tools.WORKSPACE)
check("agent 白名單只送出允許的工具", blocked_tool.names == {"calculator"}, blocked_tool.names)
check("呼叫未啟用工具會被擋", "未啟用" in [e for e in evs if e["type"] == "tool_result"][0]["output"])


def slow(provider, model, messages, tools=None, cancel=None, **kw):
    for _ in range(100):
        cancel.raise_if()
        time.sleep(0.05)
        yield {"type": "delta", "content": "."}


tok = CancelToken()
threading.Timer(0.3, tok.cancel).start()
res, evs = run_simple(slow, cancel=tok)
check("停止：串流中取消", res["status"] == "cancelled" and evs[-1]["type"] == "cancelled")


def shell_then(provider, model, messages, tools=None, cancel=None, **kw):
    yield {"type": "tool_calls", "tool_calls": [{"id": "s1", "name": "run_shell", "arguments": {"command": "sleep 30"}}]}


tok = CancelToken()
threading.Timer(0.5, tok.cancel).start()
t0 = time.time()
res, evs = run_simple(shell_then, cancel=tok, workspace=tools.WORKSPACE)
msgs_saved = [e["message"] for e in evs if e["type"] == "message"]
check("停止：殺掉執行中的 shell", res["status"] == "cancelled" and time.time() - t0 < 5)
check("停止後工具呼叫仍有配對結果", any(m["role"] == "tool" and m["tool_call_id"] == "s1" for m in msgs_saved))


def sub_flow(provider, model, messages, tools=None, **kw):
    last = messages[-1]
    sysmsg = messages[0]["content"]
    if last["role"] == "tool":
        yield {"type": "delta", "content": "主代理收到：" + last["content"][:200]}
    elif "子代理" in sysmsg:
        yield {"type": "delta", "content": "子任務完成：42"}
    else:
        yield {"type": "tool_calls", "tool_calls": [{"id": "sp1", "name": "spawn_subagent", "arguments": {"task": "算答案"}}]}


res, evs = run_simple(sub_flow)
check("子代理執行並回傳結果", "子任務完成：42" in res["content"], res)


def deep(provider, model, messages, tools=None, **kw):
    names = {t["function"]["name"] for t in tools or []}
    deep.seen.append("spawn_subagent" in names)
    if messages[-1]["role"] == "tool":
        yield {"type": "delta", "content": "ok"}
    elif "spawn_subagent" in names:
        yield {"type": "tool_calls", "tool_calls": [{"id": f"d{len(deep.seen)}", "name": "spawn_subagent", "arguments": {"task": "再往下"}}]}
    else:
        yield {"type": "delta", "content": "最底層"}


deep.seen = []
res, evs = run_simple(deep)
check("子代理層數限制（預設 2 層）", deep.seen[:3] == [True, True, False], deep.seen)

# 上下文摘要
agent_mod.CONTEXT_CHARS = 3000
long_hist = []
for i in range(12):
    long_hist += [{"role": "user", "content": f"問題{i} " + "字" * 300},
                  {"role": "assistant", "content": f"回答{i} " + "答" * 300}]


def count_stream(provider, model, messages, tools=None, **kw):
    count_stream.sizes.append(sum(len(m.get("content") or "") for m in messages))
    count_stream.sys = messages[0]["content"]
    yield {"type": "delta", "content": "ok"}


count_stream.sizes = []
_orig_once = llm.chat_once
llm.chat_once = lambda *a, **k: {"content": "【摘要】討論了 12 個問題"}
res, evs = run_simple(count_stream, history=long_hist, msg="最新問題")
cs = [e for e in evs if e["type"] == "context_summary"]
check("上下文過長自動摘要", cs and cs[0]["covered"] > 0 and "【摘要】" in count_stream.sys, types_of(evs))
check("摘要後送出的內容在預算內", count_stream.sizes[-1] <= 3000 * 1.2, count_stream.sizes)
agent_mod.CONTEXT_CHARS = 120000
llm.chat_once = _orig_once
llm.chat_stream = _orig_stream


# ================================================================ Web：共用
def load_web():
    for mname in ("web",):
        sys.modules.pop(mname, None)
    import web  # noqa: F401
    return sys.modules["web"]


from fastapi.testclient import TestClient  # noqa: E402

PROVIDER = {"base_url": LLM_BASE, "api_key": "sk-fake-1234567890"}


def chat(c, msg, **extra):
    body = {"message": msg, "provider": PROVIDER, "model": "gpt-4o", **extra}
    r = c.post("/api/chat", json=body)
    return r, parse_sse(r.text) if r.status_code == 200 else []


# ================================================================ 瀏覽器模式（無密碼）
section("Web：瀏覽器模式、無密碼")
before = set(os.listdir(TMP))
web = load_web()
c = TestClient(web.app)
check("模式 = browser", web.MODE == "browser" and web.db is None)
h = c.get("/api/health").json()
check("health", h["ok"] and h["mode"] == "browser" and h["auth"] is False and h["workspace"] is False, h)
check("伺服器沒有建立任何資料庫檔", set(os.listdir(TMP)) == before and not os.path.exists(os.path.join(TMP, "local.db")))
check("伺服器模式專用 API 回 409", c.get("/api/agents").status_code == 409 and c.get("/api/providers").status_code == 409)
tl = {t["name"]: t for t in c.get("/api/tools").json()["tools"]}
check("工具清單標示停用", tl["run_shell"]["available"] is False and tl["web_fetch"]["available"] is True)
check("檔案 API 被拒（無密碼）", c.get("/api/files").status_code == 403)
r, _ = chat(c, "hi")
check("開放式瀏覽器模式擋私有網段的供應商網址", r.status_code == 400 and "封鎖" in r.json()["detail"], r.text[:200])
r = c.post("/api/chat", json={"message": "hi", "provider": {"base_url": "http://169.254.169.254/v1"}, "model": "m"})
check("一律擋雲端中繼資料位址", r.status_code == 400)
os.environ["KITE_ALLOW_PRIVATE_URLS"] = "1"
r = c.post("/api/llm/models", json={"base_url": LLM_BASE, "api_key": "x"})
check("無狀態拉取模型", r.status_code == 200 and "gpt-4o" in r.json()["models"], r.text[:200])
r = c.post("/api/llm/test", json={"base_url": LLM_BASE, "api_key": "x", "model": "gpt-4o"})
check("無狀態測試連線", r.json()["ok"] is True, r.text)
r = c.post("/api/llm/models", json={"base_url": LLM_BASE, "api_key": "bad"})
check("拉取模型 401 → 502", r.status_code == 502)
r = c.post("/api/chat", json={"message": "hi", "provider": {"base_url": ""}, "model": "m"})
check("缺供應商 → 400", r.status_code == 400 and "供應商" in r.json()["detail"])

r, evs = chat(c, "你好")
tp = types_of(evs)
check("串流 SSE 標頭", r.headers.get("x-accel-buffering") == "no" and "no-cache" in r.headers.get("cache-control", "")
      and "text/event-stream" in r.headers.get("content-type", ""))
check("逐 token 串流（多個 delta）", tp.count("delta") >= 3 and tp[0] == "run_started" and tp[-1] == "stream_end", tp)
saved = [e["message"] for e in evs if e["type"] == "message"]
check("訊息事件供瀏覽器保存", [m["role"] for m in saved] == ["user", "assistant"] and saved[1]["content"] == "你好，我是假模型。", saved)
check("回應不含 API 金鑰", "sk-fake-1234567890" not in r.text)

history = saved
r, evs = chat(c, '[[tool:calculator {"expression": "6*7"}]] [[tool:calculator {"expression": "1+1"}]]', history=history)
tr = [e for e in evs if e["type"] == "tool_result"]
check("平行工具呼叫（跨 chunk 參數累積）", len(tr) == 2 and any('"result": 42' in e["output"] for e in tr), [e["output"] for e in tr])
check("最後回覆工具結果", any(e["type"] == "done" and "工具結果" in e["content"] for e in evs))
r, evs = chat(c, '[[tool:write_file {"path": "a.txt", "content": "x"}]]')
out = [e for e in evs if e["type"] == "tool_result"][0]["output"]
check("無密碼時 write_file 被擋", "未啟用" in out, out)
r, evs = chat(c, '[[tool:memory_save {"content": "使用者愛喝烏龍茶"}]]')
check("memory_save → memory_saved 事件", any(e["type"] == "memory_saved" for e in evs))
mem = [e for e in evs if e["type"] == "memory_saved"][0]["memory"]
r, evs = chat(c, "[[echo-system]]", memories=[mem])
sysdone = [e for e in evs if e["type"] == "done"][0]["content"]
check("長期記憶注入系統提示", "烏龍茶" in sysdone)
r, evs = chat(c, '[[tool:todo_write {"todos": [{"content": "第一步", "status": "in_progress"}]}]]')
check("todo_write → todos 事件", any(e["type"] == "todos" and e["todos"][0]["content"] == "第一步" for e in evs))
r, evs = chat(c, "[[echo-system]]", todos=[{"content": "既有待辦", "status": "pending"}])
check("待辦注入系統提示", "既有待辦" in [e for e in evs if e["type"] == "done"][0]["content"])
myskill = {"name": "haiku", "description": "寫俳句時使用", "body": "五七五的規則……", "files": {"ex.md": "範例"}}
r, evs = chat(c, "[[echo-system]]", skills=[myskill])
sysp = [e for e in evs if e["type"] == "done"][0]["content"]
check("skill 名稱與描述注入系統提示", "haiku：寫俳句時使用" in sysp and "五七五" not in sysp)
check("資料夾內建 skill 也在清單", "folder-skill" in sysp)
r, evs = chat(c, "[[echo-system]]", builtin_skills_off=["folder-skill"])
check("可關閉內建 skill", "folder-skill" not in [e for e in evs if e["type"] == "done"][0]["content"])
r, evs = chat(c, '[[tool:load_skill {"name": "haiku"}]]', skills=[myskill])
check("load_skill 取得全文", "五七五" in [e for e in evs if e["type"] == "tool_result"][0]["output"])
r, evs = chat(c, '[[tool:load_skill {"name": "haiku", "file": "ex.md"}]]', skills=[myskill])
check("load_skill 讀附帶檔", "範例" in [e for e in evs if e["type"] == "tool_result"][0]["output"])
mcp_cfg = {"name": "mock", "url": MCP_URL, "transport": "auto", "headers": MCP_HDR, "enabled": True}
r, evs = chat(c, '[[tool:mcp__mock__add {"a": 20, "b": 22}]]', mcp_servers=[mcp_cfg])
out = [e for e in evs if e["type"] == "tool_result"]
check("MCP 工具經由 /api/chat 呼叫", out and '"content": "42"' in out[0]["output"], out)
r, evs = chat(c, "hi", mcp_servers=[{"name": "bad", "url": "http://127.0.0.1:1/mcp"}])
check("MCP 伺服器掛掉只顯示提示、對話照常", any(e["type"] == "notice" for e in evs) and any(e["type"] == "done" for e in evs))
r, evs = chat(c, "[[fail2]] 測試重試")
check("/api/chat 自動重試 503", types_of(evs).count("retry") == 2 and any(e["type"] == "done" for e in evs), types_of(evs))
agents_list = [{"id": "ag_helper", "name": "小幫手", "system_prompt": "你是小幫手"}]
r, evs = chat(c, '[[tool:spawn_subagent {"task": "[[count]]", "agent": "小幫手"}]]', agents=agents_list)
out = [e for e in evs if e["type"] == "tool_result"][0]["output"]
check("spawn_subagent 使用指定 agent", '"agent": "小幫手"' in out and "共 2 則訊息" in out, out)
r, evs = chat(c, "[[count]]", history=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
             history_offset=4, summary="先前的摘要")
check("history_offset / summary 被使用", "共 4 則訊息" in [e for e in evs if e["type"] == "done"][0]["content"])
r = c.post("/api/mcp/test", json=mcp_cfg)
check("MCP 測試連線 API", r.json().get("ok") and len(r.json()["tools"]) == 3, r.text[:200])
r = c.post("/api/mcp/test", json={"name": "s", "url": "http://x", "transport": "stdio"})
check("MCP API 拒絕 stdio", r.status_code == 400 and "stdio" in r.json()["detail"])
r = c.post("/api/skills/upload", files={"file": ("p.zip", ZIP_BYTES, "application/zip")})
check("skill 上傳（瀏覽器模式只解析不保存）", r.status_code == 201 and r.json()["stored"] is False and len(r.json()["skills"]) == 2)
r = c.post("/api/skills/parse", json={"content": "---\nname: z\ndescription: d\n---\nbody"})
check("skill 解析 API", r.json()["skill"]["name"] == "z")
r = c.post("/api/skills/parse", json={"content": "no front matter"})
check("skill 解析錯誤 400", r.status_code == 400)
check("內建 skill 列表", c.get("/api/skills").json()["builtin"][0]["name"] == "folder-skill")
web.KEEPALIVE_SEC = 0.2
r, evs = chat(c, '[[tool:mcp__mock__sleep {"seconds": 1}]]', mcp_servers=[mcp_cfg])
check("長時間工具執行期間送出 SSE keepalive", ": keepalive" in r.text)
web.KEEPALIVE_SEC = 15.0

# 停止按鈕：用真正的 uvicorn 伺服器 + httpx 串流（TestClient 會把整個回應緩衝完才回傳）
WEB_PORT = _serve(web.app)
got = {"types": []}
t0 = time.time()
with httpx.Client(timeout=30) as hc:
    with hc.stream("POST", f"http://127.0.0.1:{WEB_PORT}/api/chat",
                   json={"message": "[[slow]]", "provider": PROVIDER, "model": "gpt-4o"}) as resp:
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                for ev in parse_sse(block + "\n\n"):
                    got["types"].append(ev["type"])
                    if ev["type"] == "run_started":
                        run_id = ev["run_id"]
                    if ev["type"] == "delta" and got["types"].count("delta") == 3:
                        got["cancel"] = hc.post(f"http://127.0.0.1:{WEB_PORT}/api/runs/{run_id}/cancel").json()
check("真實 HTTP 逐 token 串流 + 停止按鈕", got.get("cancel", {}).get("ok") is True and "cancelled" in got["types"]
      and got["types"].count("delta") < 50 and time.time() - t0 < 8, got.get("cancel"))
check("不存在的 run 取消回 ok=false", c.post("/api/runs/nope/cancel").json()["ok"] is False)
check("首頁", c.get("/").status_code == 200 and "Kite Agent" in c.get("/").text)
check("favicon", c.get("/favicon.svg").text.lstrip().startswith("<svg"))
check("瀏覽器模式全程未建立資料庫檔", not any(f.endswith(".db") and f not in ("unit.db", "old.db") for f in os.listdir(TMP)))
os.environ.pop("KITE_ALLOW_PRIVATE_URLS")

# ================================================================ 瀏覽器模式（有密碼）
section("Web：瀏覽器模式、有密碼")
os.environ["KITE_PASSWORD"] = "x"   # 單一字元也可以：沒有長度 / 複雜度限制
web = load_web()
c = TestClient(web.app)
check("health 不需密碼", c.get("/api/health").status_code == 200)
check("其他 API 需要密碼", c.get("/api/mode").status_code == 401)
r = c.get("/", follow_redirects=False)
check("未登入首頁轉到登入頁", r.status_code == 303 and r.headers["location"] == "/login")
check("不再出現瀏覽器內建登入框", "www-authenticate" not in {k.lower() for k in c.get("/api/mode").headers})
check("登入頁只有密碼欄", "type=\"password\"" in c.get("/login").text and "username" not in c.get("/login").text.lower())
check("錯誤密碼登入被拒", c.post("/api/login", json={"password": "nope"}).status_code == 401)
r = c.post("/api/login", json={"password": "x"})
check("密碼登入成功並設 HttpOnly Cookie", r.status_code == 200 and "httponly" in r.headers.get("set-cookie", "").lower())
check("Cookie 登入後可用 API", c.get("/api/mode").status_code == 200 and c.get("/").status_code == 200)
check("已登入開登入頁轉回首頁", c.get("/login", follow_redirects=False).status_code == 303)
c.post("/api/logout")
c.cookies.clear()
check("登出後需重新登入", c.get("/api/mode").status_code == 401)
check("錯誤密碼被拒", c.get("/api/mode", headers=basic("u", "wrong")).status_code == 401)
c = TestClient(web.app, headers=basic("任何人", "x"))
mi = c.get("/api/mode").json()
check("單字元密碼可用、工作區啟用", mi["auth"] is True and mi["workspace"] is True and not mi["disabled_tools"], mi)
CID_A, CID_B = "clientA" + os.urandom(8).hex(), "clientB" + os.urandom(8).hex()
r, _ = chat(c, "hi")
check("有密碼時允許私有網段供應商", r.status_code == 200)
check("缺 client_id → 400", c.get("/api/files").status_code == 400)
r = c.post("/api/files/upload", files=[("files", ("報告.txt", "上傳內容".encode(), "text/plain"))],
           data={"client_id": CID_A, "dir": "uploads"})
check("上傳檔案", r.status_code == 201 and r.json()["files"][0]["path"] == "uploads/報告.txt", r.text)
furl = r.json()["files"][0]["url"]
check("下載連結含 client_id", "client_id=" + CID_A in furl)
check("下載檔案", c.get(furl).text == "上傳內容")
check("列出檔案", [f["path"] for f in c.get(f"/api/files?client_id={CID_A}").json()["files"]] == ["uploads/報告.txt"])
check("其他瀏覽器看不到（隔離）", c.get(f"/api/files?client_id={CID_B}").json()["files"] == [])
check("下載路徑越界封鎖", c.get(f"/api/files/../../etc/passwd?client_id={CID_A}").status_code in (403, 404))
r, evs = chat(c, '[[tool:read_file {"path": "uploads/報告.txt"}]]', client_id=CID_A)
check("agent 讀取上傳的檔案", "上傳內容" in [e for e in evs if e["type"] == "tool_result"][0]["output"])
r, evs = chat(c, '[[tool:run_shell {"command": "echo 來自shell > out.txt && cat out.txt"}]]', client_id=CID_A)
out = [e for e in evs if e["type"] == "tool_result"][0]["output"]
check("run_shell 在該瀏覽器的工作區執行", "來自shell" in out, out)
check("產生的檔案可下載", c.get(f"/api/files/out.txt?client_id={CID_A}").status_code == 200)
r, evs = chat(c, '[[tool:write_file {"path": "w.txt", "content": "寫入"}]]', client_id=CID_A)
check("write_file 回傳帶 client_id 的下載連結", "client_id=" + CID_A in [e for e in evs if e["type"] == "tool_result"][0]["output"])
check("刪除檔案 API", c.delete(f"/api/files/w.txt?client_id={CID_A}").json()["ok"])
os.environ.pop("KITE_PASSWORD")

# ================================================================ 伺服器模式（Turso）
section("Web：伺服器模式（Turso）")


class FakeTurso(db_mod.TursoConnection):
    """用 sqlite 模擬 Turso HTTP 回應格式（測試用）。"""

    def __init__(self, url, token, timeout=30.0):
        self._sq = sqlite3.connect(":memory:", check_same_thread=False)
        self._lk = threading.Lock()

    def _run(self, sql, params=()):
        with self._lk:
            try:
                cur = self._sq.execute(sql, params)
            except sqlite3.Error as exc:
                raise db_mod.TursoError(f"Turso SQL 錯誤：{exc}")
            self._sq.commit()
            cols = [{"name": d[0]} for d in (cur.description or [])]
            rows = [[db_mod._to_arg(v) for v in row] for row in cur.fetchall()]
            return {"cols": cols, "rows": rows, "affected_row_count": cur.rowcount,
                    "last_insert_rowid": None}

    def close(self):
        pass


_real_turso = db_mod.TursoConnection
db_mod.TursoConnection = FakeTurso
os.environ["DATABASE_URL"] = "https://demo.turso.io"
os.environ["TURSO_AUTH_TOKEN"] = "tok"
try:
    load_web()
    ok = False
except RuntimeError as exc:
    ok = "KITE_PASSWORD" in str(exc)
check("設定 DATABASE_URL 但沒有 KITE_PASSWORD → 拒絕啟動", ok)
os.environ["KITE_PASSWORD"] = "pw"
web = load_web()
c = TestClient(web.app, headers=basic("u", "pw"))
check("伺服器模式啟動", web.MODE == "server" and web.db.mode == "turso")
_ags = {a["id"]: a for a in web.db.list_agents()}
check("預設代理已建立", all(p["id"] in _ags for p in __import__("db").PRESET_AGENTS) and len(_ags) >= 7, list(_ags))
check("預設代理工具清單", web.db.get_agent("preset-translator")["enabled_tools"] is not None)
web.db.delete_agent("preset-writer")
web._seed_preset_agents()
check("刪掉的預設代理不會再長回來", web.db.get_agent("preset-writer") is None)
check("提示詞不稱繁體", not any("繁體" in p["system_prompt"] + p["description"] for p in __import__("db").PRESET_AGENTS))
check("未授權 401", TestClient(web.app).get("/api/agents").status_code == 401)
h = c.get("/api/health").json()
check("health 伺服器模式", h["mode"] == "server" and h["db"] == "turso" and h["llm_ready"] is False, h)
check("資料夾 skill 已匯入資料庫", web.db.get_skill("folder-skill") is not None)

FULL_KEY = "sk-live-ABCDEFGHIJKLMNOP9876"
r = c.post("/api/providers", json={"name": "假模型", "base_url": LLM_BASE, "api_key": FULL_KEY})
pv = r.json()["provider"]
check("新增供應商回傳遮罩金鑰", r.status_code == 201 and FULL_KEY not in r.text and pv["api_key_masked"] == "sk-…9876", r.text)
check("列表不含完整金鑰", FULL_KEY not in c.get("/api/providers").text)
check("第一個供應商自動設為預設", c.get("/api/default").json()["provider_id"] == pv["id"])
r = c.patch(f"/api/providers/{pv['id']}", json={"name": "改名", "api_key": ""})
check("編輯時金鑰留空＝保留原金鑰", web.db.get_provider(pv["id"])["api_key"] == FULL_KEY and r.json()["provider"]["name"] == "改名")
c.patch(f"/api/providers/{pv['id']}", json={"api_key": "sk-new-key-000000001111"})
check("填新金鑰會更新", web.db.get_provider(pv["id"])["api_key"] == "sk-new-key-000000001111")
c.patch(f"/api/providers/{pv['id']}", json={"clear_api_key": True})
check("可明確清除金鑰", web.db.get_provider(pv["id"])["api_key"] == "")
c.patch(f"/api/providers/{pv['id']}", json={"api_key": FULL_KEY})
check("供應商不再有 timeout 欄位", "timeout" not in c.get("/api/providers").json()["providers"][0])
r = c.post(f"/api/providers/{pv['id']}/models")
check("拉取模型（使用已存金鑰）", r.status_code == 200 and r.json()["count"] > 3)
c.put("/api/default", json={"provider_id": pv["id"], "model": "gpt-4o"})
r = c.post(f"/api/providers/{pv['id']}/test")
check("測試連線", r.json()["ok"] is True and FULL_KEY not in r.text, r.text)
r = c.post("/api/llm/models", json={"provider_id": pv["id"]})
check("無狀態探測可用已存金鑰", r.status_code == 200)
check("llm_ready", c.get("/api/health").json()["llm_ready"] is True)
check("設不存在的供應商被擋", c.put("/api/default", json={"provider_id": "pv_nope", "model": "x"}).status_code == 404)

r = c.post("/api/agents", json={"name": "計算機", "enabled_tools": ["calculator"], "max_iterations": 100})
ag = r.json()["agent"]
check("建立 agent（含工具白名單、高輪數）", r.status_code == 201 and ag["enabled_tools"] == ["calculator"] and ag["max_iterations"] == 100, r.text)
check("重複名稱被擋", c.post("/api/agents", json={"name": "計算機"}).status_code == 400)
check("內建 agent 不可刪", c.delete("/api/agents/builtin").status_code == 400)

r = c.post("/api/chat", json={"agent_id": "builtin", "message": "你好"})
evs = parse_sse(r.text)
sid = evs[0]["session_id"]
check("伺服器模式對話串流", types_of(evs).count("delta") >= 3 and evs[-1]["type"] == "stream_end", types_of(evs))
r = c.post("/api/chat", json={"agent_id": "builtin", "session_id": sid,
                              "message": '[[tool:todo_write {"todos": [{"content": "寫測試", "status": "completed"}]}]]'})
check("待辦寫入資料庫", c.get(f"/api/sessions/{sid}/state").json()["todos"][0]["content"] == "寫測試")
hist = c.get(f"/api/sessions/{sid}/history").json()["messages"]
check("history 端點（OpenAI 格式）", [m["role"] for m in hist][:2] == ["user", "assistant"] and any(m.get("tool_calls") for m in hist))
mm = c.get(f"/api/sessions/{sid}/messages").json()["messages"]
check("舊版 messages 端點相容", any(m.get("tool_name") == "todo_write" and m.get("tool_output") for m in mm))
check("自動標題", any(s["title"] == "你好" for s in c.get("/api/sessions?agent_id=builtin").json()["sessions"]))
r = c.post("/api/chat", json={"agent_id": ag["id"], "message": '[[tool:run_shell {"command": "ls"}]]'})
out = [e for e in parse_sse(r.text) if e["type"] == "tool_result"][0]["output"]
check("agent 工具白名單在伺服器模式生效", "未啟用" in out)
r = c.post("/api/chat", json={"agent_id": "builtin", "message": '[[tool:write_file {"path": "srv.txt", "content": "伺服器"}]]'})
check("伺服器模式共用工作區寫檔", c.get("/api/files/srv.txt").text == "伺服器")
r = c.post("/api/files/upload", files=[("files", ("u.txt", b"up", "text/plain"))])
check("伺服器模式上傳", r.status_code == 201 and c.get("/api/files/uploads/u.txt").text == "up")
r = c.post("/api/chat", json={"agent_id": "builtin", "message": '[[tool:memory_save {"content": "伺服器記憶"}]]'})
check("記憶寫入資料庫", any(m["content"] == "伺服器記憶" for m in c.get("/api/memories").json()["memories"]))
mid = c.post("/api/memories", json={"content": "手動記憶"}).json()["memory"]["id"]
check("記憶搜尋 API", c.get("/api/memories?q=手動").json()["memories"][0]["id"] == mid)
check("刪除記憶", c.delete(f"/api/memories/{mid}").json()["ok"])

r = c.post("/api/skills", json={"content": "---\nname: srv-skill\ndescription: 伺服器 skill\n---\n內容 A"})
check("新增 skill（存 DB）", r.status_code == 201 and r.json()["stored"] is True)
r = c.post("/api/skills/upload", files={"file": ("p.zip", ZIP_BYTES, "application/zip")})
check("上傳 zip skill（存 DB）", r.json()["stored"] and {s["name"] for s in r.json()["skills"]} == {"alpha", "beta"})
check("skill 附檔保存", c.get("/api/skills/alpha").json()["skill"]["files"] == {"ref/notes.md": "參考資料"})
c.patch("/api/skills/beta", json={"enabled": False})
r = c.post("/api/chat", json={"agent_id": "builtin", "message": "[[echo-system]]"})
sysp = [e for e in parse_sse(r.text) if e["type"] == "done"][0]["content"]
check("啟用的 skill 注入、停用的不注入", "srv-skill" in sysp and "alpha" in sysp and "beta：" not in sysp, sysp[-400:])
c.patch("/api/skills/srv-skill", json={"content": "---\nname: srv-skill2\ndescription: 改名\n---\n內容 B"})
check("編輯 skill（可改名）", c.get("/api/skills/srv-skill2").status_code == 200 and c.get("/api/skills/srv-skill").status_code == 404)
check("刪除 skill", c.delete("/api/skills/srv-skill2").json()["ok"])

r = c.post("/api/mcp", json={"name": "mock", "url": MCP_URL, "headers": "Authorization: Bearer t0k"})
ms = r.json()["server"]
check("新增 MCP（標頭遮罩）", r.status_code == 201 and "t0k" not in r.text and ms["headers"]["Authorization"], r.text)
check("MCP 拒絕 stdio（伺服器模式）", c.post("/api/mcp", json={"name": "s", "url": "http://a", "transport": "stdio"}).status_code == 400)
check("MCP 列表不含完整標頭", "t0k" not in c.get("/api/mcp").text)
r = c.patch(f"/api/mcp/{ms['id']}", json={"transport": "streamable_http", "headers": ""})
check("編輯 MCP 標頭留空＝保留", web.db.get_mcp(ms["id"])["headers"] == {"Authorization": "Bearer t0k"} and r.json()["server"]["transport"] == "streamable_http")
check("測試已存的 MCP", c.post(f"/api/mcp/{ms['id']}/test").json()["ok"] is True)
check("表單測試可沿用已存標頭", c.post("/api/mcp/test", json={"id": ms["id"], "name": "mock", "url": MCP_URL}).json()["ok"] is True)
r = c.post("/api/chat", json={"agent_id": "builtin", "message": '[[tool:mcp__mock__echo {"text": "伺服器"}]]'})
check("伺服器模式 MCP 工具", "echo:伺服器" in [e for e in parse_sse(r.text) if e["type"] == "tool_result"][0]["output"])
check("刪除 MCP", c.delete(f"/api/mcp/{ms['id']}").json()["ok"])
check("刪除 agent（連同對話）", c.delete(f"/api/agents/{ag['id']}").json()["ok"])
check("刪除 session", c.delete(f"/api/sessions/{sid}").json()["ok"] and not web.db.list_messages(sid))
check("回應中從未出現完整金鑰", FULL_KEY not in c.get("/api/providers").text + c.get("/api/health").text)

db_mod.TursoConnection = _real_turso
for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD"):
    os.environ.pop(k, None)

print("\n" + "=" * 40)
if fails:
    print(f"FAILED ({len(fails)}):", fails)
    sys.exit(1)
print(f"ALL PASS  (tmp={TMP})")

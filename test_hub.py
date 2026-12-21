"""協作主控臺測試：啟動兩個 Kite 實例（本機 SQLite 伺服器模式）＋ 假 LLM，測試
群組聊天（點名 / 輪流 / 平行 / 鏈式點名 / 發言上限）、跨實例呼叫、任務分派與相依、目標拆解、
外部 agent（REST + MCP）、A2A、agent 的 hub 工具。不需金鑰、不連外部服務。

執行：python test_hub.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

import httpx
import uvicorn

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  → " + str(extra)[:400]) if extra and not cond else ""))
    if not cond:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


import fake_llm  # noqa: E402

LLM_PORT = free_port()
_srv = uvicorn.Server(uvicorn.Config(fake_llm.app, host="127.0.0.1", port=LLM_PORT, log_level="warning"))
threading.Thread(target=_srv.run, daemon=True).start()
while not _srv.started:
    time.sleep(0.05)
LLM = f"http://127.0.0.1:{LLM_PORT}/v1"

PROCS = []


def start_instance(name, token):
    port = free_port()
    d = tempfile.mkdtemp(prefix=f"kitehub_{name}_")
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "DATA_DIR": d, "KITE_LOCAL_DB": "1",
           "KITE_PASSWORD": "pw-" + name, "KITE_HUB_TOKEN": token, "KITE_HUB_NAME": name,
           "KITE_LLM_RETRY_DELAY": "0.01", "PYTHONUNBUFFERED": "1"}
    for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "LIBSQL_PATH"):
        env.pop(k, None)
    log = open(os.path.join(d, "server.log"), "w")
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "web.py")], env=env, stdout=log, stderr=log, cwd=ROOT)
    PROCS.append(p)
    base = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    c = httpx.Client(base_url=base, headers={"Authorization": "Bearer pw-" + name}, timeout=60, trust_env=False)
    pr = c.post("/api/providers", json={"name": "fake", "base_url": LLM, "api_key": "x"}).json()["provider"]
    c.put("/api/default", json={"provider_id": pr["id"], "model": "gpt-4o"})
    return base, c, d


def wait_for(fn, timeout=30, step=0.2):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(step)
    return last


try:
    A_BASE, A, A_DIR = start_instance("alpha", "tok-alpha")
    B_BASE, B, B_DIR = start_instance("beta", "tok-beta")

    print("\n===== 權限上限 cap_mode =====")
    import hub as hub_mod  # noqa: E402
    check("cap_mode lowers root to smart", hub_mod.cap_mode("root", "smart") == "smart")
    check("cap_mode keeps lower mode", hub_mod.cap_mode("readonly", "root") == "readonly")
    check("cap_mode no cap", hub_mod.cap_mode("root", None) == "root")

    print("\n===== 基本資訊 =====")
    info = A.get("/api/hub/info").json()
    check("hub info enabled", info.get("enabled") is True and info.get("token_configured"), info)
    check("console page", A.get("/console").status_code == 200 and "協作主控臺" in A.get("/console").text)
    nologin = httpx.get(A_BASE + "/api/hub/rooms", trust_env=False)
    check("console API needs login", nologin.status_code == 401)
    check("v1 card needs hub token", httpx.get(A_BASE + "/api/hub/v1/card", trust_env=False).status_code == 401)
    card = httpx.get(A_BASE + "/api/hub/v1/card", headers={"Authorization": "Bearer tok-alpha"}, trust_env=False).json()
    check("v1 card lists agents", any(a["id"] == "builtin" for a in card.get("agents", [])), card)

    print("\n===== 群組：點名制 / 鏈式點名 =====")
    room = A.post("/api/hub/rooms", json={"name": "研發群", "topic": "測試", "mode": "mention",
                                          "agents": ["builtin", "preset-coder"]}).json()
    rid = room["id"]
    mem = A.get(f"/api/hub/rooms/{rid}").json()["members"]
    names = [m["name"] for m in mem]
    check("room created with 2 local members", len(mem) == 2, names)
    m1, m2 = names
    A.patch(f"/api/hub/members/{mem[0]['id']}", json={"name": "A"})
    A.patch(f"/api/hub/members/{mem[1]['id']}", json={"name": "B"})
    r = A.post(f"/api/hub/rooms/{rid}/messages",
               json={"content": "@A 請開始 [[as:A:收到，＠B 請接手]] [[as:B:B 完成了]]"})
    check("post message", r.status_code == 201, r.text)

    def msgs():
        return A.get(f"/api/hub/rooms/{rid}/messages").json()
    got = wait_for(lambda: [m for m in msgs() if m["content"] == "B 完成了"] and msgs())
    seq = [(m["sender_name"], m["content"]) for m in (got or [])]
    check("A replied then B replied via @mention chain",
          ("A", "收到，@B 請接手") in seq and ("B", "B 完成了") in seq, seq)
    check("mentions parsed", any(m["mentions"] for m in got or [] if m["sender_name"] == "A"))

    print("\n===== 群組：沒點名不回覆、[PASS] 不顯示 =====")
    n0 = len(msgs())
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "大家好（沒有點名）"})
    time.sleep(1.5)
    check("mention mode: no reply without mention", len(msgs()) == n0 + 1)
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "@all [[as:A:A 在]]"})
    wait_for(lambda: any(m["content"] == "A 在" for m in msgs()))
    time.sleep(1.0)
    last = msgs()
    check("@all: A replies, B [PASS] hidden", any(m["content"] == "A 在" for m in last)
          and not any("PASS" in m["content"] for m in last), [m["content"] for m in last[-3:]])

    print("\n===== 群組：輪流 / 平行 / 上限 =====")
    A.patch(f"/api/hub/rooms/{rid}", json={"mode": "roundrobin"})
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "輪流 [[as:A:A 第一]] [[as:B:B 第二]]"})
    got = wait_for(lambda: [m for m in msgs() if m["content"] == "B 第二"] and msgs())
    order = [m["content"] for m in got or []]
    check("roundrobin order A then B", "A 第一" in order and order.index("A 第一") < order.index("B 第二"), order)
    A.patch(f"/api/hub/rooms/{rid}", json={"mode": "parallel"})
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "平行 [[as:A:A 平行]] [[as:B:B 平行]]"})
    got = wait_for(lambda: {"A 平行", "B 平行"} <= {m["content"] for m in msgs()})
    check("parallel both reply", bool(got))
    A.patch(f"/api/hub/rooms/{rid}", json={"mode": "mention", "max_turns": 3})
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "@A 乒乓 [[as:A:＠B 乒]] [[as:B:＠A 乓]]"})
    got = wait_for(lambda: any("reached its limit" in m["content"] for m in msgs()), timeout=40)
    pp = [m for m in msgs() if m["content"] in ("@B 乒", "@A 乓")]
    check("ping-pong stopped by max_turns", bool(got) and len(pp) == 3, len(pp))
    A.patch(f"/api/hub/rooms/{rid}", json={"max_turns": 6})

    print("\n===== 跨實例：beta 當成 alpha 的成員 =====")
    pr = A.post("/api/hub/peers", json={"name": "beta", "kind": "kite", "url": B_BASE, "token": "tok-beta"}).json()
    check("peer token masked", "token" not in pr and pr.get("has_token"), pr)
    t = A.post(f"/api/hub/peers/{pr['id']}/test").json()
    check("peer test returns card", t.get("ok") and t["card"]["name"] == "beta", t)
    bad = A.post("/api/hub/peers", json={"name": "beta-bad", "kind": "kite", "url": B_BASE, "token": "nope"}).json()
    tb = A.post(f"/api/hub/peers/{bad['id']}/test").json()
    check("peer with wrong token fails", tb.get("ok") is False, tb)
    A.delete(f"/api/hub/peers/{bad['id']}")
    m = A.post(f"/api/hub/rooms/{rid}/members", json={"kind": "peer", "peer_id": pr["id"], "ref": "builtin",
                                                      "name": "Remote"}).json()
    check("peer member added", m.get("kind") == "peer" and m["name"] == "Remote", m)
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "@Remote 你好 [[as:Remote:遠端在]]"})
    got = wait_for(lambda: any(x["sender_name"] == "Remote" for x in msgs()), timeout=40)
    rem = [x for x in msgs() if x["sender_name"] == "Remote"]
    check("remote instance replied in room", bool(got) and rem and rem[-1]["status"] == "ok", rem[-1:] if rem else msgs()[-2:])
    jobs = B.get("/api/hub/jobs").json()
    check("beta recorded inbound job", any(j["status"] == "done" for j in jobs), jobs[:2])
    ask = A.post("/api/hub/ask", json={"target": "builtin@beta", "message": "[[as:x:y]] 直接問"}).json()
    check("direct ask agent@peer", ask.get("ok") and ask.get("reply"), ask)

    print("\n===== 任務：指派、相依、取消、重試 =====")
    t1 = A.post("/api/hub/tasks", json={"title": "第一步", "description": "做第一步", "assignee": "A", "room_id": rid}).json()
    t2 = A.post("/api/hub/tasks", json={"title": "第二步", "description": "接著做", "assignee": "Remote",
                                        "room_id": rid, "depends_on": [t1["id"]]}).json()
    check("task assigned to member", t1["assignee_name"] == "A" and t2["assignee_name"] == "Remote")

    def task(tid):
        return A.get("/api/hub/tasks", params={"room_id": rid}).json()
    done = wait_for(lambda: all(x["status"] == "done" for x in task(rid) if x["id"] in (t1["id"], t2["id"])), timeout=40)
    tl = {x["id"]: x for x in task(rid)}
    check("dependent tasks done", bool(done), [(x["title"], x["status"], x["result"][:60]) for x in tl.values()])
    check("task result posted to room", any(x["task_id"] == t1["id"] for x in msgs()))
    t3 = A.post("/api/hub/tasks", json={"title": "慢任務", "description": "[[slow]]", "assignee": "A", "room_id": rid}).json()
    time.sleep(0.8)
    A.post(f"/api/hub/tasks/{t3['id']}/cancel")
    c3 = wait_for(lambda: next((x for x in task(rid) if x["id"] == t3["id"] and x["status"] == "cancelled"), None))
    check("task cancel", bool(c3))
    rr = A.post(f"/api/hub/tasks/{t3['id']}/retry").json()
    check("task retry → pending/running", rr["status"] in ("pending", "running"), rr)
    A.post(f"/api/hub/tasks/{t3['id']}/cancel")

    print("\n===== 目標拆解 =====")
    pl = A.post(f"/api/hub/rooms/{rid}/plan", json={"goal": "[[plan]] 做一份報告", "coordinator": "A"}).json()
    check("plan created 2 subtasks", len(pl.get("tasks", [])) == 2, pl)
    pid = pl.get("parent", {}).get("id")
    fin = wait_for(lambda: next((x for x in task(rid) if x["id"] == pid and x["status"] == "done"), None), timeout=60)
    check("goal synthesized after subtasks", bool(fin), [(x["title"], x["status"]) for x in task(rid)][:6])
    check("goal summary posted", any("Combined result" in x["content"] for x in msgs()))

    print("\n===== 外部 agent（REST + MCP）=====")
    ext = A.post(f"/api/hub/rooms/{rid}/members", json={"kind": "external", "name": "Claude"}).json()
    tok = ext.get("token")
    check("external member token shown once", tok and tok.startswith("kmt_") and ext["join"]["mcp_url"].endswith("/mcp/hub"))
    check("token not listed later", all("token" not in x for x in A.get(f"/api/hub/rooms/{rid}").json()["members"]))
    E = httpx.Client(base_url=A_BASE, headers={"Authorization": "Bearer " + tok}, timeout=60, trust_env=False)
    info = E.get("/api/hub/v1/room").json()
    check("external sees room", info["room"]["id"] == rid and info["me"]["name"] == "Claude", info)
    check("external cannot use console API", E.get("/api/hub/rooms").status_code == 401)
    r = E.post("/api/hub/v1/room/messages", json={"content": "@A 我是外部 agent [[as:A:歡迎 ＠Claude]]"})
    check("external post", r.status_code == 201, r.text)
    got = E.get("/api/hub/v1/room/messages", params={"after": r.json()["seq"], "wait": 20, "only_mentions": True}).json()
    check("external long-poll gets mention", got["messages"] and got["messages"][0]["mentions_me"], got)
    ot = A.post("/api/hub/tasks", json={"title": "開放任務", "room_id": rid}).json()
    cl = E.post(f"/api/hub/v1/room/tasks/{ot['id']}/claim").json()
    check("external claim task", cl.get("assigned_to_me") and cl["status"] == "running", cl)
    cp = E.post(f"/api/hub/v1/room/tasks/{ot['id']}/complete", json={"result": "外部完成"}).json()
    check("external complete task", cp.get("status") == "done", cp)

    def rpc(client, method, params=None, i=1):
        return client.post("/mcp/hub", json={"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}).json()
    ini = rpc(E, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    check("mcp initialize", ini["result"]["serverInfo"]["name"] == "kite-hub", ini)
    tl = rpc(E, "tools/list")
    tn = {x["name"] for x in tl["result"]["tools"]}
    check("mcp member tools", {"hub_read_messages", "hub_post_message", "hub_claim_task"} <= tn, tn)
    cr = rpc(E, "tools/call", {"name": "hub_post_message", "arguments": {"content": "來自 MCP"}})
    check("mcp post", not cr["result"]["isError"], cr)
    check("mcp message in room", any(x["content"] == "來自 MCP" and x["sender_name"] == "Claude" for x in msgs()))
    bad = httpx.post(A_BASE + "/mcp/hub", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, trust_env=False)
    check("mcp needs token", bad.status_code == 401)
    I = httpx.Client(base_url=A_BASE, headers={"Authorization": "Bearer tok-alpha"}, timeout=60, trust_env=False)
    tn2 = {x["name"] for x in rpc(I, "tools/list")["result"]["tools"]}
    check("mcp instance tools", {"hub_list_agents", "hub_ask_agent", "hub_list_rooms"} <= tn2, tn2)
    ans = rpc(I, "tools/call", {"name": "hub_ask_agent", "arguments": {"agent": "builtin", "message": "hi"}})
    check("mcp ask agent", "fake model" in ans["result"]["content"][0]["text"], ans)
    _deep = I.post("/mcp/hub", headers={"X-Kite-Hub-Depth": "99"},
                   json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                         "params": {"name": "hub_ask_agent", "arguments": {"agent": "builtin", "message": "hi"}}}).json()
    _dt = json.dumps(_deep)
    check("mcp hub_ask_agent honours X-Kite-Hub-Depth (depth guard)", "depth limit" in _dt and "fake model" not in _dt, _deep)
    # Kite's own MCP client forwards the hub depth, so another Kite's /mcp/hub applies KITE_HUB_MAX_DEPTH
    import mcp_client as _mc
    for _d, _want_limit in ((99, True), (0, False)):
        _cli = _mc.MCPClient({"name": "alpha-hub", "url": A_BASE + "/mcp/hub", "transport": "streamable_http",
                              "headers": {"Authorization": "Bearer tok-alpha"}}, timeout=60, hub_depth=_d)
        try:
            _cli.connect()
            _res = json.dumps(_cli.call_tool("hub_ask_agent", {"agent": "builtin", "message": "hi"}))
        finally:
            _cli.close()
        check(f"MCP client hub_depth={_d} → remote depth guard {'applies' if _want_limit else 'not triggered'}",
              ("depth limit" in _res) == _want_limit and (("fake model" in _res) != _want_limit), _res)
    _info = A.get("/api/hub/info").json()
    check("hub info reports allow_root (default off)", _info.get("allow_root") is False, _info)

    print("\n===== MCP Skills 擴充（io.modelcontextprotocol/skills）=====")
    import base64 as _b64, hashlib as _hl, io as _io, zipfile as _zf
    zb = _io.BytesIO()
    with _zf.ZipFile(zb, "w") as z:
        z.writestr("pdf-tools/SKILL.md", "---\nname: pdf-tools\ndescription: Fill \"PDF\" forms: carefully\n---\n\n# PDF\nUse templates/.\n")
        z.writestr("pdf-tools/templates/invoice.md", "# Invoice\n")
        z.writestr("pdf-tools/templates/sub/po.md", "# PO\n")
    up = A.post("/api/skills/upload", files={"file": ("s.zip", zb.getvalue(), "application/zip")})
    check("upload skill zip", up.status_code == 201, up.text)
    A.post("/api/skills", json={"content": "---\nname: 中文技能\ndescription: x\n---\nbody"})
    A.post("/api/skills", json={"content": "---\nname: off-skill\ndescription: x\n---\nbody"})
    A.patch("/api/skills/off-skill", json={"enabled": False})
    caps = ini["result"]["capabilities"]
    check("initialize declares skills ext + resources",
          caps.get("extensions", {}).get("io.modelcontextprotocol/skills") == {"directoryRead": True} and "resources" in caps, caps)
    disc = rpc(E, "server/discover")["result"]
    check("server/discover declares skills ext", "io.modelcontextprotocol/skills" in disc["capabilities"].get("extensions", {}), disc)
    sl = rpc(E, "skills/list")["result"]
    names = {x["frontmatter"]["name"] for x in sl["skills"]}
    check("skills/list result shape", sl.get("resultType") == "complete" and "ttlMs" in sl and "cacheScope" in sl, sl)
    check("skills/list has uploaded + folder skill", {"pdf-tools", "research-report"} <= names, names)
    check("skills/list hides disabled + non-spec names", not ({"off-skill", "中文技能"} & names), names)
    ent = next(x for x in sl["skills"] if x["frontmatter"]["name"] == "pdf-tools")
    uris = {r["uri"] for r in ent["resources"]}
    check("entry lists every file incl SKILL.md", uris == {"skill://pdf-tools/SKILL.md", "skill://pdf-tools/templates/invoice.md",
                                                       "skill://pdf-tools/templates/sub/po.md"}, uris)
    ok_dig = True
    for r in ent["resources"]:
        txt = rpc(E, "resources/read", {"uri": r["uri"]})["result"]["contents"][0]["text"].encode()
        ok_dig &= r["digest"] == "sha256:" + _hl.sha256(txt).hexdigest() and r["size"] == len(txt)
    check("digests and sizes match resources/read", ok_dig)
    md = rpc(E, "resources/read", {"uri": ent["uri"]})["result"]["contents"][0]["text"]
    import skills as _skm
    fm, _ = _skm.parse_front_matter(md)
    check("SKILL.md frontmatter equals entry frontmatter", fm == ent["frontmatter"], (fm, ent["frontmatter"]))
    g = rpc(E, "skills/get", {"uri": "skill://pdf-tools/SKILL.md"})["result"]
    check("skills/get returns same entry", g["skill"] == ent and g["resultType"] == "complete", g)
    e1 = rpc(E, "skills/get", {"uri": "skill://nope/SKILL.md"})
    check("skills/get unknown -> -32602", e1.get("error", {}).get("code") == -32602, e1)
    e2 = rpc(E, "skills/get", {"uri": "skill://off-skill/SKILL.md"})
    check("skills/get disabled -> -32602", e2.get("error", {}).get("code") == -32602, e2)
    d = rpc(E, "resources/directory/read", {"uri": "skill://pdf-tools/templates"})["result"]
    check("directory read children", [(x["name"], x["mimeType"]) for x in d["resources"]] ==
          [("invoice.md", "text/markdown"), ("sub", "inode/directory")], d)
    e3 = rpc(E, "resources/directory/read", {"uri": "skill://pdf-tools/SKILL.md"})
    check("directory read on file -> -32602", e3.get("error", {}).get("code") == -32602, e3)
    e4 = rpc(E, "resources/read", {"uri": "skill://pdf-tools/../x"})
    check("resources/read unknown -> -32602", e4.get("error", {}).get("code") == -32602, e4)
    rl = {x["uri"] for x in rpc(E, "resources/list")["result"]["resources"]}
    check("resources/list exposes skill files", "skill://pdf-tools/templates/invoice.md" in rl, rl)
    check("instance token also gets skills", "pdf-tools" in {x["frontmatter"]["name"] for x in rpc(I, "skills/list")["result"]["skills"]})
    _sp = A.post("/api/skills", json={"content": "---\nname: spec-fields\ndescription: Spec fields demo\nlicense: Apache-2.0\n"
                                                 "compatibility: Requires git\nmetadata:\n  author: kite\n  version: \"1.0\"\n"
                                                 "allowed-tools: Bash(git:*) Read\n---\nbody"})
    check("create skill with optional spec fields", _sp.status_code == 201 and _sp.json()["skill"].get("license") == "Apache-2.0", _sp.text)
    _fm = next((x["frontmatter"] for x in rpc(E, "skills/list")["result"]["skills"] if x["frontmatter"]["name"] == "spec-fields"), {})
    check("skills/list exposes license / compatibility / metadata / allowed-tools",
          _fm.get("license") == "Apache-2.0" and _fm.get("compatibility") == "Requires git"
          and _fm.get("metadata") == {"author": "kite", "version": "1.0"} and _fm.get("allowed-tools") == "Bash(git:*) Read", _fm)
    _md = rpc(E, "resources/read", {"uri": "skill://spec-fields/SKILL.md"})["result"]["contents"][0]["text"]
    check("served SKILL.md carries the optional fields", "license:" in _md and "allowed-tools:" in _md and '"author": "kite"' in _md, _md)
    _bad = A.post("/api/skills", json={"content": "---\nname: Bad--Name\ndescription: x\n---\nbody"})
    check("creating a skill with a non-spec name is refused", _bad.status_code == 400, _bad.text)

    # 權限邊界：外部 agent / 實例 Token 只能把群組任務指派給群組成員，且任務以 KITE_HUB_INBOUND_MODE 為上限
    r = E.post("/api/hub/v1/room/tasks", json={"title": "越權", "assignee": "builtin"})
    check("external task to non-member local agent refused", r.status_code == 403, r.text)
    r = I.post("/api/hub/v1/room/tasks", json={"title": "越權2", "assignee": "builtin@beta", "room_id": rid})
    check("instance-token task to peer refused", r.status_code in (403, 404), r.text)
    cr = rpc(E, "tools/call", {"name": "hub_create_task", "arguments": {"title": "越權3", "assignee": "preset-coder"}})
    check("mcp task to non-member refused", cr["result"]["isError"], cr)
    r = E.post("/api/hub/v1/room/tasks", json={"title": "成員任務", "assignee": "A"})
    check("external task to room member ok", r.status_code == 201, r.text)
    row = next((t for t in A.get("/api/hub/tasks", params={"room_id": rid}).json() if t["id"] == r.json()["id"]), {})
    check("external task capped at inbound mode", row.get("max_mode") == "smart", row)
    bad = I.post("/a2a", json=[1, 2]).json()
    check("a2a rejects non-object request", bad.get("error", {}).get("code") == -32600, bad)

    print("\n===== Kite 的 MCP 用戶端連 Kite 的 MCP 伺服器 =====")
    mc = B.post("/api/mcp/test", json={"name": "alpha-hub", "url": A_BASE + "/mcp/hub", "transport": "auto",
                                       "headers": {"Authorization": "Bearer " + tok}}).json()
    check("kite MCP client can connect to hub MCP", mc.get("ok") and any(
        "hub_read_messages" in json.dumps(x, ensure_ascii=False) for x in mc.get("tools", [])), mc)

    print("\n===== Skills over MCP: Kite B reads Kite A's skills through /mcp/hub =====")
    sk = A.post("/api/skills", json={"content": "---\nname: hub-e2e-demo\ndescription: \"E2E demo skill, \\\"quoted\\\"\"\n"
                                                "license: MIT\n---\n# Demo\nE2E-SKILL-BODY-42"})
    check("skill created on A", sk.status_code == 201, sk.text)
    ms = B.post("/api/mcp", json={"name": "alpha-hub", "url": A_BASE + "/mcp/hub", "transport": "streamable_http",
                                  "auth": True, "auth_token": "tok-alpha", "import_skills": True}).json()["server"]
    check("MCP server saved with import_skills", ms.get("import_skills") is True, ms)
    lst = B.get("/api/skills").json()
    ext = next((x for x in lst["skills"] if x["name"] == "alpha-hub:hub-e2e-demo"), None)
    check("GET /api/skills on B lists A's skill as source mcp", ext and ext["source"] == "mcp" and ext["server"] == "alpha-hub"
          and ext["read_only"] and ext["description"] == 'E2E demo skill, "quoted"', ext or lst.get("mcp_skills"))
    check("hub skills status reported", (lst.get("mcp_skills") or {}).get("alpha-hub", {}).get("supported") is True, lst.get("mcp_skills"))
    r = B.post("/api/chat", json={"message": "[[echo-system]]"}, timeout=60)
    check("B's system prompt lists alpha-hub:hub-e2e-demo without its body",
          "alpha-hub:hub-e2e-demo" in r.text and "E2E-SKILL-BODY-42" not in r.text, r.text[-400:])
    r = B.post("/api/chat", json={"message": '[[tool:load_skill {"name": "alpha-hub:hub-e2e-demo"}]]'}, timeout=60)
    check("B loads A's skill body lazily (skills/get + verified resources/read)", "E2E-SKILL-BODY-42" in r.text, r.text[-600:])
    check("external skill is read-only", B.patch("/api/skills/alpha-hub:hub-e2e-demo", json={"enabled": False}).status_code == 400
          and B.delete("/api/skills/alpha-hub:hub-e2e-demo").status_code == 400)
    tm = B.post("/api/mcp/test", json={"name": "alpha-hub", "url": A_BASE + "/mcp/hub", "transport": "auto",
                                       "headers": {"Authorization": "Bearer tok-alpha"}, "import_skills": True}).json()
    check("Test connection reports the hub's skills", (tm.get("skills") or {}).get("supported")
          and "alpha-hub:hub-e2e-demo" in tm["skills"].get("names", []), tm.get("skills"))
    B.patch(f"/api/mcp/{ms['id']}", json={"import_skills": False})
    lst = B.get("/api/skills").json()
    check("toggle off removes A's skills from B", not any(x.get("source") == "mcp" for x in lst["skills"]), lst["skills"][-2:])
    B.delete(f"/api/mcp/{ms['id']}")
    A.delete("/api/skills/hub-e2e-demo")

    print("\n===== A2A =====")
    ac = httpx.get(A_BASE + "/.well-known/agent-card.json", trust_env=False).json()
    check("a2a card", ac["url"].endswith("/a2a") and ac["skills"], ac)
    a2a = I.post("/a2a", json={"jsonrpc": "2.0", "id": "1", "method": "message/send", "params": {
        "message": {"role": "user", "kind": "message", "messageId": "m1", "parts": [{"kind": "text", "text": "嗨"}]}}}).json()
    check("a2a message/send completed", a2a["result"]["status"]["state"] == "completed"
          and "fake model" in a2a["result"]["artifacts"][0]["parts"][0]["text"], a2a)
    pa = B.post("/api/hub/peers", json={"name": "alpha-a2a", "kind": "a2a", "url": A_BASE, "token": "tok-alpha"}).json()
    ta = B.post(f"/api/hub/peers/{pa['id']}/test").json()
    check("a2a peer card discovery", ta.get("ok") and ta["card"]["agents"], ta)
    ask = B.post("/api/hub/ask", json={"target": "alpha-a2a", "message": "透過 A2A"}).json()
    check("call via A2A client", ask.get("ok") and "fake model" in ask.get("reply", ""), ask)
    po = B.post("/api/hub/peers", json={"name": "llm", "kind": "openai", "url": LLM, "token": "x",
                                        "config": {"model": "gpt-4o"}}).json()
    ask = B.post("/api/hub/ask", json={"target": "llm", "message": "hi"}).json()
    check("openai-compatible peer", ask.get("ok") and ask.get("reply"), ask)

    print("\n===== agent 的 hub 工具 =====")
    r = A.post("/api/chat", json={"message": '[[tool:hub_agents {}]]'}, timeout=60)
    check("hub_agents tool from normal chat", "研發群" in r.text and "beta" in r.text, r.text[-500:])
    r = A.post("/api/chat", json={"message": '[[tool:hub_ask {"target": "builtin@beta", "message": "hi"}]]'}, timeout=60)
    check("hub_ask tool across instances", "fake model" in r.text, r.text[-500:])
    r = A.post("/api/chat", json={"message": '[[tool:hub_create_task {"title": "工具建立", "assignee": "A", "room": "研發群", "wait": true}]]'}, timeout=60)
    check("hub_create_task tool (wait)", '\\"status\\": \\"done\\"' in r.text or '"status": "done"' in r.text, r.text[-600:])
    tt = next((t for t in A.get("/api/hub/tasks", params={"room_id": rid}).json() if t["title"] == "工具建立"), {})
    check("hub_create_task inherits caller permission as ceiling", tt.get("max_mode") == "smart", tt)
    r = A.post("/api/chat", json={"message": '[[tool:hub_post {"content": "工具發言", "room": "研發群"}]]'}, timeout=60)
    check("hub_post tool", any(x["content"] == "工具發言" for x in msgs()))

    print("\n===== 停止 / 刪除 =====")
    A.post(f"/api/hub/rooms/{rid}/messages", json={"content": "@A [[slow]]"})
    time.sleep(0.8)
    st = A.get(f"/api/hub/rooms/{rid}/poll", params={"v": -1, "after": 10 ** 6}).json()["state"]
    check("activity shows speaking member", st["busy"] and st["activity"], st)
    A.post(f"/api/hub/rooms/{rid}/stop")
    idle = wait_for(lambda: not A.get(f"/api/hub/rooms/{rid}").json()["state"]["busy"])
    check("stop room", bool(idle))
    check("delete room", A.delete(f"/api/hub/rooms/{rid}").status_code == 200)

    print("\n===== 瀏覽器模式：主控臺停用 =====")
    port = free_port()
    d = tempfile.mkdtemp()
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "DATA_DIR": d}
    for k in ("DATABASE_URL", "KITE_LOCAL_DB", "KITE_PASSWORD"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "web.py")], env=env, cwd=ROOT,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    PROCS.append(p)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/api/health", timeout=1, trust_env=False).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    hi = httpx.get(base + "/api/hub/info", trust_env=False).json()
    check("browser mode hub disabled", hi.get("enabled") is False, hi)
finally:
    for p in PROCS:
        p.terminate()
    for p in PROCS:
        try:
            p.wait(5)
        except Exception:  # noqa: BLE001
            p.kill()

print("\n" + ("全部通過 ✅" if not fails else f"失敗 {len(fails)} 項：{fails}"))
sys.exit(1 if fails else 0)

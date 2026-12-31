"""Headless-browser check of the MCP OAuth Connect flow (server mode, local SQLite).

Needs Playwright with Chromium; prints SKIP without it. Uses mock_oauth_mcp.py (fake authorization server +
protected MCP server) and fake_llm.py.

Flow: add an MCP server → "🔐 Connect" opens a popup at the fake authorization server → Approve → the popup
lands on /api/mcp/oauth/callback, tells the opener and closes → the server shows "OAuth: connected" →
a chat calls the protected MCP tool → token never appears in the page → Disconnect.

Run: python test_mcp_oauth_ui.py   (optional KITE_UI_SHOTS=/dir for screenshots)
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("SKIP: playwright is not installed")
    sys.exit(0)

import httpx  # noqa: E402
import uvicorn  # noqa: E402

import fake_llm  # noqa: E402
import mock_oauth_mcp as M  # noqa: E402

TMP = tempfile.mkdtemp(prefix="kiteoauthui_")
SHOTS = os.environ.get("KITE_UI_SHOTS") or TMP
fails, passes = [], [0]


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if extra and not cond else ""), flush=True)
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


FAKE = serve(M.app)
LLM = serve(fake_llm.app) + "/v1"
port = free_port()
env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "LIBSQL_PATH")}
env.update({"HOST": "127.0.0.1", "KITE_LOCAL_DB": "1", "KITE_PASSWORD": "pw", "DATA_DIR": os.path.join(TMP, "data"),
            "PYTHONUNBUFFERED": "1", "KITE_AUTO_MEMORY_TIMEOUT": "1"})
log = open(os.path.join(TMP, "server.log"), "w")
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port),
                        "--log-level", "warning"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
BASE = f"http://127.0.0.1:{port}"
for _ in range(300):
    try:
        if httpx.get(BASE + "/api/health", timeout=1, trust_env=False).status_code == 200:
            break
    except httpx.HTTPError:
        time.sleep(0.1)
api = httpx.Client(base_url=BASE, timeout=30, trust_env=False, headers={"Authorization": "Bearer pw"})
pv = api.post("/api/providers", json={"name": "F", "base_url": LLM}).json()["provider"]["id"]
api.put("/api/default", json={"provider_id": pv, "model": "gpt-4o"})
api.put("/api/memory-settings", json={"auto_memory": False})

js_errors = []
try:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
        ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
        ctx.add_init_script("localStorage.setItem('kiteLang', 'en')")
        page = ctx.new_page()
        page.on("pageerror", lambda e: js_errors.append(str(e)))
        page.on("console", lambda m: js_errors.append(m.text) if m.type == "error" else None)
        page.request.post(BASE + "/api/login", data={"password": "pw"})
        page.goto(BASE + "/")
        page.click("#settingsBtn")
        page.click(".tab[data-tab=tabMcp]")
        page.click("#mcpNewBtn")
        page.fill("#mName", "oa")
        page.fill("#mUrl", FAKE + "/mcp")
        page.select_option("#mTransport", "streamable_http")
        page.click("#mSave")
        page.wait_for_selector("#mcpList [data-oconnect]")
        check("new MCP server shows 'OAuth: not connected' and a Connect button",
              "OAuth: not connected" in page.inner_text("#mcpList") and page.is_visible("#mcpList [data-oconnect]"))
        with page.expect_popup() as pop:
            page.click("#mcpList [data-oconnect]")
        popup = pop.value
        popup.wait_for_selector("#approve", timeout=20000)
        check("Connect opens a popup at the authorization server's consent page", popup.url.startswith(FAKE + "/auth/authorize"))
        popup.screenshot(path=os.path.join(SHOTS, "oauth_consent.png"))
        popup.click("#approve")
        try:
            popup.wait_for_event("close", timeout=15000)
            closed = True
        except Exception:  # noqa: BLE001
            closed = popup.is_closed()
        check("after Approve the callback page closes the popup", closed)
        page.wait_for_function("() => document.querySelector('#mcpList').innerText.includes('OAuth: connected')", timeout=15000)
        txt = page.inner_text("#mcpList")
        check("the server shows 'OAuth: connected', the issuer and Reconnect / Disconnect",
              "OAuth: connected" in txt and FAKE + "/auth" in txt and "Reconnect" in txt and "Disconnect" in txt, txt)
        page.screenshot(path=os.path.join(SHOTS, "oauth_connected.png"))
        at = next(iter(M.TOKENS), "none")
        rt = next(iter(M.REFRESH), "none")
        check("no access / refresh token anywhere in the page", at not in page.content() and rt not in page.content())
        page.click("#mcpList [data-test]")
        page.wait_for_function("() => /✓|✗/.test(document.querySelector('[id^=mcpres_]').textContent)", timeout=20000)
        check("🧪 test connection works with the OAuth token", "whoami" in page.inner_text("#mcpList"), page.inner_text("#mcpList"))
        page.click("#settingsClose")
        page.fill("#input", "[[tool:mcp__oa__whoami {}]]")
        page.click("#sendBtn")
        page.wait_for_function("() => document.body.innerText.includes('client=dcr-')", timeout=30000)
        check("chat: the OAuth-protected MCP tool runs (tool result shows the registered client)", True)
        page.click("#settingsBtn")
        page.click(".tab[data-tab=tabMcp]")
        page.wait_for_selector("#mcpList [data-odisc]")
        page.once("dialog", lambda d: d.accept())
        page.click("#mcpList [data-odisc]")
        page.wait_for_function("() => document.querySelector('#mcpList').innerText.includes('OAuth: not connected')", timeout=10000)
        check("Disconnect → 'OAuth: not connected'", True)
        browser.close()
finally:
    srv.terminate()
    srv.wait(10)
check("no JavaScript errors", not js_errors, js_errors[:5])
log_text = open(os.path.join(TMP, "server.log")).read()
check("server log has no traceback", "Traceback" not in log_text, log_text[-1500:])
print("\n" + "=" * 40)
print(f"{passes[0]} PASS, {len(fails)} FAIL   (screenshots: {SHOTS})")
for f in fails:
    print("  FAIL:", f)
sys.exit(1 if fails else 0)

"""Headless-browser check of the retrieval / search / auto-memory settings (server mode, local SQLite).

Needs Playwright with a Chromium build (`pip install playwright && python -m playwright install
chromium-headless-shell`); prints SKIP without it. No keys: fake_llm.py and a fake Tavily endpoint.

Flow: add a provider → fetch models (types shown with their source) → add an embedding and a rerank model
by hand → detect a type with a test call → set the default chat, embedding and rerank models → choose
Tavily with a key (masked afterwards) and test it → toggle automatic memory off and on → chat; the
auto-saved memory shows as a notice and appears in the Long-term memory tab.

Run: python test_retrieval_ui.py   (optional: KITE_UI_SHOTS=/dir to keep screenshots)
"""
import json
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
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

import fake_llm  # noqa: E402

TMP = tempfile.mkdtemp(prefix="kiteui_")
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


LLM = serve(fake_llm.app) + "/v1"
tav = FastAPI()


@tav.post("/search")
async def tavily(request: Request):
    body = await request.json()
    if request.headers.get("authorization") != "Bearer tvly-ui-test-key-987654":
        return JSONResponse({"detail": {"error": "Unauthorized: missing or invalid API key."}}, status_code=401)
    return {"query": body["query"], "images": [], "response_time": "0.1",
            "results": [{"title": "UI Tavily hit", "url": "https://t.example/ui", "content": "snippet", "score": 1}]}


TAV = serve(tav)

port = free_port()
env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD", "LIBSQL_PATH")}
env.update({"HOST": "127.0.0.1", "KITE_LOCAL_DB": "1", "KITE_PASSWORD": "pw", "DATA_DIR": os.path.join(TMP, "data"),
            "KITE_ALLOW_PRIVATE_URLS": "1", "KITE_TAVILY_ENDPOINT": TAV + "/search", "PYTHONUNBUFFERED": "1"})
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

js_errors = []
try:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="en-US")
        page.on("pageerror", lambda e: js_errors.append(str(e)))
        page.on("console", lambda m: js_errors.append(m.text) if m.type == "error" else None)
        page.add_init_script("localStorage.setItem('kiteLang', 'en')")
        r = page.request.post(BASE + "/api/login", data={"password": "pw"})
        check("login with the password", r.ok, r.status)
        page.goto(BASE + "/")
        page.wait_for_selector("#settingsBtn")
        page.click("#settingsBtn")
        page.wait_for_selector("#retrSec:not(.hidden)")
        check("server mode shows the retrieval and web search sections",
              page.is_visible("#retrSec") and page.is_visible("#searchSec"))
        # provider
        page.click("#addProvBtn")
        page.fill("#pName", "Fake")
        page.fill("#pBase", LLM)
        page.fill("#pKey", "sk-ui-provider-key-1234567")
        page.click("#pSave")
        page.wait_for_selector("#provList button[data-act=models]")
        page.click("#provList button[data-act=models]")
        page.wait_for_selector('#modelList .modelItem.typed[data-m="text-embedding-3-small"]')
        row = page.locator('#modelList .modelItem.typed[data-m="text-embedding-3-small"]')
        check("fetched model list shows types: text-embedding-3-small = Embedding, guessed from name",
              row.locator("select.mtype").input_value() == "embedding" and "guessed from name" in row.locator(".tsrc").inner_text())
        row4 = page.locator('#modelList .modelItem.typed[data-m="gpt-4o"]')
        check("gpt-4o = Chat, marked 'unknown, assumed chat'",
              row4.locator("select.mtype").input_value() == "chat" and "assumed chat" in row4.locator(".tsrc").inner_text())
        check("type legend is visible", page.is_visible("#modelTypeHint") and page.is_visible("#addModelRow"))
        # manual models
        page.fill("#mAddId", "fake-embed")
        page.select_option("#mAddType", "embedding")
        page.click("#mAddBtn")
        page.wait_for_selector('#modelList .modelItem.typed[data-m="fake-embed"]')
        r = page.locator('#modelList .modelItem.typed[data-m="fake-embed"]')
        check("hand-added model shows 'set by you' and a remove button",
              "set by you" in r.locator(".tsrc").inner_text() and r.locator("[data-delentry]").count() == 1)
        page.fill("#mAddId", "fake-rerank")
        page.select_option("#mAddType", "rerank")
        page.click("#mAddBtn")
        page.wait_for_selector('#modelList .modelItem.typed[data-m="fake-rerank"]')
        # override a type via the select, then detect via probe
        page.locator('#modelList .modelItem.typed[data-m="gpt-4o-mini"] select.mtype').select_option("rerank")
        page.wait_for_function("""() => { const r = document.querySelector('#modelList .modelItem.typed[data-m="gpt-4o-mini"] .tsrc');
                                          return r && r.textContent.includes('set by you'); }""")
        check("changing the type in the list marks it 'set by you'", True)
        page.locator('#modelList .modelItem.typed[data-m="gpt-4o-mini"] [data-detect]').click()
        page.wait_for_function("() => document.querySelector('#modelStatus').textContent.includes('gpt-4o-mini')"
                               " && !document.querySelector('#modelStatus').textContent.includes('Detecting')")
        st = page.inner_text("#modelStatus")
        mini = api.get("/api/providers").json()["providers"][0]["models"]
        mini = next(m for m in mini if m["model"] == "gpt-4o-mini")
        check("🔍 detect does not override a type set by hand (status shown, still rerank/user)",
              "Chat" in st and "kept" in st and mini["type"] == "rerank" and mini["type_source"] == "user", (st, mini))
        page.locator('#modelList .modelItem.typed[data-m="gpt-4o-mini"] select.mtype').select_option("chat")
        page.wait_for_timeout(300)
        page.locator('#modelList .modelItem.typed[data-m="text-embedding-3-small"] [data-detect]').click()
        page.wait_for_function("""() => { const r = document.querySelector('#modelList .modelItem.typed[data-m="text-embedding-3-small"] .tsrc');
                                          return r && r.textContent.includes('tested'); }""")
        check("🔍 detect on a guessed model → 'tested' (probe)", True)
        # default chat model
        page.locator('#modelList .modelItem.typed[data-m="gpt-4o"] .mname').click()
        page.wait_for_function("() => (document.querySelector('#defaultBadge').textContent || '').includes('gpt-4o')")
        check("clicking a chat model sets the default chat model", api.get("/api/default").json()["model"] == "gpt-4o")
        # retrieval defaults
        page.wait_for_function("() => [...document.querySelectorAll('#rEmbed option')].some(o => o.textContent.includes('fake-embed'))")
        emb_opts = page.eval_on_selector_all("#rEmbed option", "els => els.map(e => e.textContent)")
        check("embedding picker lists only embedding models", any("fake-embed" in o for o in emb_opts)
              and not any("gpt-4o" in o for o in emb_opts), emb_opts)
        page.select_option("#rEmbed", label="Fake / fake-embed")
        page.wait_for_function("() => document.querySelector('#rMsg').textContent.includes('Saved')")
        page.select_option("#rRerank", label="Fake / fake-rerank")
        page.wait_for_timeout(400)
        ms = api.get("/api/memory-settings").json()
        check("default embedding and rerank models saved from the UI",
              (ms["embedding"] or {}).get("model") == "fake-embed" and (ms["rerank"] or {}).get("model") == "fake-rerank", ms)
        # chat model picker hides embedding / rerank models
        sel_opts = page.eval_on_selector_all("#modelSelect option", "els => els.map(e => e.textContent)")
        check("chat box model menu hides embedding / rerank models",
              "gpt-4o" in sel_opts and "text-embedding-3-small" not in sel_opts and "fake-rerank" not in sel_opts, sel_opts)
        # search
        page.select_option("#sProv", "tavily")
        check("Tavily selected: key field shown, SearXNG fields hidden",
              page.is_visible("#sTavilyKey") and not page.is_visible("#sSearxUrl"))
        page.fill("#sTavilyKey", "tvly-ui-test-key-987654")
        page.click("#sTest")
        page.wait_for_function("() => /results|✗/.test(document.querySelector('#sMsg').textContent)")
        msg = page.inner_text("#sMsg")
        check("🧪 Test search saves and runs Tavily", "UI Tavily hit" in msg, msg)
        ph = page.get_attribute("#sTavilyKey", "placeholder")
        check("saved key is shown masked, input cleared, full key not in the page",
              page.input_value("#sTavilyKey") == "" and "7654" in ph and "tvly-ui-test-key-987654" not in page.content(), ph)
        s = api.get("/api/search-settings").json()
        check("search provider saved as tavily", s["provider"] == "tavily" and s["has_tavily_key"])
        # auto memory toggle
        check("automatic memory is on by default, with the cost note",
              page.is_checked("#rAuto") and "one extra model call" in page.inner_text("#retrSec"))
        page.click("#rAuto")
        page.wait_for_timeout(400)
        off = api.get("/api/memory-settings").json()["auto_memory"]
        page.click("#rAuto")
        page.wait_for_timeout(400)
        on = api.get("/api/memory-settings").json()["auto_memory"]
        check("toggle saves off, then on", off is False and on is True, (off, on))
        page.locator("#retrSec").scroll_into_view_if_needed()
        page.screenshot(path=os.path.join(SHOTS, "settings_retrieval.png"), full_page=False)
        page.locator("#modelBox").scroll_into_view_if_needed()
        page.screenshot(path=os.path.join(SHOTS, "settings_models.png"), full_page=False)
        page.click("#settingsClose")
        # chat → auto memory
        page.fill("#input", "Hello! [[remember:I live in Taipei]]")
        page.click("#sendBtn")
        page.wait_for_function("() => document.body.innerText.includes('Remembered automatically')", timeout=30000)
        check("auto-saved memory appears as a notice in the chat", True)
        page.screenshot(path=os.path.join(SHOTS, "chat_auto_memory.png"))
        page.click("#settingsBtn")
        page.click(".tab[data-tab=tabMemory]")
        page.wait_for_function("() => document.querySelector('#memList').innerText.includes('I live in Taipei')")
        txt = page.inner_text("#memList")
        check("auto-saved memory is listed in the Long-term memory tab, tagged auto", "I live in Taipei" in txt and "#auto" in txt, txt)
        page.fill("#memSearch", "Taipei")
        page.wait_for_timeout(600)
        check("memory search box works with the embedding model set", "I live in Taipei" in page.inner_text("#memList"))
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

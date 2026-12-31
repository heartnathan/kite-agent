"""Model types, vector memory retrieval, rerank, web search providers and automatic memory.

No keys, no external services: fake_llm.py serves /v1/models, /v1/chat/completions, /v1/embeddings and
/v1/rerank; a fake search server in this file answers in the documented response shapes of Tavily
(POST /search), Jina (POST https://s.jina.ai/) and SearXNG (GET /search?format=json).

  1. model type detection from /models metadata (Cohere / OpenRouter / Jina / Mistral fields) and names
  2. migration of a database from before model types; model entries CRUD; settings defaults
  3. memory vectors: float32 BLOB round-trip and hybrid / rerank retrieval on SQLite, and on sqld
     (Turso HTTP protocol; set KITE_TEST_SQLD=/path/to/sqld, skipped otherwise)
  4. fallback to keyword search when embedding fails; dedup; parsing of extraction output
  5. search providers against the fake server, SSRF rules, missing keys
  6. real server processes (local SQLite, and sqld): model-entry / settings APIs, keys masked,
     auto memory on / off, dedup, cancelled run, extraction failure / timeout, tools in a chat

Run: python test_retrieval.py
"""
import json
import os
import random
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD", "KITE_LOCAL_DB", "KITE_ALLOW_PRIVATE_URLS"):
    os.environ.pop(k, None)
TMP = tempfile.mkdtemp(prefix="kiteretr_")
os.environ["DATA_DIR"] = TMP
os.environ["LIBSQL_PATH"] = os.path.join(TMP, "unit.db")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, RedirectResponse  # noqa: E402

import fake_llm  # noqa: E402

fails = []
passes = [0]


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:700]) if extra and not cond else ""), flush=True)
    if cond:
        passes[0] += 1
    else:
        fails.append(name)


def section(t):
    print(f"\n===== {t} =====", flush=True)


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

# ---------------------------------------------------------------- fake search server (documented shapes)
search_app = FastAPI()
SEARCH_CALLS = []


@search_app.post("/tavily/search")
async def f_tavily(request: Request):
    body = await request.json()
    SEARCH_CALLS.append(("tavily", dict(request.headers), body))
    if request.headers.get("authorization") != "Bearer tvly-test-key-123456":
        return JSONResponse({"detail": {"error": "Unauthorized: missing or invalid API key."}}, status_code=401)
    n = int(body.get("max_results") or 10)
    return {"query": body.get("query"), "answer": None, "images": [], "response_time": "0.5",
            "results": [{"title": f"Tavily result {i}", "url": f"https://t.example/{i}",
                         "content": f"<b>tavily</b> snippet {i}", "score": 0.9, "raw_content": None,
                         "favicon": None} for i in range(n)], "request_id": "x"}


@search_app.post("/jina/")
async def f_jina(request: Request):
    body = await request.json()
    SEARCH_CALLS.append(("jina", dict(request.headers), body))
    h = request.headers
    if h.get("authorization") != "Bearer jina_testkey_0123456789abcdef":
        return JSONResponse({"code": 401, "status": 40103, "message": "Invalid API key"}, status_code=401)
    if h.get("accept") != "application/json":
        return JSONResponse({"code": 400, "message": "expected Accept: application/json"}, status_code=400)
    n = int(body.get("num") or 5)
    return {"code": 200, "status": 20000, "data": [
        {"title": f"Jina result {i}", "url": f"https://j.example/{i}", "description": f"jina snippet {i}",
         "content": "" if h.get("x-respond-with") == "no-content" else "full page", "usage": {"tokens": 1}}
        for i in range(n)], "meta": {"usage": {"tokens": 1}}}


@search_app.get("/searx/search")
async def f_searx(request: Request):
    q = request.query_params
    SEARCH_CALLS.append(("searxng", dict(request.headers), dict(q)))
    if q.get("format") != "json":
        return JSONResponse({"error": "format not allowed"}, status_code=403)
    return {"query": q.get("q"), "number_of_results": 0, "answers": [], "corrections": [], "infoboxes": [],
            "suggestions": [], "unresponsive_engines": [],
            "results": [{"url": f"https://s.example/{i}", "title": f"SearX result {i}", "content": f"searx snippet {i}",
                         "engine": "duckduckgo", "engines": ["duckduckgo"], "score": 1.0, "category": "general"}
                        for i in range(8)]}


@search_app.get("/searxoff/search")
async def f_searx_off(request: Request):
    return JSONResponse({"error": "forbidden"}, status_code=403)


@search_app.get("/redirect/search")
async def f_redirect(request: Request):
    return RedirectResponse("http://169.254.169.254/latest/meta-data/", status_code=302)


SEARCH = serve(search_app)

import db as db_mod  # noqa: E402
import llm as llm_mod  # noqa: E402
import memsearch  # noqa: E402
import tools  # noqa: E402

# ================================================================ 1. type detection
section("model type detection")
C = llm_mod.classify_model
check("Cohere endpoints [rerank] → rerank / metadata", C({"name": "rerank-v3.5", "id": "rerank-v3.5", "endpoints": ["rerank"]}) == ("rerank", "metadata"))
check("Cohere endpoints [embed] → embedding / metadata", C({"id": "embed-v4.0", "endpoints": ["embed", "classify"]}) == ("embedding", "metadata"))
check("Cohere endpoints [chat] → chat / metadata", C({"id": "command-a", "endpoints": ["chat", "generate"]}) == ("chat", "metadata"))
check("OpenRouter output_modalities embeddings → embedding / metadata",
      C({"id": "openai/text-embedding-3-large", "architecture": {"output_modalities": ["embeddings"]}}) == ("embedding", "metadata"))
check("OpenRouter endpoints /api/v1/rerank → rerank / metadata",
      C({"id": "cohere/rerank-x", "endpoints": ["/api/v1/rerank"], "architecture": {"output_modalities": ["rerank"]}}) == ("rerank", "metadata"))
check("OpenRouter chat endpoints → chat / metadata",
      C({"id": "openai/gpt-4", "endpoints": ["/api/v1/chat/completions", "/api/v1/messages"],
         "architecture": {"output_modalities": ["text"]}}) == ("chat", "metadata"))
check("Jina output_modalities [embeddings] → embedding / metadata",
      C({"id": "jina-clip-v2", "output_modalities": ["embeddings"]}) == ("embedding", "metadata"))
check("Jina reranker (output_modalities [text]) → rerank / name",
      C({"id": "jina-reranker-v3", "output_modalities": ["text"]}) == ("rerank", "name"))
check("Mistral capabilities.embedding → embedding / metadata",
      C({"id": "mistral-embed", "capabilities": {"embedding": True, "completion_chat": False}}) == ("embedding", "metadata"))
check("Mistral capabilities.completion_chat → chat / metadata",
      C({"id": "mistral-large-latest", "capabilities": {"completion_chat": True}}) == ("chat", "metadata"))
check("OpenAI-style entry: name 'text-embedding-3-small' → embedding / name",
      C({"id": "text-embedding-3-small", "object": "model", "owned_by": "openai"}) == ("embedding", "name"))
check("plain id 'rerank-2.5' → rerank / name", C("rerank-2.5") == ("rerank", "name"))
check("unknown id → chat / default", C({"id": "gpt-4o", "object": "model"}) == ("chat", "default"))

# list_models over HTTP with metadata-shaped lists
meta_app = FastAPI()


@meta_app.get("/cohere/models")
def m_cohere():
    return {"models": [{"name": "command-a-03-2025", "endpoints": ["chat"]},
                       {"name": "embed-v4.0", "endpoints": ["embed"]},
                       {"name": "rerank-v3.5", "endpoints": ["rerank"]}], "next_page_token": None}


@meta_app.get("/jina/models")
def m_jina():
    return {"data": [{"id": "jina-ai/jina-embeddings-v3", "output_modalities": ["embeddings"]},
                     {"id": "jina-ai/jina-reranker-v3", "output_modalities": ["text"]}]}


META = serve(meta_app)
det = llm_mod.list_models_detailed({"base_url": META + "/cohere", "api_key": ""})
check("Cohere-style list (name, endpoints) is read: 3 models typed by metadata",
      [(d["id"], d["type"], d["type_source"]) for d in det] ==
      [("command-a-03-2025", "chat", "metadata"), ("embed-v4.0", "embedding", "metadata"), ("rerank-v3.5", "rerank", "metadata")], det)
check("list_models still returns plain ids", llm_mod.list_models({"base_url": META + "/cohere"}) ==
      ["command-a-03-2025", "embed-v4.0", "rerank-v3.5"])
det = llm_mod.list_models_detailed({"base_url": META + "/jina"})
check("jina-ai/ prefix kept for hosts other than api.jina.ai", det[0]["id"] == "jina-ai/jina-embeddings-v3", det)
check("jina-ai/ prefix stripped for api.jina.ai", llm_mod._clean_model_id("jina-ai/jina-reranker-v3", "https://api.jina.ai/v1") == "jina-reranker-v3")

# ================================================================ 2. migration + entries
section("migration of an old database, model entries")
OLD = os.path.join(TMP, "old.db")
con = sqlite3.connect(OLD)
con.executescript("""
CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, api_key TEXT DEFAULT '',
  timeout REAL DEFAULT 300, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, tags TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO providers VALUES ('pv_old', 'Old', 'http://x/v1', 'sk-oldkey-1234567890', 300, '2025-01-01', '2025-01-01');
INSERT INTO memories VALUES ('mem_old', 'I prefer tea', '', '2025-01-01T00:00:00Z');
INSERT INTO settings VALUES ('default_provider', 'pv_old'), ('default_model', 'gpt-4o');
""")
con.commit()
con.close()
os.environ["LIBSQL_PATH"] = OLD
odb = db_mod.DB()
tabs = {r["name"] for r in odb.query("SELECT name FROM sqlite_master WHERE type='table'")}
check("old DB: provider_models and memory_vectors created", {"provider_models", "memory_vectors"} <= tabs, tabs)
check("old DB: provider, memory and default model kept",
      odb.get_provider("pv_old")["api_key"] == "sk-oldkey-1234567890" and odb.list_memories()[0]["id"] == "mem_old"
      and odb.get_default() == {"provider_id": "pv_old", "model": "gpt-4o"})
check("old DB: auto memory defaults to on, search to DuckDuckGo, no embedding model",
      odb.get_auto_memory() is True and odb.get_search_config()["provider"] == "duckduckgo"
      and odb.get_model_setting(db_mod.SETTING_EMBEDDING_MODEL) is None)
odb.close()
odb = db_mod.DB()     # opening twice is harmless
check("old DB: second open is a no-op", odb.get_provider("pv_old") is not None)
odb.close()

os.environ["LIBSQL_PATH"] = os.path.join(TMP, "unit.db")
D = db_mod.DB()
D.create_provider("pv_a", {"name": "A", "base_url": LLM, "api_key": ""})
D.sync_provider_models("pv_a", [{"id": "gpt-4o", "type": "chat", "type_source": "default"},
                                {"id": "text-embedding-3-small", "type": "embedding", "type_source": "name"},
                                {"id": "old-model", "type": "chat", "type_source": "default"}])
check("sync stores detected entries", [(r["model"], r["type"]) for r in D.list_provider_models("pv_a")] ==
      [("gpt-4o", "chat"), ("old-model", "chat"), ("text-embedding-3-small", "embedding")])
D.upsert_provider_model("pv_a", "gpt-4o", "rerank", "user")
D.upsert_provider_model("pv_a", "hand-added", "embedding", "user", manual=True)
D.sync_provider_models("pv_a", [{"id": "gpt-4o", "type": "chat", "type_source": "default"},
                                {"id": "text-embedding-3-small", "type": "embedding", "type_source": "name"}])
rows = {r["model"]: r for r in D.list_provider_models("pv_a")}
check("re-sync keeps a type set by the user", rows["gpt-4o"]["type"] == "rerank" and rows["gpt-4o"]["type_source"] == "user")
check("re-sync keeps a hand-added model, drops a model the provider no longer lists",
      "hand-added" in rows and rows["hand-added"]["manual"] and "old-model" not in rows, list(rows))
D.upsert_provider_model("pv_a", "gpt-4o", "chat", "metadata")
check("detection never overwrites a user type", D.get_provider_model("pv_a", "gpt-4o")["type_source"] == "user")
big = [{"id": f"m-{i:03d}", "type": "chat", "type_source": "default"} for i in range(250)]
D.sync_provider_models("pv_a", big)
check("250 models stored in batches", len([r for r in D.list_provider_models("pv_a") if r["model"].startswith("m-")]) == 250)
D.set_model_setting(db_mod.SETTING_EMBEDDING_MODEL, {"provider_id": "pv_a", "model": "hand-added"})
D.delete_provider_model("pv_a", "hand-added")
check("deleting a model clears it as a default", D.get_model_setting(db_mod.SETTING_EMBEDDING_MODEL) is None)
D.create_provider("pv_gone", {"name": "G", "base_url": LLM})
D.set_model_setting(db_mod.SETTING_RERANK_MODEL, {"provider_id": "pv_gone", "model": "x-rerank"})
D.upsert_provider_model("pv_gone", "x-rerank", "rerank", "user", manual=True)
D.delete_provider("pv_gone")
check("deleting a provider removes its models and clears defaults pointing at it",
      D.get_model_setting(db_mod.SETTING_RERANK_MODEL) is None and not D.list_provider_models("pv_gone"))
pub = db_mod.public_search_config({"provider": "tavily", "tavily_key": "tvly-abcdefghijklmnop1234", "searxng_url": "https://s"})
check("public_search_config masks keys", "tvly-abcdefghijklmnop1234" not in json.dumps(pub) and pub["has_tavily_key"]
      and pub["tavily_key_masked"].endswith("1234") and pub["has_jina_key"] is False, pub)

# ================================================================ 3. vectors + retrieval
section("memory vectors and hybrid retrieval (SQLite)")
for dim in (1, 3, 64, 1536):
    v = [random.uniform(-1, 1) for _ in range(dim)]
    blob, d2 = memsearch.pack(v)
    D.set_memory_vector("mem_x", f"m{dim}", d2, blob)
    back = D.get_memory_vectors(f"m{dim}")["mem_x"]
    check(f"float32 BLOB round-trip on SQLite (dim {dim})", back[0] == dim and bytes(back[1]) == blob)


def run_retrieval_suite(DBX, label):
    for m in DBX.list_memories():
        DBX.delete_memory(m["id"])
    DBX.create_provider("pv_r", {"name": "R", "base_url": LLM, "api_key": ""})
    mems = [DBX.add_memory(t) for t in ("My cat is named Mochi", "I drive an old red car to work",
                                         "I like green tea in the morning", "pinned: I live in Lisbon")]
    R = memsearch.Retriever(DBX)
    check(f"[{label}] no embedding model: keyword search (feline finds nothing)", R.search("feline", 5) == [])
    DBX.set_model_setting(db_mod.SETTING_EMBEDDING_MODEL, {"provider_id": "pv_r", "model": "fake-embed"})
    n_before = len(fake_llm.EMBED_CALLS)
    hits = R.search("feline", 3)
    check(f"[{label}] vector search: 'feline' finds the cat memory first", hits and hits[0]["id"] == mems[0]["id"],
          [h["content"] for h in hits])
    stored = DBX.get_memory_vectors("fake-embed")
    check(f"[{label}] lazy embedding stored vectors for all 4 memories", set(stored) == {m["id"] for m in mems})
    R.search("vehicle", 3)
    check(f"[{label}] next search embeds only the query (vectors reused)",
          len(fake_llm.EMBED_CALLS) - n_before == 3 and len(fake_llm.EMBED_CALLS[-1]["input"]) == 1,
          [len(c["input"]) for c in fake_llm.EMBED_CALLS[n_before:]])
    hits = R.search("vehicle", 2, with_scores=True)
    check(f"[{label}] hybrid: 'vehicle' → car memory first, scores attached",
          hits[0]["id"] == mems[1]["id"] and hits[0]["_score"]["cosine"] > 0, hits[:1])
    hits = R.search("green tea morning", 2, with_scores=True)
    check(f"[{label}] hybrid: keyword part counts (tea memory first, keyword=1.0)",
          hits[0]["id"] == mems[2]["id"] and hits[0]["_score"]["keyword"] == 1.0)
    new = DBX.add_memory("My kitty sleeps all day")
    check(f"[{label}] index_memory embeds a new memory on save", R.index_memory(new) and new["id"] in DBX.get_memory_vectors("fake-embed"))
    # rerank (Cohere / Jina shape)
    DBX.set_model_setting(db_mod.SETTING_RERANK_MODEL, {"provider_id": "pv_r", "model": "fake-rerank"})
    hits = R.search("cat", 3, with_scores=True)
    check(f"[{label}] rerank (results[] shape) reorders: the 'pinned' memory jumps to first",
          hits[0]["id"] == mems[3]["id"] and "rerank" in hits[0]["_score"], [h["content"] for h in hits])
    check(f"[{label}] rerank request is {{model, query, documents}}",
          set(fake_llm.RERANK_CALLS[-1]) == {"model", "query", "documents"})
    DBX.set_model_setting(db_mod.SETTING_RERANK_MODEL, {"provider_id": "pv_r", "model": "fake-rerank-voyage"})
    hits = R.search("cat", 3)
    check(f"[{label}] rerank (Voyage data[] shape) gives the same order", hits[0]["id"] == mems[3]["id"])
    DBX.set_model_setting(db_mod.SETTING_RERANK_MODEL, {"provider_id": "pv_r", "model": "fake-rerank-fail"})
    hits = R.search("feline", 2)
    check(f"[{label}] rerank failure keeps the hybrid order", hits[0]["id"] in (mems[0]["id"], new["id"]))
    DBX.set_model_setting(db_mod.SETTING_RERANK_MODEL, None)
    # dimension / model change
    DBX.set_model_setting(db_mod.SETTING_EMBEDDING_MODEL, {"provider_id": "pv_r", "model": "fake-embed-32"})
    hits = R.search("feline", 2)
    check(f"[{label}] another embedding model gets its own vectors (dim 32)",
          hits[0]["id"] in (mems[0]["id"], new["id"]) and
          all(d == 32 for d, _ in DBX.get_memory_vectors("fake-embed-32").values()))
    # fallback
    DBX.set_model_setting(db_mod.SETTING_EMBEDDING_MODEL, {"provider_id": "pv_r", "model": "fake-embed-fail"})
    memsearch._logged.clear()
    kw = tools.search_memories(DBX.list_memories(), "green tea", 5)
    got = R.search("green tea", 5)
    got2 = R.search("red car", 5)
    check(f"[{label}] embedding failure → same result as keyword search", [m["id"] for m in got] == [m["id"] for m in kw])
    check(f"[{label}] embedding failure is logged once", len([k for k in memsearch._logged if k.startswith("embedding failed")]) == 1,
          memsearch._logged)
    check(f"[{label}] keyword fallback still works for another query", got2 and got2[0]["id"] == mems[1]["id"])
    check(f"[{label}] index_memory failure is not raised", R.index_memory(new) is False)
    # dedup
    DBX.set_model_setting(db_mod.SETTING_EMBEDDING_MODEL, {"provider_id": "pv_r", "model": "fake-embed"})
    allm = DBX.list_memories()
    check(f"[{label}] dedup: same text with different case/punctuation is a duplicate (keyword)",
          memsearch.keyword_duplicate("my cat is named mochi!", allm))
    check(f"[{label}] dedup: 'My feline is named Mochi' is not a keyword duplicate but is a vector duplicate",
          not memsearch.keyword_duplicate("My feline is named Mochi", allm) and R.is_duplicate("My feline is named Mochi", allm))
    check(f"[{label}] dedup: a new fact is not a duplicate", not R.is_duplicate("I work as a nurse in Porto", allm))
    DBX.delete_memory(new["id"])
    check(f"[{label}] deleting a memory deletes its vectors", new["id"] not in DBX.get_memory_vectors("fake-embed"))
    DBX.delete_provider("pv_r")


run_retrieval_suite(D, "sqlite")

section("auto-memory helpers")
P = memsearch.parse_extraction
check("parse: fenced JSON", P('```json\n{"memories": [{"content": "I use vim", "tags": ["tools"]}]}\n```') ==
      [{"content": "I use vim", "tags": "tools"}])
check("parse: prose around JSON", P('Sure! {"memories": [{"content": "I live in Oslo"}]} done') == [{"content": "I live in Oslo", "tags": ""}])
check("parse: junk → []", P("no json here") == [] and P("") == [])
check("parse: at most 3", len(P(json.dumps({"memories": [{"content": f"fact {i}"} for i in range(6)]}))) == 3)
check("parse: secrets are dropped", P(json.dumps({"memories": [{"content": "My key is sk-abcdefghijklmnop1234"},
                                                                {"content": "password: hunter2"},
                                                                {"content": "I like jazz"}]})) == [{"content": "I like jazz", "tags": ""}])

# ================================================================ 4. search providers
section("web search providers (fake server, documented shapes)")
os.environ["KITE_ALLOW_PRIVATE_URLS"] = "1"
tools.TAVILY_ENDPOINT = SEARCH + "/tavily/search"
tools.JINA_SEARCH_ENDPOINT = SEARCH + "/jina/"
r = tools.search_web("kite", 3, config={"provider": "tavily", "tavily_key": "tvly-test-key-123456"})
check("Tavily: 3 results, same output shape, html stripped",
      r["ok"] and r["provider"] == "tavily" and len(r["results"]) == 3 and
      r["results"][0] == {"title": "Tavily result 0", "url": "https://t.example/0", "snippet": "tavily snippet 0"}, r)
hdr, body = SEARCH_CALLS[-1][1], SEARCH_CALLS[-1][2]
check("Tavily request: POST JSON {query, max_results}, Authorization: Bearer", body.get("query") == "kite"
      and body.get("max_results") == 3 and hdr.get("authorization") == "Bearer tvly-test-key-123456")
r = tools.search_web("kite", 3, config={"provider": "tavily", "tavily_key": "tvly-wrong"})
check("Tavily: bad key → ok false with the API's message", not r["ok"] and "401" in r["error"] and "invalid API key" in r["error"], r)
r = tools.search_web("kite", 3, config={"provider": "tavily"})
check("Tavily: no key → clear error, no request", not r["ok"] and "API key" in r["error"])
r = tools.search_web("kite", 4, config={"provider": "jina", "jina_key": "jina_testkey_0123456789abcdef"})
check("Jina: 4 results from data[] (title/url/description)", r["ok"] and len(r["results"]) == 4 and
      r["results"][1] == {"title": "Jina result 1", "url": "https://j.example/1", "snippet": "jina snippet 1"}, r)
hdr, body = SEARCH_CALLS[-1][1], SEARCH_CALLS[-1][2]
check("Jina request: Bearer, Accept: application/json, X-Respond-With: no-content, {q, num}",
      hdr.get("authorization") == "Bearer jina_testkey_0123456789abcdef" and hdr.get("accept") == "application/json"
      and hdr.get("x-respond-with") == "no-content" and body == {"q": "kite", "num": 4}, (hdr, body))
r = tools.search_web("kite", 5, config={"provider": "searxng", "searxng_url": SEARCH + "/searx"})
check("SearXNG: 5 of 8 results (url/title/content)", r["ok"] and len(r["results"]) == 5 and
      r["results"][0] == {"title": "SearX result 0", "url": "https://s.example/0", "snippet": "searx snippet 0"}, r)
check("SearXNG request: GET /search?q=…&format=json", SEARCH_CALLS[-1][2] == {"q": "kite", "format": "json"})
r = tools.search_web("kite", 2, config={"provider": "searxng", "searxng_url": SEARCH + "/searx/search", "searxng_key": "abc"})
check("SearXNG: base URL ending in /search accepted; optional key sent as Bearer",
      r["ok"] and SEARCH_CALLS[-1][1].get("authorization") == "Bearer abc")
r = tools.search_web("kite", 2, config={"provider": "searxng", "searxng_url": SEARCH + "/searxoff"})
check("SearXNG with json disabled (403) → ok false", not r["ok"] and "403" in r["error"])
r = tools.search_web("kite", 2, config={"provider": "searxng", "searxng_url": SEARCH + "/redirect"})
check("SearXNG redirect is not followed", not r["ok"] and "redirect" in r["error"], r)
r = tools.search_web("kite", 2, config={"provider": "searxng"})
check("SearXNG without URL → clear error", not r["ok"] and "base URL" in r["error"])
r = tools.search_web("kite", 2, config={"provider": "searxng", "searxng_url": "http://169.254.169.254"})
check("SearXNG at the cloud metadata address is blocked even with KITE_ALLOW_PRIVATE_URLS=1", not r["ok"] and "blocked" in r["error"], r)
os.environ.pop("KITE_ALLOW_PRIVATE_URLS")
r = tools.search_web("kite", 2, config={"provider": "searxng", "searxng_url": SEARCH + "/searx"})
check("SearXNG on 127.0.0.1 is blocked by default (same rule as web_fetch)", not r["ok"] and "blocked" in r["error"], r)
r = tools.search_web("kite", 2, config={"provider": "tavily", "tavily_key": "tvly-test-key-123456"})
check("Tavily endpoint override on 127.0.0.1 is also blocked by default", not r["ok"] and "blocked" in r["error"])
os.environ["KITE_ALLOW_PRIVATE_URLS"] = "1"
n = len(SEARCH_CALLS)
r = tools.search_web("", 2, config={"provider": "tavily", "tavily_key": "x"})
check("empty query refused before any request", not r["ok"] and len(SEARCH_CALLS) == n)


# ================================================================ 5. sqld unit tests
SQLD = os.environ.get("KITE_TEST_SQLD", "")
SQ_URL = None
SQ_PROCS = []


def start_sqld(name):
    port = free_port()
    proc = subprocess.Popen([SQLD, "--db-path", os.path.join(TMP, f"sqld_{name}"), "--http-listen-addr",
                             f"127.0.0.1:{port}"], stdout=open(os.path.join(TMP, f"sqld_{name}.log"), "w"),
                            stderr=subprocess.STDOUT)
    SQ_PROCS.append(proc)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(url + "/health", timeout=1, trust_env=False)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    return url


if not SQLD or not os.path.isfile(SQLD):
    print("SKIP sqld tests (set KITE_TEST_SQLD to a libsql-server `sqld` binary)")
else:
    section("memory vectors on sqld (Turso HTTP protocol)")
    unit_url = start_sqld("unit")
    SQ_URL = start_sqld("server")
    os.environ["DATABASE_URL"], os.environ["TURSO_AUTH_TOKEN"] = unit_url, "unused"
    T = db_mod.DB()
    os.environ.pop("DATABASE_URL")
    os.environ.pop("TURSO_AUTH_TOKEN")
    check("sqld DB is in turso mode", T.mode == "turso")
    okall = True
    for dim in (1, 2, 3, 5, 64, 768, 1024, 1536, 3072):     # every base64 padding length
        v = [random.uniform(-1, 1) for _ in range(dim)]
        blob, d2 = memsearch.pack(v)
        T.set_memory_vector("mem_y", f"s{dim}", d2, blob)
        back = T.get_memory_vectors(f"s{dim}")["mem_y"]
        if back[0] != dim or bytes(back[1]) != blob or memsearch.unpack(back[1], dim) is None:
            okall = False
    check("float32 BLOB round-trip through sqld (dims 1..3072, all base64 padding lengths)", okall)
    T.sync_provider_models("pv_t", [{"id": f"m{i}", "type": "chat", "type_source": "default"} for i in range(120)])
    check("batched model upsert on sqld (120 models)", len(T.list_provider_models("pv_t")) == 120)
    run_retrieval_suite(T, "sqld")
    T.close()


# ================================================================ 6. server processes
PROCS = []


def start_server(name, extra):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_DIR", "LIBSQL_PATH", "DATABASE_URL",
                                                             "TURSO_AUTH_TOKEN", "KITE_LOCAL_DB")}
    data = os.path.join(TMP, f"data_{name}")
    os.makedirs(data, exist_ok=True)
    env.update({"HOST": "127.0.0.1", "KITE_PASSWORD": "pw", "DATA_DIR": data, "PYTHONUNBUFFERED": "1",
                "KITE_LLM_RETRY_DELAY": "0.01", "KITE_ALLOW_PRIVATE_URLS": "1",
                "KITE_TAVILY_ENDPOINT": SEARCH + "/tavily/search", "KITE_JINA_SEARCH_ENDPOINT": SEARCH + "/jina/",
                "KITE_AUTO_MEMORY_TIMEOUT": "1.5"})
    env.update(extra)
    log = open(os.path.join(TMP, f"server_{name}.log"), "w")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port),
                          "--log-level", "warning"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(p)
    base = f"http://127.0.0.1:{port}"
    for _ in range(300):
        if p.poll() is not None:
            break
        try:
            if httpx.get(base + "/api/health", timeout=1, trust_env=False).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    return p, httpx.Client(base_url=base, headers={"Authorization": "Bearer pw"}, timeout=60, trust_env=False), log.name


def parse_sse(text):
    out = []
    for block in text.split("\n\n"):
        data = [ln[5:].strip() for ln in block.split("\n") if ln.startswith("data:")]
        if data:
            try:
                out.append(json.loads("\n".join(data)))
            except ValueError:
                pass
    return out


def chat(c, msg, sid=None, agent="builtin", rid=None, mode="root"):
    body = {"agent_id": agent, "message": msg, "permission_mode": mode}
    if sid:
        body["session_id"] = sid
    if rid:
        body["run_id"] = rid
    buf = ""
    with c.stream("POST", "/api/chat", json=body, timeout=120) as r:
        for chunk in r.iter_text():
            buf += chunk
    evs = parse_sse(buf)
    return evs, next((e.get("session_id") for e in evs if e.get("type") == "run_started"), None)


def server_scenario(label, extra, db_open):
    section(f"server process: {label}")
    p, c, logname = start_server(label, extra)
    try:
        r = c.post("/api/providers", json={"name": "Fake", "base_url": LLM, "api_key": "sk-fakeprovider-abcdef123456"})
        pid = r.json()["provider"]["id"]
        r = c.post(f"/api/providers/{pid}/models")
        j = r.json()
        ent = {e["model"]: e for e in j.get("entries", [])}
        check(f"[{label}] fetch models: entries typed (embedding by name, chat by default)",
              r.status_code == 200 and ent["text-embedding-3-small"]["type"] == "embedding"
              and ent["text-embedding-3-small"]["type_source"] == "name"
              and ent["gpt-4o"]["type"] == "chat" and ent["gpt-4o"]["type_source"] == "default"
              and j["models"] == sorted(j["models"]) and "gpt-4o" in j["models"], j)
        r = c.post(f"/api/providers/{pid}/model-entries", json={"model": "fake-embed", "type": "embedding"})
        check(f"[{label}] add a model by hand (not in /models) with its type",
              r.status_code == 200 and r.json()["entry"] == {"model": "fake-embed", "type": "embedding",
                                                             "type_source": "user", "manual": True}, r.text)
        c.post(f"/api/providers/{pid}/model-entries", json={"model": "fake-rerank", "type": "rerank"})
        r = c.post(f"/api/providers/{pid}/model-entries", json={"model": "gpt-4o-mini", "type": "rerank"})
        check(f"[{label}] override a detected type by hand", r.json()["entry"]["type_source"] == "user"
              and r.json()["entry"]["manual"] is False)
        r = c.post(f"/api/providers/{pid}/models")
        ent = {e["model"]: e for e in r.json()["entries"]}
        check(f"[{label}] re-fetch keeps hand-added models and user types",
              "fake-embed" in ent and ent["gpt-4o-mini"]["type"] == "rerank" and ent["gpt-4o-mini"]["type_source"] == "user")
        r = c.post(f"/api/providers/{pid}/model-entries", json={"model": "gpt-4o-mini", "type": "chat"})
        r = c.post(f"/api/providers/{pid}/model-entries", json={"model": "x", "type": "image"})
        check(f"[{label}] invalid type refused (422)", r.status_code == 422)
        r = c.post(f"/api/providers/{pid}/model-entries/detect", json={"model": "fake-embed-probe"})
        check(f"[{label}] detect: /embeddings answers → embedding (probe)", r.json()["type"] == "embedding"
              and r.json()["entry"]["type_source"] == "probe", r.text)
        r = c.post(f"/api/providers/{pid}/model-entries/detect", json={"model": "probe-rerank-1"})
        check(f"[{label}] detect: /embeddings 404, /rerank answers → rerank", r.json()["type"] == "rerank", r.text)
        r = c.post(f"/api/providers/{pid}/model-entries/detect", json={"model": "gpt-4o"})
        check(f"[{label}] detect: only /chat/completions answers → chat", r.json()["type"] == "chat", r.text)
        r = c.delete(f"/api/providers/{pid}/model-entries", params={"model": "probe-rerank-1"})
        check(f"[{label}] delete a model entry", r.status_code == 200 and
              all(e["model"] != "probe-rerank-1" for e in r.json()["entries"]))
        r = c.get("/api/providers")
        pv = r.json()["providers"][0]
        check(f"[{label}] /api/providers lists models with types and masks the key",
              any(m["model"] == "fake-embed" and m["type"] == "embedding" for m in pv["models"])
              and "sk-fakeprovider-abcdef123456" not in r.text and pv["api_key_masked"].endswith("3456"))
        # memory settings
        r = c.put("/api/memory-settings", json={"embedding": {"provider_id": pid, "model": "gpt-4o"}})
        check(f"[{label}] a chat model cannot be the embedding model (400)", r.status_code == 400, r.text)
        r = c.put("/api/memory-settings", json={"embedding": {"provider_id": pid, "model": "fake-embed"},
                                                "rerank": {"provider_id": pid, "model": "fake-rerank"}})
        j = r.json()
        check(f"[{label}] set default embedding + rerank models",
              j["embedding"] == {"provider_id": pid, "model": "fake-embed"} and j["rerank"]["model"] == "fake-rerank"
              and j["auto_memory"] is True and j["memory_model"] is None, j)
        r = c.put("/api/memory-settings", json={"rerank": {"provider_id": "", "model": ""}})
        check(f"[{label}] rerank is optional (cleared), embedding unchanged",
              r.json()["rerank"] is None and r.json()["embedding"]["model"] == "fake-embed")
        r = c.put("/api/memory-settings", json={"embedding": {"provider_id": "pv_nope", "model": "x"}})
        check(f"[{label}] unknown provider → 404", r.status_code == 404)
        # search settings
        r = c.put("/api/search-settings", json={"provider": "tavily", "tavily_key": "tvly-test-key-123456",
                                                "jina_key": "jina_testkey_0123456789abcdef", "searxng_url": SEARCH + "/searx"})
        j = r.json()
        check(f"[{label}] search settings saved; keys masked in the response",
              j["provider"] == "tavily" and j["has_tavily_key"] and "tvly-test-key-123456" not in r.text
              and "jina_testkey_0123456789abcdef" not in r.text, j)
        r = c.get("/api/search-settings")
        check(f"[{label}] GET search settings never returns a full key",
              "tvly-test-key-123456" not in r.text and "jina_testkey_0123456789abcdef" not in r.text
              and r.json()["tavily_key_masked"])
        r = c.put("/api/search-settings", json={"provider": "brave"})
        check(f"[{label}] unknown search provider refused (422)", r.status_code == 422)
        r = c.put("/api/search-settings", json={"searxng_url": "ftp://x"})
        check(f"[{label}] SearXNG URL must be http(s)", r.status_code == 400)
        r = c.put("/api/search-settings", json={"provider": "jina", "tavily_key": ""})
        check(f"[{label}] empty key keeps the saved one", r.json()["has_tavily_key"] and r.json()["provider"] == "jina")
        r = c.post("/api/search-settings/test", json={"query": "hello"})
        check(f"[{label}] search test endpoint (Jina)", r.json()["ok"] and r.json()["results"][0]["title"] == "Jina result 0", r.text)
        c.put("/api/search-settings", json={"provider": "tavily"})
        r = c.put("/api/search-settings", json={"clear_jina_key": True})
        check(f"[{label}] clear a saved key", r.json()["has_jina_key"] is False)
        r = c.get("/api/health")
        # chat: default model
        c.put("/api/default", json={"provider_id": pid, "model": "gpt-4o"})
        n0 = len(fake_llm.EXTRACT_CALLS)
        evs, sid = chat(c, "Hi there [[remember:I live in Taipei]] [[remember:I use a Mac]]")
        types = [e["type"] for e in evs]
        saved = [e["memory"] for e in evs if e["type"] == "memory_saved"]
        check(f"[{label}] auto memory: two memories saved after the reply, before stream_end",
              len(saved) == 2 and types.index("done") < types.index("memory_saved") < types.index("stream_end")
              and types[-1] == "stream_end", types)
        check(f"[{label}] auto memory: exactly one extra model call", len(fake_llm.EXTRACT_CALLS) - n0 == 1)
        check(f"[{label}] auto memory: extraction used the chat model, no streaming, temperature 0",
              fake_llm.EXTRACT_CALLS[-1]["model"] == "gpt-4o" and not fake_llm.EXTRACT_CALLS[-1].get("stream")
              and fake_llm.EXTRACT_CALLS[-1].get("temperature") == 0)
        mems = c.get("/api/memories").json()["memories"]
        check(f"[{label}] auto memories appear in the memory list, tagged auto",
              {m["content"] for m in mems} >= {"I live in Taipei", "I use a Mac"} and all("auto" in m["tags"] for m in mems))
        check(f"[{label}] auto memories got vectors on save", set(m["id"] for m in saved) <= set(db_open().get_memory_vectors("fake-embed")))
        evs, _ = chat(c, "again [[remember:I live in Taipei]] [[remember:i live in taipei.]]", sid=sid)
        check(f"[{label}] dedup: an existing memory is not saved again",
              not [e for e in evs if e["type"] == "memory_saved"] and len(c.get("/api/memories").json()["memories"]) == 2)
        evs, _ = chat(c, "[[remember:I have a cat called Mochi]]", sid=sid)
        evs, _ = chat(c, "[[remember:I have a feline called Mochi]]", sid=sid)
        check(f"[{label}] dedup by vector similarity (feline ≈ cat)", not [e for e in evs if e["type"] == "memory_saved"])
        # memory_search tool uses vectors
        evs, _ = chat(c, '[[tool:memory_search {"query": "kitty"}]]', sid=sid)
        tr = next((e for e in evs if e["type"] == "tool_result"), {})
        check(f"[{label}] memory_search tool finds the cat memory by meaning ('kitty')",
              "Mochi" in (tr.get("output") or "").split("Taipei")[0] if tr else False, tr)
        evs, _ = chat(c, "[[echo-system]] tell me about my kitty", sid=sid)
        done = next((e for e in evs if e["type"] == "done"), {})
        check(f"[{label}] system prompt memory block uses vector retrieval", "Mochi" in (done.get("content") or ""))
        # search tool through Tavily
        evs, _ = chat(c, '[[tool:search_web {"query": "kite agent", "max_results": 2}]]', sid=sid)
        tr = next((e for e in evs if e["type"] == "tool_result"), {})
        check(f"[{label}] search_web tool uses the configured provider (Tavily)",
              '"provider": "tavily"' in tr.get("output", "") and "Tavily result 1" in tr.get("output", ""), tr)
        # memory model setting
        c.post(f"/api/providers/{pid}/model-entries", json={"model": "gpt-4o-mini", "type": "chat"})
        c.put("/api/memory-settings", json={"memory_model": {"provider_id": pid, "model": "gpt-4o-mini"}})
        chat(c, "[[remember:My favourite colour is teal]]", sid=sid)
        check(f"[{label}] memory model setting is used for extraction", fake_llm.EXTRACT_CALLS[-1]["model"] == "gpt-4o-mini")
        # off
        c.put("/api/memory-settings", json={"auto_memory": False})
        n0 = len(fake_llm.EXTRACT_CALLS)
        evs, _ = chat(c, "[[remember:I speak Portuguese]]", sid=sid)
        check(f"[{label}] auto memory off: no extraction call, nothing saved",
              len(fake_llm.EXTRACT_CALLS) == n0 and not [e for e in evs if e["type"] == "memory_saved"])
        c.put("/api/memory-settings", json={"auto_memory": True})
        # agent without memory tools
        n0 = len(fake_llm.EXTRACT_CALLS)
        chat(c, "[[remember:I am left-handed]]", agent="preset-translator")
        check(f"[{label}] agent without memory tools: no extraction", len(fake_llm.EXTRACT_CALLS) == n0)
        # extraction failure
        evs, _ = chat(c, "[[remember:x]] [[memfail]]", sid=sid)
        types = [e["type"] for e in evs]
        check(f"[{label}] extraction HTTP 500 does not break the run (done, stream_end, no error)",
              "done" in types and types[-1] == "stream_end" and "error" not in types, types)
        evs, _ = chat(c, "[[memjunk]] hi", sid=sid)
        types = [e["type"] for e in evs]
        check(f"[{label}] unparseable extraction output is ignored", types[-1] == "stream_end" and "error" not in types)
        t0 = time.time()
        evs, _ = chat(c, "[[remember:I like slow things]] [[memslow]]", sid=sid)
        took = time.time() - t0
        types = [e["type"] for e in evs]
        check(f"[{label}] slow extraction is cut at KITE_AUTO_MEMORY_TIMEOUT (1.5 s); run still ends cleanly",
              took < 3.0 and types[-1] == "stream_end" and "memory_saved" not in types and "error" not in types,
              (took, types))
        # cancelled run
        n0 = len(fake_llm.EXTRACT_CALLS)
        rid = "run_" + uuid.uuid4().hex[:16]
        box = {}

        def bg():
            box["evs"], _ = chat(c, "[[slow]] [[remember:I should not be saved]]", sid=sid, rid=rid)
        th = threading.Thread(target=bg)
        th.start()
        time.sleep(1.0)
        c.post(f"/api/runs/{rid}/cancel")
        th.join(30)
        types = [e["type"] for e in box.get("evs", [])]
        check(f"[{label}] cancelled run: no extraction, nothing saved",
              "cancelled" in types and len(fake_llm.EXTRACT_CALLS) == n0 and "memory_saved" not in types, types)
        # embedding failure in the server → keyword fallback, chat unaffected
        c.post(f"/api/providers/{pid}/model-entries", json={"model": "fake-embed-fail", "type": "embedding"})
        c.put("/api/memory-settings", json={"embedding": {"provider_id": pid, "model": "fake-embed-fail"}})
        evs, _ = chat(c, '[[tool:memory_search {"query": "Taipei"}]]', sid=sid)
        tr = next((e for e in evs if e["type"] == "tool_result"), {})
        check(f"[{label}] embedding failing: memory_search falls back to keywords", "Taipei" in tr.get("output", ""), tr)
        evs, _ = chat(c, "[[remember:I collect stamps]]", sid=sid)
        check(f"[{label}] embedding failing: auto memory still saves (keyword dedup)",
              any(e["type"] == "memory_saved" for e in evs) and [e["type"] for e in evs][-1] == "stream_end")
        r = c.get("/api/memories", params={"q": "stamps"})
        check(f"[{label}] /api/memories?q= works with the failing embedding model", r.json()["memories"][0]["content"] == "I collect stamps")
        # deleting the provider clears the settings
        c.delete(f"/api/providers/{pid}")
        j = c.get("/api/memory-settings").json()
        check(f"[{label}] deleting the provider clears embedding / memory model settings",
              j["embedding"] is None and j["memory_model"] is None)
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
    log = open(logname).read()
    check(f"[{label}] server log has no traceback", "Traceback" not in log, log[-1500:])


LOCAL_DB_FILE = os.path.join(TMP, "server_local.db")


def open_local():
    os.environ["LIBSQL_PATH"] = LOCAL_DB_FILE
    return db_mod.DB()


server_scenario("local-sqlite", {"KITE_LOCAL_DB": "1", "LIBSQL_PATH": LOCAL_DB_FILE}, open_local)

if SQ_URL:
    def open_sqld():
        os.environ["DATABASE_URL"], os.environ["TURSO_AUTH_TOKEN"] = SQ_URL, "unused"
        try:
            return db_mod.DB()
        finally:
            os.environ.pop("DATABASE_URL")
            os.environ.pop("TURSO_AUTH_TOKEN")
    server_scenario("sqld", {"DATABASE_URL": SQ_URL, "TURSO_AUTH_TOKEN": "unused"}, open_sqld)

# browser mode: memory stays keyword-only, search stays DuckDuckGo (no server settings)
section("browser mode")
import agent as agent_mod  # noqa: E402
st = agent_mod.Store(lambda e: None, memories=[{"id": "m1", "content": "My cat is named Mochi"}])
check("browser Store: keyword search, no search config", st.search_memories("cat", 3)[0]["id"] == "m1"
      and st.search_memories("feline", 3) == [] and st.search_config() is None)
sub = agent_mod.SubStore(st)
check("SubStore delegates search to its parent", sub.search_memories("cat", 3)[0]["id"] == "m1")

for sp in SQ_PROCS:
    sp.terminate()
    sp.wait(10)
for p in PROCS:
    if p.poll() is None:
        p.kill()
print("\n" + "=" * 40)
print(f"{passes[0]} PASS, {len(fails)} FAIL")
for f in fails:
    print("  FAIL:", f)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if fails else 0)

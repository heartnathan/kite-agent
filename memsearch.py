"""Memory retrieval (keyword + optional vectors + optional rerank) and automatic memory extraction.

Server mode only (needs the database). Browser mode keeps the keyword search in tools.search_memories.

Vectors
  - The default embedding model (Settings → Retrieval) embeds each memory on save; memories saved before
    a model was chosen (or under another model) are embedded lazily the next time memory is searched.
  - Stored in memory_vectors (memory_id, model, dim, float32 BLOB). Cosine similarity is computed in Python
    (vectors are L2-normalised before storing), so no libSQL vector functions are needed and the same code
    runs on SQLite and Turso / sqld.
  - Hybrid score = 0.7 · cosine + 0.3 · keyword score (scaled to 0..1). With a rerank model set, the top
    candidates are reordered by the reranker.
  - Any failure (no model, HTTP error, bad response, timeout) falls back to keyword search; each distinct
    error is logged once per process.

Auto memory
  - After a completed chat run (status ok; not cancelled, not an error, not a plan), one extra non-streaming
    call to the memory model (Settings) or the chat's own model extracts durable facts about the user from
    the last user message and the reply. Candidates already in memory (vector similarity, else keyword
    overlap) are skipped; the rest are saved through store.save_memory, so memory_saved events reach the UI.
  - Runs inside the run, before stream_end, with a hard time limit (KITE_AUTO_MEMORY_TIMEOUT, default 20 s):
    on function hosts the instance can freeze once the response ends, so work started after stream_end
    might never finish. Failures never reach the chat; they are logged once.
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
import threading
import time

import llm as llm_mod
import tools as tools_mod


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


VEC_WEIGHT = 0.7
CANDIDATES = 20                       # how many hybrid candidates go to the reranker
EMBED_BATCH = 64
LAZY_MAX = int(_env_float("KITE_EMBED_LAZY_MAX", 256))   # most memories embedded lazily per search
DEDUP_SIM = _env_float("KITE_MEMORY_DEDUP_SIM", 0.9)     # cosine at or above this = same memory
AUTO_TIMEOUT = _env_float("KITE_AUTO_MEMORY_TIMEOUT", 20.0)
RETRIEVAL_TIMEOUT = _env_float("KITE_EMBED_TIMEOUT", 15.0)

_logged: set[str] = set()
_log_lock = threading.Lock()


def log_once(kind: str, msg: str):
    key = f"{kind}:{msg[:120]}"
    with _log_lock:
        if key in _logged:
            return
        _logged.add(key)
    print(f"[kite] {kind}: {msg}", flush=True)


# ---------------------------------------------------------------- vectors

def pack(vec: list[float]) -> tuple[bytes, int]:
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return struct.pack(f"<{len(vec)}f", *[x / n for x in vec]), len(vec)


def unpack(blob: bytes, dim: int) -> tuple[float, ...] | None:
    blob = bytes(blob or b"")
    if len(blob) != 4 * dim:
        return None
    return struct.unpack(f"<{dim}f", blob)


def dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def _norm(vec):
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / n for x in vec]


def keyword_scores(memories: list[dict], query: str) -> dict:
    """Same scoring as tools.search_memories: shared tokens + 5 for a substring match."""
    q = tools_mod._tokens(query)
    ql = (query or "").lower()
    out = {}
    for m in memories:
        hay = tools_mod._tokens((m.get("content") or "") + " " + (m.get("tags") or ""))
        s = len(q & hay)
        if ql and ql in (m.get("content") or "").lower():
            s += 5
        out[m["id"]] = s
    return out


class Retriever:
    """Hybrid memory search for one database. url_check(url) raises on a blocked provider URL."""

    def __init__(self, db, url_check=None):
        self.db = db
        self.url_check = url_check

    # -- configuration
    def _resolve(self, key: str):
        sel = self.db.get_model_setting(key)
        if not sel:
            return None, ""
        p = self.db.get_provider(sel["provider_id"])
        if not p:
            return None, ""
        if self.url_check is not None:
            self.url_check(p["base_url"])
        return p, sel["model"]

    def embedding(self):
        import db as db_mod
        return self._resolve(db_mod.SETTING_EMBEDDING_MODEL)

    def reranker(self):
        import db as db_mod
        return self._resolve(db_mod.SETTING_RERANK_MODEL)

    def _ip_check(self):
        return getattr(self.url_check, "ip_check", None)

    # -- embedding helpers
    def embed_texts(self, provider, model, texts, timeout=RETRIEVAL_TIMEOUT):
        out = []
        for i in range(0, len(texts), EMBED_BATCH):
            out += llm_mod.embed(provider, model, texts[i:i + EMBED_BATCH], timeout=timeout,
                                 ip_check=self._ip_check())
        return out

    def index_memory(self, mem: dict) -> bool:
        """Embed one memory right after it is saved (best effort)."""
        try:
            p, model = self.embedding()
            if not p:
                return False
            vec = self.embed_texts(p, model, [_mem_text(mem)])[0]
            blob, dim = pack(vec)
            self.db.set_memory_vector(mem["id"], model, dim, blob)
            return True
        except Exception as exc:  # noqa: BLE001
            log_once("embedding on save failed; memory search uses keywords for it until it is embedded", str(exc))
            return False

    def vectors_for(self, memories: list[dict], provider, model, dim_hint: int | None = None,
                    deadline: float | None = None) -> dict:
        """{memory_id: normalised vector} for the current model; embeds missing ones (up to LAZY_MAX)."""
        stored = self.db.get_memory_vectors(model)
        vecs, missing = {}, []
        for m in memories:
            rec = stored.get(m["id"])
            v = unpack(rec[1], rec[0]) if rec else None
            if v is not None and (dim_hint is None or len(v) == dim_hint):
                vecs[m["id"]] = v
            else:
                missing.append(m)
        missing = missing[:LAZY_MAX]
        for i in range(0, len(missing), EMBED_BATCH):
            if deadline is not None and time.monotonic() > deadline:
                break
            part = missing[i:i + EMBED_BATCH]
            embs = llm_mod.embed(provider, model, [_mem_text(m) for m in part],
                                 timeout=RETRIEVAL_TIMEOUT, ip_check=self._ip_check())
            for m, e in zip(part, embs):
                blob, dim = pack(e)
                self.db.set_memory_vector(m["id"], model, dim, blob)
                vecs[m["id"]] = unpack(blob, dim)
        return vecs

    # -- search
    def search(self, query: str, limit: int = 10, memories: list[dict] | None = None,
               with_scores: bool = False) -> list[dict]:
        memories = self.db.list_memories() if memories is None else memories
        query = (query or "").strip()
        if not query or not memories:
            return tools_mod.search_memories(memories, query, limit)
        try:
            p, model = self.embedding()
        except Exception as exc:  # noqa: BLE001  blocked URL etc.
            log_once("embedding model unusable; using keyword memory search", str(exc))
            p, model = None, ""
        if not p:
            return tools_mod.search_memories(memories, query, limit)
        try:
            deadline = time.monotonic() + RETRIEVAL_TIMEOUT
            qv = _norm(self.embed_texts(p, model, [query])[0])
            vecs = self.vectors_for(memories, p, model, dim_hint=len(qv), deadline=deadline)
        except Exception as exc:  # noqa: BLE001
            log_once("embedding failed; using keyword memory search", str(exc))
            return tools_mod.search_memories(memories, query, limit)
        kw = keyword_scores(memories, query)
        top_kw = max(kw.values() or [0]) or 1
        scored = []
        for m in memories:
            v = vecs.get(m["id"])
            cos = dot(qv, v) if v is not None else 0.0
            k = kw.get(m["id"], 0) / top_kw
            scored.append((VEC_WEIGHT * cos + (1 - VEC_WEIGHT) * k, m.get("created_at") or "", m, cos, k))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        cands = scored[:max(limit, CANDIDATES)]
        ranked = [(c[0], c[2], {"score": round(c[0], 4), "cosine": round(c[3], 4), "keyword": round(c[4], 4)})
                  for c in cands]
        try:
            rp, rmodel = self.reranker()
        except Exception as exc:  # noqa: BLE001
            log_once("rerank model unusable; skipping rerank", str(exc))
            rp = None
        if rp and len(cands) > 1:
            try:
                order = llm_mod.rerank(rp, rmodel, query, [_mem_text(c[2]) for c in cands],
                                       timeout=RETRIEVAL_TIMEOUT, ip_check=self._ip_check())
                seen = set()
                new = []
                for idx, sc in order:
                    if idx in seen:
                        continue
                    seen.add(idx)
                    new.append((sc, ranked[idx][1], {**ranked[idx][2], "rerank": round(sc, 4)}))
                new += [r for i, r in enumerate(ranked) if i not in seen]
                ranked = new
            except Exception as exc:  # noqa: BLE001
                log_once("rerank failed; keeping the hybrid order", str(exc))
        out = []
        for _, m, sc in ranked[:limit]:
            out.append({**m, "_score": sc} if with_scores else m)
        return out

    # -- dedup
    def is_duplicate(self, text: str, memories: list[dict], deadline: float | None = None) -> bool:
        if keyword_duplicate(text, memories):
            return True
        try:
            p, model = self.embedding()
            if not p:
                return False
            qv = _norm(self.embed_texts(p, model, [text])[0])
            vecs = self.vectors_for(memories, p, model, dim_hint=len(qv), deadline=deadline)
        except Exception as exc:  # noqa: BLE001
            log_once("embedding failed during memory dedup; using keyword dedup", str(exc))
            return False
        return any(dot(qv, v) >= DEDUP_SIM for v in vecs.values())


def _mem_text(m: dict) -> str:
    t = (m.get("content") or "").strip()
    return t[:2000]


def _canon(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def keyword_duplicate(text: str, memories: list[dict]) -> bool:
    """Same text (ignoring case and punctuation), or 80 % token overlap (Jaccard)."""
    c = _canon(text)
    toks = tools_mod._tokens(text)
    for m in memories:
        mc = _canon(m.get("content") or "")
        if c and c == mc:
            return True
        mt = tools_mod._tokens(m.get("content") or "")
        if toks and mt and len(toks & mt) / len(toks | mt) >= 0.8:
            return True
    return False


# ---------------------------------------------------------------- auto memory

EXTRACT_PROMPT = (
    "You are a memory extractor for a personal AI assistant. From the exchange below, extract durable facts "
    "about the USER that will still be useful in future, unrelated conversations: who they are, where they "
    "live or work, the tools and languages they use, stable preferences, standing constraints.\n"
    "Do NOT extract: details of the current task, one-off requests, questions, anything only the assistant said, "
    "guesses, or secrets (passwords, API keys, tokens, card or ID numbers).\n"
    "Skip anything already covered by the existing memories listed.\n"
    "Each memory is one short standalone sentence in the language the user wrote in.\n"
    "Reply with JSON only, no prose: {\"memories\": [{\"content\": \"...\", \"tags\": \"comma,separated\"}]} "
    "with at most 3 items, or {\"memories\": []} when there is nothing worth keeping."
)
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{12,}|tvly-[A-Za-z0-9_-]{8,}|jina_[A-Za-z0-9]{16,}|"
                        r"\b[A-Fa-f0-9]{32,}\b|\b(?:\d[ -]?){13,19}\b|password\s*[:=]|api[_ -]?key\s*[:=])", re.I)


def parse_extraction(text: str) -> list[dict]:
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    if not text.startswith("{") and "{" in text:
        text = text[text.index("{"):text.rindex("}") + 1] if "}" in text else text
    try:
        data = json.loads(text)
    except ValueError:
        return []
    items = data.get("memories") if isinstance(data, dict) else data if isinstance(data, list) else None
    out = []
    for it in items or []:
        if isinstance(it, str):
            it = {"content": it}
        if not isinstance(it, dict):
            continue
        c = str(it.get("content") or "").strip()
        tags = it.get("tags") or ""
        if isinstance(tags, list):
            tags = ",".join(map(str, tags))
        if c and len(c) <= 500 and not _SECRET_RE.search(c):
            out.append({"content": c, "tags": str(tags)[:150]})
    return out[:3]


def memory_model_for(db, chat_provider, chat_model):
    """(provider, model) for extraction: the Settings memory model if set and present, else the chat's."""
    import db as db_mod
    sel = db.get_model_setting(db_mod.SETTING_MEMORY_MODEL)
    if sel:
        p = db.get_provider(sel["provider_id"])
        if p:
            return p, sel["model"]
    return chat_provider, chat_model


def auto_extract(db, store, provider, model, user_message: str, reply: str, cancel=None,
                 url_check=None, timeout: float | None = None) -> list[dict]:
    """Extract and save memories from one completed exchange. Never raises; returns the saved memories."""
    saved: list[dict] = []
    timeout = AUTO_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    try:
        if not provider or not model or not (user_message or "").strip():
            return saved
        if url_check is not None:
            url_check(provider["base_url"])
        retr = Retriever(db, url_check)
        mems = db.list_memories()
        related = tools_mod.search_memories(mems, user_message, 15) if mems else []
        existing = "\n".join(f"- {m['content'][:300]}" for m in related) or "(none)"
        prompt = (f"Existing memories:\n{existing}\n\nUser message:\n{user_message[:4000]}\n\n"
                  f"Assistant reply:\n{(reply or '')[:4000]}")
        r = llm_mod.chat_once(provider, model,
                              [{"role": "system", "content": EXTRACT_PROMPT},
                               {"role": "user", "content": prompt}],
                              temperature=0, max_tokens=400, timeout=timeout, cancel=cancel,
                              ip_check=getattr(url_check, "ip_check", None))
        cands = parse_extraction(r.get("content") or "")
        for c in cands:
            if cancel is not None and cancel.is_set():
                break
            pool = mems + saved
            if keyword_duplicate(c["content"], pool):
                continue
            if time.monotonic() < deadline and retr.is_duplicate(c["content"], pool, deadline=deadline):
                continue
            tags = ",".join(t for t in ["auto"] + [x.strip() for x in c["tags"].split(",")] if t)[:200]
            saved.append(store.save_memory(c["content"], tags))
    except Exception as exc:  # noqa: BLE001  (Cancelled included: stopping the run just skips it)
        if type(exc).__name__ != "Cancelled":
            log_once("auto memory failed (the chat is unaffected)", str(exc))
    return saved

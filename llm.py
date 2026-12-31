"""LLM client: OpenAI-compatible Chat Completions (streaming + tool calls + model list).

No built-in providers, and no LLM environment variables are read.
Providers (base_url / api_key) all live in the database providers table,
added and managed in the web Settings panel; the user picks a model after fetching the model list.
"""
from __future__ import annotations

import json

import httpx

# Chat requests have no timeout (timeout=None): long reasoning is never cut off; the user can press Stop.
# Only Settings-panel probes such as "fetch models" and "test connection" use PROBE_TIMEOUT.
PROBE_TIMEOUT = 60.0
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}


class LLMConfigError(Exception):
    pass


class LLMError(Exception):
    def __init__(self, message: str, status_code: int | None = None,
                 body: str = "", retryable: bool | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        if retryable is None:
            retryable = status_code is None or status_code in RETRYABLE_STATUS
        self.retryable = retryable


def _headers(api_key: str) -> dict:
    h = {"Content-Type": "application/json"}
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


def _client_kwargs(ip_check=None) -> dict:
    """With ip_check: pin the connection IP (resolve once, check that IP, dial it; Host / SNI unchanged)
    and ignore proxy env vars. Used by hub calls to OpenAI-compatible members (against DNS rebinding)."""
    if ip_check is None:
        return {}
    import netguard
    return {"transport": netguard.pinned_transport(ip_check=ip_check, trust_env=True), "trust_env": False}


def _cfg_from_provider(provider: dict, timeout: float | None = None) -> dict:
    """Turn a provider config into call settings. timeout=None means no timeout."""
    base_url = (provider.get("base_url") or "").strip().rstrip("/")
    api_key = (provider.get("api_key") or "").strip()
    if not base_url:
        raise LLMConfigError("The provider has no API address (base_url)")
    return {
        "base_url": base_url,
        "api_key": api_key,
        "timeout": float(timeout) if timeout else None,
    }


def _fetch_model_items(provider: dict, timeout: float | None = None, ip_check=None) -> list[dict]:
    cfg = _cfg_from_provider(provider, timeout or PROBE_TIMEOUT)
    url = f"{cfg['base_url']}/models"
    try:
        if ip_check is None:
            resp = httpx.get(url, headers=_headers(cfg["api_key"]),
                             timeout=cfg["timeout"])
        else:
            with httpx.Client(timeout=cfg["timeout"], **_client_kwargs(ip_check)) as _c:
                resp = _c.get(url, headers=_headers(cfg["api_key"]))
    except httpx.HTTPError as exc:
        raise LLMError(f"Failed to connect to the provider: {exc}") from exc
    if resp.status_code >= 400:
        raise LLMError(f"Failed to fetch models (HTTP {resp.status_code}): "
                       f"{resp.text[:300]}",
                       resp.status_code, resp.text[:1000])
    data = resp.json()
    items = (data.get("data") or data.get("models") or []) if isinstance(data, dict) else []
    out = []
    for m in items:
        if not isinstance(m, dict):
            continue
        # OpenAI-style lists use "id"; Cohere's GET /v1/models uses "name"
        mid = m.get("id") or m.get("name")
        if isinstance(mid, str) and mid:
            out.append({**m, "id": _clean_model_id(mid, cfg["base_url"])})
    return out


def _clean_model_id(mid: str, base_url: str) -> str:
    # Jina's GET /v1/models lists ids as "jina-ai/<model>", but its /v1/embeddings and /v1/rerank
    # request schemas name models without the prefix (e.g. "jina-embeddings-v3")
    if mid.startswith("jina-ai/") and "api.jina.ai" in base_url:
        return mid[len("jina-ai/"):]
    return mid


def _has(seq, *vals) -> bool:
    return isinstance(seq, list) and any(v in seq for v in vals)


def classify_model(item) -> tuple[str, str]:
    """Return (type, source) for one /models entry. type: chat / embedding / rerank.

    source "metadata" only for fields checked against the provider's own API docs:
      - Cohere GET /v1/models: endpoints = ["chat" | "embed" | "rerank" | "classify" | "generate" | ...]
      - OpenRouter GET /api/v1/models: architecture.output_modalities ("embeddings", "rerank", "text"),
        endpoints = ["/api/v1/embeddings", "/api/v1/rerank", "/api/v1/chat/completions", ...]
      - Jina GET /v1/models: output_modalities ["embeddings"] for embedding models
        (rerankers and chat models both say ["text"], so those fall through to the name)
      - Mistral GET /v1/models: capabilities.embedding / capabilities.completion_chat
    OpenAI's GET /v1/models has no type field (id, object, created, owned_by), so it uses the name.
    source "name": guessed from the id ("rerank" → rerank, "embed" → embedding).
    source "default": nothing known; assumed chat."""
    if isinstance(item, str):
        item = {"id": item}
    mid = str(item.get("id") or "")
    eps = item.get("endpoints")
    if isinstance(eps, list) and eps and all(isinstance(e, str) for e in eps):
        if any(e.startswith("/") for e in eps):            # OpenRouter: request paths
            if any(e.endswith("/rerank") for e in eps):
                return "rerank", "metadata"
            if any(e.endswith("/embeddings") for e in eps):
                return "embedding", "metadata"
            if any(e.endswith("/chat/completions") for e in eps):
                return "chat", "metadata"
        else:                                               # Cohere: endpoint names
            if "rerank" in eps:
                return "rerank", "metadata"
            if "embed" in eps:
                return "embedding", "metadata"
            if _has(eps, "chat", "generate"):
                return "chat", "metadata"
    arch = item.get("architecture")
    if isinstance(arch, dict):
        outs = arch.get("output_modalities")
        if _has(outs, "rerank"):
            return "rerank", "metadata"
        if _has(outs, "embeddings"):
            return "embedding", "metadata"
    outs = item.get("output_modalities")
    if isinstance(outs, list) and outs == ["embeddings"]:
        return "embedding", "metadata"
    caps = item.get("capabilities")
    if isinstance(caps, dict):
        if caps.get("embedding") is True:
            return "embedding", "metadata"
        if caps.get("completion_chat") is True:
            return "chat", "metadata"
    low = mid.lower()
    if "rerank" in low:
        return "rerank", "name"
    if "embed" in low:
        return "embedding", "name"
    return "chat", "default"


def list_models_detailed(provider: dict, timeout: float | None = None, ip_check=None) -> list[dict]:
    """[{id, type, type_source}] sorted by id, first 500."""
    seen, out = set(), []
    for m in _fetch_model_items(provider, timeout, ip_check):
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        t, src = classify_model(m)
        out.append({"id": m["id"], "type": t, "type_source": src})
    out.sort(key=lambda x: x["id"])
    return out[:500]


def list_models(provider: dict,
                timeout: float | None = None, ip_check=None) -> list[str]:
    """Fetch the provider's /v1/models and return the model ids (sorted, first 500)."""
    return [m["id"] for m in list_models_detailed(provider, timeout, ip_check)]


# ---------------------------------------------------------------- embeddings / rerank

EMBED_TIMEOUT = 20.0


def _post_json(cfg: dict, path: str, payload: dict, timeout: float | None, ip_check=None):
    url = f"{cfg['base_url']}/{path}"
    try:
        with httpx.Client(timeout=timeout, headers=_headers(cfg["api_key"]), **_client_kwargs(ip_check)) as c:
            resp = c.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"Connection failed ({path}): {exc}") from exc
    if resp.status_code >= 400:
        body = resp.text
        try:
            j = resp.json()
            err = j.get("error") if isinstance(j, dict) else None
            msg = (err.get("message") if isinstance(err, dict) else err) or (j.get("detail") if isinstance(j, dict) else None)
            if msg:
                body = msg if isinstance(msg, str) else json.dumps(msg)
        except Exception:  # noqa: BLE001
            pass
        raise LLMError(f"{path} error ({resp.status_code}): {str(body)[:300]}", resp.status_code, str(body)[:1000])
    try:
        return resp.json()
    except ValueError as exc:
        raise LLMError(f"{path}: the response is not JSON") from exc


def embed(provider: dict, model: str, texts: list[str], timeout: float | None = EMBED_TIMEOUT,
          ip_check=None) -> list[list[float]]:
    """OpenAI-compatible POST {base_url}/embeddings {model, input: [...]} → data[i].embedding."""
    cfg = _cfg_from_provider(provider, timeout)
    if not model:
        raise LLMConfigError("No embedding model selected")
    if not texts:
        return []
    data = _post_json(cfg, "embeddings", {"model": model, "input": list(texts)}, cfg["timeout"], ip_check)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != len(texts):
        raise LLMError("embeddings: unexpected response (no data list of the right length)")
    if all(isinstance(it, dict) and isinstance(it.get("index"), int) for it in items):
        items = sorted(items, key=lambda it: it["index"])
    out = []
    for it in items:
        vec = it.get("embedding") if isinstance(it, dict) else None
        if not isinstance(vec, list) or not vec or not all(isinstance(x, (int, float)) for x in vec):
            raise LLMError("embeddings: an item has no float vector (base64 / sparse output is not supported)")
        out.append([float(x) for x in vec])
    return out


def rerank(provider: dict, model: str, query: str, documents: list[str],
           timeout: float | None = EMBED_TIMEOUT, ip_check=None) -> list[tuple[int, float]]:
    """POST {base_url}/rerank {model, query, documents} → [(index, relevance_score)] best first.

    Response list key: "results" (Cohere v2, Jina) or "data" (Voyage); items {index, relevance_score}.
    top_n / top_k is not sent (the name differs between vendors; all return every document when omitted)."""
    cfg = _cfg_from_provider(provider, timeout)
    if not model:
        raise LLMConfigError("No rerank model selected")
    if not documents:
        return []
    data = _post_json(cfg, "rerank", {"model": model, "query": query, "documents": list(documents)},
                      cfg["timeout"], ip_check)
    items = None
    if isinstance(data, dict):
        items = data.get("results") if isinstance(data.get("results"), list) else data.get("data")
    if not isinstance(items, list):
        raise LLMError("rerank: unexpected response (no results / data list)")
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        idx, sc = it.get("index"), it.get("relevance_score")
        if isinstance(idx, int) and 0 <= idx < len(documents) and isinstance(sc, (int, float)):
            out.append((idx, float(sc)))
    if not out:
        raise LLMError("rerank: no usable {index, relevance_score} items")
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def probe_model_type(provider: dict, model: str, timeout: float | None = 20.0, ip_check=None) -> dict:
    """Try tiny calls to find what a model is: /embeddings, then /rerank, then /chat/completions.
    Returns {"type": ... or None, "detail": str}."""
    tries = []
    try:
        embed(provider, model, ["ping"], timeout=timeout, ip_check=ip_check)
        return {"type": "embedding", "detail": "/embeddings answered with a vector"}
    except LLMConfigError:
        raise
    except Exception as exc:  # noqa: BLE001
        tries.append(f"embeddings: {exc}")
    try:
        rerank(provider, model, "ping", ["ping", "pong"], timeout=timeout, ip_check=ip_check)
        return {"type": "rerank", "detail": "/rerank answered with scores"}
    except Exception as exc:  # noqa: BLE001
        tries.append(f"rerank: {exc}")
    try:
        chat_once(provider, model, [{"role": "user", "content": "hi"}], max_tokens=1, timeout=timeout, ip_check=ip_check)
        return {"type": "chat", "detail": "/chat/completions answered"}
    except Exception as exc:  # noqa: BLE001
        tries.append(f"chat: {exc}")
    return {"type": None, "detail": "; ".join(t[:200] for t in tries)}


def chat_stream(
    provider: dict,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    cancel=None,
    ip_check=None,
):
    """Synchronous generator: yields SSE event dicts chunk by chunk.

    Event format (same as the SSE layer):
      {"type": "delta", "content": "..."}
      {"type": "thinking", "text": "..."}   reasoning content (reasoning_content / reasoning / thinking; not part of the answer)
      {"type": "tool_calls", "tool_calls": [{id, name, arguments(dict)}]}
      {"type": "finish", "usage": {...}, "finish_reason": "..."}
    Raises LLMError on errors. When cancel (runctl.CancelToken) fires, the connection is closed.
    """
    cfg = _cfg_from_provider(provider, timeout)
    if not model:
        raise LLMConfigError("No model selected: fetch models in the settings panel and set one as default")
    url = f"{cfg['base_url']}/chat/completions"
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    client = httpx.Client(timeout=cfg["timeout"], headers=_headers(cfg["api_key"]), **_client_kwargs(ip_check))
    hid = cancel.register(client.close) if cancel is not None else None
    try:
        yield from _stream_body(client, url, payload, cancel)
    except httpx.HTTPError as exc:
        if cancel is not None and cancel.is_set():
            from runctl import Cancelled
            raise Cancelled() from exc
        raise LLMError(f"LLM connection failed: {exc}") from exc
    finally:
        if hid is not None:
            cancel.unregister(hid)
        client.close()


def _stream_body(client, url, payload, cancel):
    with client.stream("POST", url, json=payload) as resp:
        if resp.status_code >= 400:
            body = resp.read().decode("utf-8", "replace")
            raise LLMError(f"LLM API error ({resp.status_code}): "
                           f"{body[:300]}", resp.status_code, body[:1000])
        content_parts: list[str] = []
        # tool calls accumulate across chunks: index -> {id, name, args_parts}
        tc_buf: dict[int, dict] = {}
        finish_reason = None
        usage = None
        for raw in resp.iter_lines():
            if cancel is not None and cancel.is_set():
                from runctl import Cancelled
                raise Cancelled()
            if not raw:
                continue
            line = raw.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                err = chunk["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise LLMError(f"LLM stream error: {msg}"[:400], None, str(err)[:1000])
            if chunk.get("usage"):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            if choices[0].get("finish_reason"):
                finish_reason = choices[0]["finish_reason"]
            thought = _reasoning_text(delta)
            if thought:
                yield {"type": "thinking", "text": thought}
            piece = delta.get("content")
            if isinstance(piece, list):
                # some compatible endpoints split content into blocks (Anthropic style): thinking blocks become thinking events
                texts = []
                for blk in piece:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") in ("thinking", "reasoning") and blk.get("thinking", blk.get("text")):
                        yield {"type": "thinking", "text": str(blk.get("thinking", blk.get("text")))}
                    elif blk.get("type") in (None, "text") and isinstance(blk.get("text"), str):
                        texts.append(blk["text"])
                piece = "".join(texts)
            if piece:
                content_parts.append(piece)
                yield {"type": "delta", "content": piece}
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tc_buf.setdefault(idx, {"id": "", "name": "",
                                               "args": []})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["args"].append(fn["arguments"])
        # at the end, emit the accumulated tool calls
        if tc_buf:
            calls = []
            for idx in sorted(tc_buf):
                slot = tc_buf[idx]
                raw_args = "".join(slot["args"]).strip()
                try:
                    args = json.loads(raw_args) if raw_args else {}
                except json.JSONDecodeError:
                    args = {"_raw": raw_args}
                if not isinstance(args, dict):
                    args = {"_raw": raw_args}
                calls.append({
                    "id": slot["id"] or f"call_{idx}_{id(slot)}",
                    "name": slot["name"],
                    "arguments": args,
                })
            yield {"type": "tool_calls", "tool_calls": calls}
        yield {"type": "finish", "finish_reason": finish_reason,
               "usage": usage}


def _reasoning_text(delta: dict) -> str:
    """Extract reasoning from a stream delta: OpenAI-compatible reasoning_content (DeepSeek, vLLM…) / reasoning (OpenRouter, Ollama…)
    / thinking, plus reasoning_details blocks. Returns an empty string when there is none."""
    for key in ("reasoning_content", "reasoning", "thinking"):
        v = delta.get(key)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, dict):
            t = v.get("text") or v.get("content") or v.get("thinking")
            if isinstance(t, str) and t:
                return t
    det = delta.get("reasoning_details")
    if isinstance(det, list):
        out = []
        for d in det:
            if isinstance(d, dict):
                t = d.get("text") or d.get("summary")
                if isinstance(t, str):
                    out.append(t)
        return "".join(out)
    return ""


def chat_once(
    provider: dict,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    cancel=None,
    ip_check=None,
) -> dict:
    """Non-streaming single request. Returns {"content", "tool_calls", "usage", "finish_reason"}"""
    cfg = _cfg_from_provider(provider, timeout)
    if not model:
        raise LLMConfigError("No model selected: fetch models in the settings panel and set one as default")
    url = f"{cfg['base_url']}/chat/completions"
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    client = httpx.Client(timeout=cfg["timeout"], headers=_headers(cfg["api_key"]), **_client_kwargs(ip_check))
    hid = cancel.register(client.close) if cancel is not None else None
    try:
        resp = client.post(url, json=payload)
    except httpx.HTTPError as exc:
        if cancel is not None and cancel.is_set():
            from runctl import Cancelled
            raise Cancelled() from exc
        raise LLMError(f"LLM connection failed: {exc}") from exc
    finally:
        if hid is not None:
            cancel.unregister(hid)
        client.close()
    if resp.status_code >= 400:
        body = resp.text
        try:
            msg = resp.json().get("error", {}).get("message")
            if msg:
                body = msg
        except Exception:
            pass
        raise LLMError(f"LLM API error ({resp.status_code}): {body[:300]}",
                       resp.status_code, body[:1000])
    data = resp.json()
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    tool_calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        tool_calls.append({
            "id": tc.get("id", ""),
            "name": fn.get("name", ""),
            "arguments": args,
        })
    return {
        "content": msg.get("content") or "",
        "tool_calls": tool_calls,
        "usage": data.get("usage"),
        "finish_reason": choice.get("finish_reason"),
        "model": data.get("model"),
    }

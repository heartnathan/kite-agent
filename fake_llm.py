"""Fake OpenAI-compatible server for local tests (not in the docker image, no keys needed).

Usage: uvicorn fake_llm:app --port 9999, then set the provider base_url to http://127.0.0.1:9999/v1

Directives in the user message (for testing the agent loop):
  [[tool:name {"arg": value}]]   → the model returns a tool call (several = parallel calls)
  [[slow]]                      → slow streaming (tests the Stop button)
  [[fail2]]                     → the first 2 requests return HTTP 503 (tests automatic retry)
  [[echo-system]]               → returns the system prompt verbatim (tests injected content)
  [[count]]                     → returns the number of messages received
  [[tools]]                     → returns the received tool names (comma separated; tests tools hidden by permission modes)
  [[chunky]]                    → medium-speed stream of 60 characters (tests resuming after a disconnect)
  [[model]]                     → returns the model from the request (tests the chat box model menu / subagent inheritance)
  [[think]]                     → streams reasoning via reasoning_content first, then answers (tests thinking events)
  ((tool:name {"arg": value}))   → same as [[tool:…]], can be wrapped inside another tool's arguments for a subagent
  [[as:name:text]]              → collaboration tests: replies "text" when the prompt contains Your name is "name" (first match wins for duplicate names; a full-width ＠ in the text becomes @)
If the last message is a tool result, the model replies "Tool result: …" and stops.
"""
import json
import re
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()

MODELS = ["gpt-4o", "gpt-4o-mini", "gpt-4.5-preview", "o3-mini",
          "deepseek-chat", "deepseek-reasoner", "qwen2.5-72b-instruct",
          "llama-3.3-70b-versatile", "text-embedding-3-small"]
FAIL_COUNTER: dict[str, int] = {}
TOOL_RE = re.compile(r"\[\[tool:([\w\-]+)\s*(\{.*?\})?\]\]", re.S)
AS_RE = re.compile(r"\[\[as:([^:\]]+):([^\]]*)\]\]")
ALT_TOOL_RE = re.compile(r"\(\(tool:([\w\-]+)\s*(\{.*?\})?\)\)", re.S)


@app.get("/v1/models")
def models(request: Request):
    if request.headers.get("authorization") == "Bearer bad":
        return JSONResponse({"error": {"message": "invalid api key"}}, status_code=401)
    return {"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS]}


def _chunk(delta, finish=None):
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta,
                                               "finish_reason": finish}]},
                                 ensure_ascii=False) + "\n\n"


def _plan(messages, tools=None, model=None):
    last = messages[-1] if messages else {}
    system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    if last.get("role") == "tool":
        return {"text": "Tool result: " + (last.get("content") or "")[:300]}
    text = last.get("content") or ""
    if "## Your turn" in text and ("[[as:" in text or "[[slow]]" in text):
        # only look at the latest room message that carries a directive
        scope = [ln for ln in text.splitlines() if "[[as:" in ln or "[[slow]]" in ln][-1]
        if "[[slow]]" in scope:
            return {"text": "慢" * 200, "slow": True}
        for name, said in AS_RE.findall(scope):
            if f'Your name is "{name}"' in system + text:
                return {"text": said.replace("＠", "@")}   # full-width ＠ so the directive itself is not treated as a mention
        return {"text": "[PASS]"}
    if "[[plan]]" in text and "Output only a JSON array" in text:
        return {"text": '```json\n[{"title": "Research", "description": "look things up", "assignee": "A", "depends_on": []},'
                        ' {"title": "Write report", "description": "write it", "assignee": "B", "depends_on": [0]}]\n```'}
    calls = TOOL_RE.findall(text) or ALT_TOOL_RE.findall(text)
    if calls:
        return {"calls": [(n, a or "{}") for n, a in calls]}
    if "[[echo-system]]" in text:
        return {"text": system}
    if "[[tools]]" in text:
        names = sorted((t.get("function") or {}).get("name", "") for t in tools or [])
        return {"text": "TOOLS:" + ",".join(names)}
    if "[[think]]" in text:
        return {"text": "ANSWER", "think": "THOUGHT-ABC"}
    if "[[model]]" in text:
        return {"text": f"MODEL:{model}"}
    if "[[count]]" in text:
        return {"text": f"{len(messages)} messages in total"}
    if "[[slow]]" in text:
        return {"text": "慢" * 200, "slow": True}
    if "[[chunky]]" in text:
        return {"text": "流" * 60, "chunky": True}
    return {"text": "Hello, I am a fake model."}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages") or []
    last_text = (messages[-1].get("content") or "") if messages else ""
    if "[[fail2]]" in last_text and messages[-1].get("role") == "user":
        n = FAIL_COUNTER.get(last_text, 0)
        if n < 2:
            FAIL_COUNTER[last_text] = n + 1
            return JSONResponse({"error": {"message": "Temporarily unavailable"}}, status_code=503)
    if not body.get("stream"):
        sys_text = messages[0].get("content", "") if messages else ""
        content = "Summary: the user discussed testing earlier." if "summarizer" in sys_text else "pong"
        return {"id": "c1", "model": body.get("model"), "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content},
             "finish_reason": "stop"}], "usage": {"total_tokens": 2}}

    plan = _plan(messages, body.get("tools"), body.get("model"))

    def gen():
        if "calls" in plan:
            for i, (name, args) in enumerate(plan["calls"]):
                yield _chunk({"tool_calls": [{"index": i, "id": f"call_{i}_{int(time.time()*1000)}",
                                              "type": "function",
                                              "function": {"name": name, "arguments": ""}}]})
                # arguments are sent in two parts to test accumulation across chunks
                half = len(args) // 2
                for part in (args[:half], args[half:]):
                    yield _chunk({"tool_calls": [{"index": i, "function": {"arguments": part}}]})
            yield _chunk({}, "tool_calls")
        else:
            text = plan["text"]
            think = plan.get("think") or ""
            for k in range(0, len(think), 4):
                yield _chunk({"reasoning_content": think[k:k + 4]})
            step = 1 if plan.get("slow") or plan.get("chunky") else 4
            pause = 0.05 if plan.get("slow") else 0.03 if plan.get("chunky") else 0.005
            for k in range(0, len(text), step):
                yield _chunk({"content": text[k:k + step]})
                time.sleep(pause)
            yield _chunk({}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")

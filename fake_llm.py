"""假的 OpenAI 相容伺服器：本機測試用（不進 docker image，不需金鑰）。

用法：uvicorn fake_llm:app --port 9999 ，供應商 base_url 填 http://127.0.0.1:9999/v1

使用者訊息中的指令（測試 agent 迴圈用）：
  [[tool:名稱 {"參數": 值}]]   → 模型回傳一個工具呼叫（可寫多個 = 平行呼叫）
  [[slow]]                      → 慢速串流（測試停止按鈕）
  [[fail2]]                     → 前 2 次回 HTTP 503（測試自動重試）
  [[echo-system]]               → 把 system prompt 原文回傳（測試注入內容）
  [[count]]                     → 回傳收到的訊息數量
  [[tools]]                     → 回傳收到的工具名稱（逗號分隔，測試權限模式隱藏工具）
  [[chunky]]                    → 中速串流 60 個字（測試斷線續傳）
  [[model]]                     → 回傳請求中的 model（測試聊天框模型選單 / 子代理繼承）
  [[think]]                     → 先以 reasoning_content 串流推理內容，再回答（測試 thinking 事件）
  ((tool:名稱 {"參數": 值}))   → 同 [[tool:…]]，可包在另一個工具參數裡交給子代理
  [[as:名稱:文字]]              → 協作測試：提示中有「Your name is "名稱"」時回覆「文字」（同名多個取第一個；文字中的全形＠會轉成 @）
最後一則若是工具結果，模型會回「工具結果：…」並結束。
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
        return {"text": "工具結果：" + (last.get("content") or "")[:300]}
    text = last.get("content") or ""
    if "## Your turn" in text and ("[[as:" in text or "[[slow]]" in text):
        # 只看最近一則帶指令的群組訊息
        scope = [ln for ln in text.splitlines() if "[[as:" in ln or "[[slow]]" in ln][-1]
        if "[[slow]]" in scope:
            return {"text": "慢" * 200, "slow": True}
        for name, said in AS_RE.findall(scope):
            if f'Your name is "{name}"' in system + text:
                return {"text": said.replace("＠", "@")}   # 全形＠：避免指令本身被當成點名
        return {"text": "[PASS]"}
    if "[[plan]]" in text and "Output only a JSON array" in text:
        return {"text": '```json\n[{"title": "查資料", "description": "查", "assignee": "A", "depends_on": []},'
                        ' {"title": "寫報告", "description": "寫", "assignee": "B", "depends_on": [0]}]\n```'}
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
        return {"text": f"共 {len(messages)} 則訊息"}
    if "[[slow]]" in text:
        return {"text": "慢" * 200, "slow": True}
    if "[[chunky]]" in text:
        return {"text": "流" * 60, "chunky": True}
    return {"text": "你好，我是假模型。"}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages") or []
    last_text = (messages[-1].get("content") or "") if messages else ""
    if "[[fail2]]" in last_text and messages[-1].get("role") == "user":
        n = FAIL_COUNTER.get(last_text, 0)
        if n < 2:
            FAIL_COUNTER[last_text] = n + 1
            return JSONResponse({"error": {"message": "暫時無法服務"}}, status_code=503)
    if not body.get("stream"):
        sys_text = messages[0].get("content", "") if messages else ""
        content = "摘要：使用者先前討論了測試。" if "summarizer" in sys_text else "pong"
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
                # 參數分成兩段送，測試跨 chunk 累積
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

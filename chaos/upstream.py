"""A fake OpenAI-compatible model API with switchable faults, for chaos experiments.

    uvicorn chaos.upstream:app --port 8101

It answers POST /v1/chat/completions (plain or streamed) with a short canned answer and usage. Faults are set
at runtime, so any gateway pointed at it (this one, LiteLLM, an SDK) can be tested the same way:

    curl -X PUT localhost:8101/chaos -H 'content-type: application/json' -d '{"mode": "error", "rate": 0.6}'
    curl localhost:8101/chaos

Modes: ok | error (HTTP `status`, default 500) | latency (wait `delay_s` before the first byte). `rate` is
the share of calls affected, spread evenly (0.6 = 3 of every 5), so a short run hits the rate exactly.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

ANSWER = "This is a canned answer from the chaos upstream."


class Fault(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["ok", "error", "latency"] = "ok"
    rate: float = Field(1.0, ge=0, le=1)
    status: int = Field(500, ge=400, le=599)
    delay_s: float = Field(6.0, ge=0, le=120)


class State:
    def __init__(self):
        self.fault = Fault()
        self.calls = self.faulted = 0
        self._debt = 0.0  # fraction of a faulted call owed; makes the rate exact over few calls

    def hit(self) -> bool:
        """Whether this call gets the fault."""
        self.calls += 1
        if self.fault.mode == "ok":
            return False
        self._debt += self.fault.rate
        if self._debt >= 1 - 1e-9:
            self._debt -= 1
            self.faulted += 1
            return True
        return False


app = FastAPI(title="chaos-upstream")
state = State()


@app.get("/chaos")
async def get_chaos():
    return {"fault": state.fault, "calls": state.calls, "faulted": state.faulted, "time": time.time()}


@app.put("/chaos")
async def set_chaos(fault: Fault):
    state.fault, state._debt = fault, 0.0
    return {"fault": state.fault, "calls": state.calls, "faulted": state.faulted, "time": time.time()}


def _usage(body: dict) -> dict:
    prompt = sum(len(str(m.get("content", "")).split()) for m in body.get("messages", []))
    return {"prompt_tokens": prompt, "completion_tokens": len(ANSWER.split()),
            "total_tokens": prompt + len(ANSWER.split())}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model", "chaos-model")
    faulted = state.hit()
    if faulted and state.fault.mode == "error":
        kind = "rate_limit_exceeded" if state.fault.status == 429 else "server_error"
        return JSONResponse({"error": {"message": f"injected fault ({state.fault.status})", "type": kind}},
                            status_code=state.fault.status)
    delay = state.fault.delay_s if faulted and state.fault.mode == "latency" else 0.0
    usage = _usage(body)

    if not body.get("stream"):
        await asyncio.sleep(delay)
        return {"id": "chatcmpl-chaos", "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": ANSWER},
                             "finish_reason": "stop"}],
                "usage": usage}

    async def events():
        await asyncio.sleep(delay)  # nothing at all is sent before the first chunk
        for i, word in enumerate(ANSWER.split(" ")):
            delta = {"role": "assistant", "content": word} if i == 0 else {"content": " " + word}
            chunk = {"id": "chatcmpl-chaos", "object": "chat.completion.chunk", "model": model,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            yield f"data: {json.dumps(chunk)}\n\n"
        last = {"id": "chatcmpl-chaos", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
        yield f"data: {json.dumps(last)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")

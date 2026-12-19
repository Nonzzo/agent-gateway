"""A fake OpenAI-compatible model API with switchable faults, for chaos experiments.

    uvicorn chaos.upstream:app --port 8101

It answers POST /v1/chat/completions (plain or streamed) with a short canned answer and usage. Faults are set
at runtime, so any gateway pointed at it (this one, LiteLLM, an SDK) can be tested the same way:

    curl -X PUT localhost:8101/chaos -H 'content-type: application/json' -d '{"mode": "error", "rate": 0.6}'
    curl localhost:8101/chaos

Modes: ok | error (HTTP `status`, default 500) | latency (wait `delay_s` before the first byte). `rate` is
the share of calls affected, spread evenly (0.6 = 3 of every 5), so a short run hits the rate exactly. With
`"random": true` each call is drawn independently instead: use it when retries matter, since evenly spaced
faults almost never hit the same request three times.

It also plays the model and the tools for agents/reference.py. A request whose system message starts with
AGENT_PROTOCOL gets a scripted reply that solves the agent's task one tool call at a time. One more model
fault applies only to those: loop (that share of tasks keeps calling the same tool and never answers). The
tools are POST /tools/<name>, with their own faults (ok | error | latency) at /chaos/tools.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

ANSWER = "This is a canned answer from the chaos upstream."
AGENT_PROTOCOL = "You are reference-agent."
TASK = re.compile(r"How much do (\d+) (\w+) cost\?")
PRICES = {"widgets": 4.5, "gears": 12.0, "bolts": 0.25, "springs": 1.75}
TOOL_RESULT = "TOOL RESULT "


class Fault(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["ok", "error", "latency", "loop"] = "ok"
    rate: float = Field(1.0, ge=0, le=1)
    status: int = Field(500, ge=400, le=599)
    delay_s: float = Field(6.0, ge=0, le=120)
    random: bool = False


class State:
    def __init__(self):
        self.fault = Fault()
        self.calls = self.faulted = 0
        self._debt = 0.0  # fraction of a faulted call owed; makes the rate exact over few calls

        self._looping: dict[str, bool] = {}  # task -> stuck in a loop, decided when the task is first seen

    def _draw(self) -> bool:
        if self.fault.random:
            hit = random.random() < self.fault.rate
            self.faulted += hit
            return hit
        self._debt += self.fault.rate
        if self._debt >= 1 - 1e-9:
            self._debt -= 1
            self.faulted += 1
            return True
        return False

    def hit(self) -> bool:
        """Whether this call gets the fault. Loop faults are per task, not per call."""
        self.calls += 1
        return self.fault.mode not in ("ok", "loop") and self._draw()

    def loops(self, task: str) -> bool:
        """Whether this agent task is one that loops, under a loop fault."""
        if task not in self._looping:
            self._looping[task] = self.fault.mode == "loop" and self._draw()
        return self._looping[task]

    def set(self, fault: Fault) -> None:
        self.fault, self._debt, self._looping = fault, 0.0, {}


app = FastAPI(title="chaos-upstream")
state = State()  # faults on the model
tool_state = State()  # faults on the tools


def _report(st: State) -> dict:
    return {"fault": st.fault, "calls": st.calls, "faulted": st.faulted, "time": time.time()}


@app.get("/chaos")
async def get_chaos():
    return _report(state)


@app.put("/chaos")
async def set_chaos(fault: Fault):
    state.set(fault)
    return _report(state)


@app.get("/chaos/tools")
async def get_tool_chaos():
    return _report(tool_state)


@app.put("/chaos/tools")
async def set_tool_chaos(fault: Fault):
    if fault.mode == "loop":
        return JSONResponse({"detail": "loop is a model fault; tools take ok, error or latency"}, status_code=422)
    tool_state.set(fault)
    return _report(tool_state)


def agent_reply(messages: list[dict]) -> str:
    """The next step for a reference-agent task: look up the price, multiply, answer.

    A failed tool call is simply tried again, as a model would. A task picked by the loop fault keeps
    looking up the price and never answers, like a model that doesn't notice it already has it."""
    task = next((str(m.get("content", "")) for m in messages if m.get("role") == "user"), "")
    found = TASK.search(task)
    if not found:
        return json.dumps({"answer": "I can only price orders."})
    qty, item = found.groups()
    done: dict[str, object] = {}
    for m in messages:
        content = str(m.get("content", ""))
        if m.get("role") == "user" and content.startswith(TOOL_RESULT):
            result = json.loads(content[len(TOOL_RESULT):])
            if result.get("ok"):
                done[result["tool"]] = result["result"]
    if state.loops(task) or "lookup_price" not in done:
        return json.dumps({"tool": "lookup_price", "args": {"item": item}})
    if "calculate" not in done:
        return json.dumps({"tool": "calculate", "args": {"expression": f"{qty} * {done['lookup_price']}"}})
    return json.dumps({"answer": str(done["calculate"])})


def _is_agent(body: dict) -> bool:
    first = (body.get("messages") or [{}])[0]
    return first.get("role") == "system" and str(first.get("content", "")).startswith(AGENT_PROTOCOL)


def _usage(body: dict, answer: str) -> dict:
    prompt = sum(len(str(m.get("content", "")).split()) for m in body.get("messages", []))
    return {"prompt_tokens": prompt, "completion_tokens": len(answer.split()),
            "total_tokens": prompt + len(answer.split())}


@app.post("/tools/{name}")
async def tool(name: str, request: Request):
    """lookup_price {"item": ...} and calculate {"expression": "<number> * <number>"}."""
    args = await request.json()
    faulted = tool_state.hit()
    if faulted and tool_state.fault.mode == "error":
        return JSONResponse({"error": f"injected fault ({tool_state.fault.status})"},
                            status_code=tool_state.fault.status)
    if faulted and tool_state.fault.mode == "latency":
        await asyncio.sleep(tool_state.fault.delay_s)
    if name == "lookup_price":
        if args.get("item") not in PRICES:
            return JSONResponse({"error": f"no price for {args.get('item')!r}"}, status_code=404)
        return {"result": PRICES[args["item"]]}
    if name == "calculate":
        parts = re.fullmatch(r"\s*([\d.]+)\s*\*\s*([\d.]+)\s*", str(args.get("expression", "")))
        if not parts:
            return JSONResponse({"error": "only <number> * <number> is supported"}, status_code=400)
        return {"result": round(float(parts[1]) * float(parts[2]), 2)}
    return JSONResponse({"error": f"no tool {name!r}"}, status_code=404)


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
    answer = agent_reply(body["messages"]) if _is_agent(body) else ANSWER
    usage = _usage(body, answer)

    if not body.get("stream"):
        await asyncio.sleep(delay)
        return {"id": "chatcmpl-chaos", "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": answer},
                             "finish_reason": "stop"}],
                "usage": usage}

    async def events():
        await asyncio.sleep(delay)  # nothing at all is sent before the first chunk
        for i, word in enumerate(answer.split(" ")):
            delta = {"role": "assistant", "content": word} if i == 0 else {"content": " " + word}
            chunk = {"id": "chatcmpl-chaos", "object": "chat.completion.chunk", "model": model,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            yield f"data: {json.dumps(chunk)}\n\n"
        last = {"id": "chatcmpl-chaos", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
        yield f"data: {json.dumps(last)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")

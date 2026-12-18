"""A small tool-using agent that calls models through the gateway, to produce agent-level telemetry.

    python -m agents.reference --demo                       # starts its own fake upstream and gateway
    python -m agents.reference --demo --loop-rate 0.2 --tool-error-rate 0.3
    python -m agents.reference --gateway http://127.0.0.1:8000 --tools http://127.0.0.1:8101/tools

It isn't a product: it exists to generate realistic agent traffic for the SLIs (task success, loop rate,
tool error rate). Each task is "How much do <n> <item> cost?". The agent asks the model for one step at a
time in a small JSON protocol: {"tool": name, "args": {...}} or {"answer": "..."}. A healthy run takes two
tool calls, lookup_price and calculate. The model and the tools are fake (chaos/upstream.py), so runs are
free, and their faults are switched at runtime: --loop-rate makes that share of tasks loop, and
--tool-error-rate makes that share of tool calls fail.

Telemetry follows the OTel GenAI agent conventions (see gateway/telemetry/names.py), so the same SLO rules
work for any agent framework that emits them: an invoke_agent span per task with execute_tool spans under
it, and the gen_ai.invoke_agent.* and gen_ai.execute_tool.duration metrics. A task's gateway calls join its
trace through the traceparent header. error.type on a failed task is one of OUTCOME_ERRORS, or the gateway's
error_type when the gateway refused or failed a call.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from gateway.telemetry import names as n
from gateway.telemetry.setup import DURATION_BUCKETS

AGENT_NAME = "reference-agent"
PROTOCOL = """You are reference-agent. You price orders using tools. Reply with one JSON object and nothing else:
{"tool": "<name>", "args": {...}} to call a tool, or {"answer": "<total>"} when you know the total.
Tools: lookup_price {"item": "<plural item name>"} gives the unit price;
calculate {"expression": "<number> * <number>"} multiplies. Tool results come back as TOOL RESULT {...}."""
TOOL_RESULT = "TOOL RESULT "
ITEMS = {"widgets": 4.5, "gears": 12.0, "bolts": 0.25, "springs": 1.75}  # what chaos/upstream.py prices

MAX_TOOL_CALLS = 10  # the loop guard: a task that wants more is stopped
# error.type values the agent sets itself; gateway failures carry the gateway's error_type instead.
OUTCOME_ERRORS = ("max_tool_calls", "invalid_reply", "wrong_answer")


@dataclass
class Task:
    id: str
    qty: int
    item: str

    @property
    def prompt(self) -> str:
        return f"How much do {self.qty} {self.item} cost? (order {self.id})"

    @property
    def expected(self) -> float:
        return round(self.qty * ITEMS[self.item], 2)


def make_task(i: int) -> Task:
    items = list(ITEMS)
    return Task(id=f"t{i:05d}-{uuid.uuid4().hex[:6]}", qty=1 + i % 9, item=items[i % len(items)])


@dataclass
class Outcome:
    task: Task
    error: str | None = None  # None: answered correctly
    answer: str | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    inference_calls: int = 0
    cost_usd: float = 0.0
    cost_reported: bool = False  # this gateway answers with a gw block; others (LiteLLM) don't
    seconds: float = 0.0


class AgentTelemetry:
    """Its own providers, like the gateway's, so tests can read what it emits."""

    def __init__(self, *, span_processors: list[SpanProcessor] = (), metric_readers: list[MetricReader] = (),
                 from_env: bool = True):
        resource = Resource.create({"service.name": AGENT_NAME})
        procs, readers = list(span_processors), list(metric_readers)
        if from_env and os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            procs.append(BatchSpanProcessor(OTLPSpanExporter()))
            readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=5000))
        self.tracer_provider = TracerProvider(resource=resource)
        for p in procs:
            self.tracer_provider.add_span_processor(p)
        self.tracer = self.tracer_provider.get_tracer(AGENT_NAME)
        views = [View(instrument_name=n.METRIC_AGENT_DURATION,
                      aggregation=ExplicitBucketHistogramAggregation(n.AGENT_DURATION_BUCKETS)),
                 View(instrument_name=n.METRIC_TOOL_DURATION,
                      aggregation=ExplicitBucketHistogramAggregation(DURATION_BUCKETS))]
        views += [View(instrument_name=name, aggregation=ExplicitBucketHistogramAggregation(n.AGENT_CALL_COUNT_BUCKETS))
                  for name in (n.METRIC_AGENT_TOOL_CALLS, n.METRIC_AGENT_INFERENCE_CALLS)]
        self.meter_provider = MeterProvider(resource=resource, metric_readers=readers, views=views)
        meter = self.meter_provider.get_meter(AGENT_NAME)
        self.duration = meter.create_histogram(n.METRIC_AGENT_DURATION, unit="s",
                                               description="Duration of an agent invocation")
        self.tool_calls = meter.create_histogram(n.METRIC_AGENT_TOOL_CALLS, unit="{tool_call}",
                                                 description="Tool calls made by one agent invocation")
        self.inference_calls = meter.create_histogram(n.METRIC_AGENT_INFERENCE_CALLS, unit="{inference_call}",
                                                      description="Model calls made by one agent invocation")
        self.tool_duration = meter.create_histogram(n.METRIC_TOOL_DURATION, unit="s",
                                                    description="Duration of one tool execution")

    def shutdown(self) -> None:
        self.meter_provider.shutdown()  # flushes the last metrics
        self.tracer_provider.shutdown()


class GatewayError(Exception):
    def __init__(self, error_type: str):
        super().__init__(error_type)
        self.error_type = error_type


class Agent:
    def __init__(self, gateway: httpx.AsyncClient, tools: httpx.AsyncClient, tel: AgentTelemetry, *,
                 route: str = "small_only", tenant: str = AGENT_NAME, max_tool_calls: int = MAX_TOOL_CALLS,
                 model: str | None = None):
        self.gateway, self.tools, self.tel = gateway, tools, tel
        self.route, self.tenant, self.max_tool_calls = route, tenant, max_tool_calls
        self.model = model  # this gateway picks the model itself; others (LiteLLM) need one named

    async def _model(self, task: Task, messages: list[dict], out: Outcome) -> str:
        headers = {"x-gw-route": self.route, "x-gw-tenant": self.tenant, "x-gw-task-id": task.id,
                   "x-gw-run-id": task.id}
        TraceContextTextMapPropagator().inject(headers)  # the gateway's spans join this task's trace
        out.inference_calls += 1
        try:
            r = await self.gateway.post("/v1/chat/completions", headers=headers,
                                        json={"messages": messages, "max_tokens": 200,
                                              **({"model": self.model} if self.model else {})})
        except httpx.TimeoutException as exc:
            raise GatewayError("timeout") from exc
        except httpx.HTTPError as exc:
            raise GatewayError("connection_error") from exc
        if r.status_code != 200:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = None
            raise GatewayError(detail.get("error_type", str(r.status_code)) if isinstance(detail, dict)
                               else str(r.status_code))
        body = r.json()
        if "gw" in body:
            out.cost_reported = True
            out.cost_usd += body["gw"].get("cost_usd") or 0.0
        return body["choices"][0]["message"]["content"]

    async def _tool(self, name: str, args: dict, out: Outcome) -> dict:
        """Runs one tool call and returns what the model is shown. Failures are results, not exceptions."""
        out.tool_calls += 1
        attrs = {n.GEN_AI_TOOL_NAME: name, n.GEN_AI_TOOL_TYPE: "function", n.GEN_AI_AGENT_NAME: AGENT_NAME}
        started = time.perf_counter()
        with self.tel.tracer.start_as_current_span(f"execute_tool {name}", kind=SpanKind.INTERNAL,
                                                   attributes={n.GEN_AI_OPERATION_NAME: "execute_tool", **attrs}) as span:
            error = None
            try:
                r = await self.tools.post(f"/{name}", json=args)
                if r.status_code == 200:
                    result = {"tool": name, "ok": True, "result": r.json()["result"]}
                else:
                    error = str(r.status_code)
                    result = {"tool": name, "ok": False, "error": r.text[:200]}
            except httpx.TimeoutException:
                error, result = "timeout", {"tool": name, "ok": False, "error": "timed out"}
            except httpx.HTTPError:
                error, result = "connection_error", {"tool": name, "ok": False, "error": "unreachable"}
            if error:
                out.tool_errors += 1
                attrs[n.ERROR_TYPE] = error
                span.set_attribute(n.ERROR_TYPE, error)
                span.set_status(Status(StatusCode.ERROR, error))
        self.tel.tool_duration.record(time.perf_counter() - started, attrs)
        return result

    async def run(self, task: Task) -> Outcome:
        out = Outcome(task)
        started = time.perf_counter()
        attrs = {n.GEN_AI_OPERATION_NAME: "invoke_agent", n.GEN_AI_AGENT_NAME: AGENT_NAME,
                 n.GEN_AI_AGENT_INVOCATION_ROOT: True}
        with self.tel.tracer.start_as_current_span(f"invoke_agent {AGENT_NAME}", kind=SpanKind.INTERNAL,
                                                   attributes=attrs) as span:
            span.set_attribute(n.GEN_AI_CONVERSATION_ID, task.id)
            span.set_attribute(n.GW_TASK_ID, task.id)
            try:
                out.answer = await self._steps(task, out)
                if out.answer is None:
                    out.error = "max_tool_calls"
                elif not _same_number(out.answer, task.expected):
                    out.error = "wrong_answer"
            except GatewayError as exc:
                out.error = exc.error_type
            except (ValueError, KeyError, TypeError):
                out.error = "invalid_reply"
            span.set_attribute(n.GW_COST_USD, out.cost_usd)
            if out.error:
                span.set_attribute(n.ERROR_TYPE, out.error)
                span.set_status(Status(StatusCode.ERROR, out.error))
        out.seconds = time.perf_counter() - started
        metric_attrs = {n.GEN_AI_OPERATION_NAME: "invoke_agent", n.GEN_AI_AGENT_NAME: AGENT_NAME}
        self.tel.tool_calls.record(out.tool_calls, metric_attrs)
        self.tel.inference_calls.record(out.inference_calls, metric_attrs)
        self.tel.duration.record(out.seconds, {**attrs, **({n.ERROR_TYPE: out.error} if out.error else {})})
        return out

    async def _steps(self, task: Task, out: Outcome) -> str | None:
        """The answer, or None when the task hit the tool call limit."""
        messages = [{"role": "system", "content": PROTOCOL}, {"role": "user", "content": task.prompt}]
        while True:
            reply = await self._model(task, messages, out)
            step = json.loads(reply)
            if "answer" in step:
                return str(step["answer"])
            name, args = step["tool"], step.get("args", {})
            if not isinstance(name, str) or not isinstance(args, dict):
                raise ValueError("bad tool call")
            if out.tool_calls >= self.max_tool_calls:
                return None
            result = await self._tool(name, args, out)
            messages += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": TOOL_RESULT + json.dumps(result)}]


def _same_number(answer: str, expected: float) -> bool:
    try:
        return abs(float(answer.strip().lstrip("$")) - expected) < 0.005
    except ValueError:
        return False


@dataclass
class Summary:
    outcomes: list[Outcome] = field(default_factory=list)

    def text(self) -> str:
        done = self.outcomes
        if not done:
            return "no tasks ran"
        ok = sum(o.error is None for o in done)
        loops = sum(o.tool_calls > 8 for o in done)
        calls = sum(o.tool_calls for o in done)
        errors: dict[str, int] = {}
        for o in done:
            if o.error:
                errors[o.error] = errors.get(o.error, 0) + 1
        lines = [f"tasks: {len(done)}, succeeded: {ok} ({ok / len(done):.0%})",
                 f"loop rate (more than 8 tool calls): {loops / len(done):.0%}",
                 f"tool calls: {calls}, failed: {sum(o.tool_errors for o in done)}"
                 + (f" ({sum(o.tool_errors for o in done) / calls:.0%})" if calls else ""),
                 f"model calls per task: {sum(o.inference_calls for o in done) / len(done):.1f}",
                 (f"cost per task: ${sum(o.cost_usd for o in done) / len(done):.6f} (mock prices)"
                  if any(o.cost_reported for o in done) else "cost per task: not reported by this gateway"),
                 f"median task time: {sorted(o.seconds for o in done)[len(done) // 2]:.2f}s"]
        if errors:
            lines.append("failures: " + ", ".join(f"{k} {v}" for k, v in sorted(errors.items())))
        return "\n".join(lines)


async def run_tasks(agent: Agent, *, tasks: int | None, duration_s: float | None, concurrency: int,
                    rate: float | None = None) -> Summary:
    """`tasks` tasks, or as many as fit in `duration_s`. `rate` caps each worker at that many tasks a second."""
    summary, counter = Summary(), iter(range(10**9))
    deadline = time.monotonic() + duration_s if duration_s else None

    async def worker():
        while True:
            i = next(counter)
            if (tasks is not None and i >= tasks) or (deadline and time.monotonic() >= deadline):
                return
            began = time.monotonic()
            summary.outcomes.append(await agent.run(make_task(i)))
            if rate:
                await asyncio.sleep(max(0.0, 1 / rate - (time.monotonic() - began)))

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return summary


async def _main(args) -> Summary:
    tools_base = args.tools.rstrip("/")
    upstream = tools_base.rsplit("/tools", 1)[0]
    key = os.environ.get("GATEWAY_API_KEY")  # from the environment, so it stays out of shell history
    auth = {"authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(base_url=args.gateway, timeout=60, headers=auth) as gw, \
            httpx.AsyncClient(base_url=tools_base, timeout=10) as tools:
        if args.loop_rate is not None or args.tool_error_rate is not None:
            model_fault = {"mode": "loop", "rate": args.loop_rate} if args.loop_rate else {"mode": "ok"}
            tool_fault = {"mode": "error", "rate": args.tool_error_rate} if args.tool_error_rate else {"mode": "ok"}
            for path, fault in (("/chaos", model_fault), ("/chaos/tools", tool_fault)):
                httpx.put(upstream + path, json=fault, timeout=5).raise_for_status()
            print(f"faults set: model {model_fault}, tools {tool_fault}")
        tel = AgentTelemetry()
        try:
            agent = Agent(gw, tools, tel, route=args.route, tenant=args.tenant, model=args.model)
            return await run_tasks(agent, tasks=None if args.duration_s else args.tasks,
                                   duration_s=args.duration_s, concurrency=args.concurrency, rate=args.rate)
        finally:
            tel.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true",
                    help="start the fake upstream (8101) and a gateway (8100) for the run, and stop them after")
    ap.add_argument("--gateway", default="http://127.0.0.1:8100")
    ap.add_argument("--tools", default="http://127.0.0.1:8101/tools")
    ap.add_argument("--route", default="small_only")
    ap.add_argument("--model", help="model name to send, for gateways that need one (LiteLLM); GATEWAY_API_KEY "
                                    "in the environment is sent as a bearer token")
    ap.add_argument("--tenant", default=AGENT_NAME)
    ap.add_argument("--tasks", type=int, default=20)
    ap.add_argument("--duration-s", type=float, help="run for this long instead of a number of tasks")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--rate", type=float, help="tasks per second per worker, at most")
    ap.add_argument("--loop-rate", type=float, help="share of tasks whose model loops (sets the upstream fault)")
    ap.add_argument("--tool-error-rate", type=float, help="share of tool calls that fail with HTTP 500")
    args = ap.parse_args()
    if args.demo:
        from chaos.run import ROOT, stack

        os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")  # the local collector

        with stack(ROOT / "chaos" / "results" / "logs"):
            summary = asyncio.run(_main(args))
    else:
        summary = asyncio.run(_main(args))
    print(summary.text())
    return 0


if __name__ == "__main__":
    sys.exit(main())

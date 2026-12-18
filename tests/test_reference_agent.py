"""The reference agent solves its tasks through the fake upstream, and its telemetry follows the GenAI agent
conventions: task outcome, tool calls per task, and failed tool calls are all readable from the metrics."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agents import reference
from agents.reference import Agent, AgentTelemetry, Task, run_tasks
from chaos import upstream
from gateway.api.app import create_app


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(upstream, "state", upstream.State())
    monkeypatch.setattr(upstream, "tool_state", upstream.State())


@pytest.fixture
def spans():
    return InMemorySpanExporter()


@pytest.fixture
def reader():
    return InMemoryMetricReader()


@pytest.fixture
def tel(spans, reader):
    return AgentTelemetry(span_processors=[SimpleSpanProcessor(spans)], metric_readers=[reader], from_env=False)


def _agent(tel, gateway_app=upstream.app) -> Agent:
    """The upstream speaks the chat API too, so it stands in for the gateway unless one is given."""
    gw = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://gw")
    tools = httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream.app), base_url="http://up/tools")
    return Agent(gw, tools, tel)


def _run(agent, tasks=8, concurrency=2):
    return asyncio.run(run_tasks(agent, tasks=tasks, duration_s=None, concurrency=concurrency))


def _points(reader, name):
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    return list(m.data.data_points)
    return []


def _fault(path, **fault):
    r = TestClient(upstream.app).put(path, json=fault)
    assert r.status_code == 200, r.text
    return r


def test_healthy_tasks_take_two_tool_calls_and_answer_correctly(tel, reader, spans):
    summary = _run(_agent(tel))
    assert [o.error for o in summary.outcomes] == [None] * 8
    assert {o.tool_calls for o in summary.outcomes} == {2}
    assert {o.inference_calls for o in summary.outcomes} == {3}

    (duration,) = _points(reader, "gen_ai.invoke_agent.duration")
    assert duration.count == 8 and "error.type" not in duration.attributes
    assert duration.attributes["gen_ai.agent.name"] == "reference-agent"
    assert duration.attributes["gen_ai.agent.invocation.root"] is True
    (calls,) = _points(reader, "gen_ai.invoke_agent.tool_calls")
    assert calls.sum == 16 and list(calls.explicit_bounds) == [1, 2, 4, 8, 16, 32, 64, 128]
    tools = {p.attributes["gen_ai.tool.name"]: p.count for p in _points(reader, "gen_ai.execute_tool.duration")}
    assert tools == {"lookup_price": 8, "calculate": 8}

    names = [s.name for s in spans.get_finished_spans()]
    assert names.count("invoke_agent reference-agent") == 8
    assert names.count("execute_tool lookup_price") == 8
    tool_span = next(s for s in spans.get_finished_spans() if s.name == "execute_tool calculate")
    agent_span = next(s for s in spans.get_finished_spans() if s.context.span_id == tool_span.parent.span_id)
    assert agent_span.name == "invoke_agent reference-agent"


def test_failed_tool_calls_are_retried_and_counted(tel, reader):
    _fault("/chaos/tools", mode="error", rate=0.5)
    summary = _run(_agent(tel))
    assert all(o.error is None for o in summary.outcomes)  # the model calls the tool again
    failed = [p for p in _points(reader, "gen_ai.execute_tool.duration") if "error.type" in p.attributes]
    total = sum(p.count for p in _points(reader, "gen_ai.execute_tool.duration"))
    assert {p.attributes["error.type"] for p in failed} == {"500"}
    assert sum(p.count for p in failed) == total // 2  # every other call: the fault rate is exact


def test_looping_tasks_hit_the_tool_call_limit(tel, reader):
    _fault("/chaos", mode="loop", rate=0.25)
    summary = _run(_agent(tel))
    looped = [o for o in summary.outcomes if o.error]
    assert len(looped) == 2 and {o.error for o in looped} == {"max_tool_calls"}
    assert {o.tool_calls for o in looped} == {reference.MAX_TOOL_CALLS}

    errors = {p.attributes.get("error.type"): p.count for p in _points(reader, "gen_ai.invoke_agent.duration")}
    assert errors == {None: 6, "max_tool_calls": 2}
    (calls,) = _points(reader, "gen_ai.invoke_agent.tool_calls")
    above_8 = calls.count - sum(calls.bucket_counts[:4])  # buckets up to le=8
    assert above_8 == 2  # what the loop-rate SLI counts


def test_a_gateway_failure_ends_the_task_with_its_error_type(tel, reader):
    class Refusing:
        async def __call__(self, scope, receive, send):
            body = json.dumps({"detail": {"error_type": "budget_exceeded", "message": "no"}}).encode()
            await send({"type": "http.response.start", "status": 429,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})

    outcome = asyncio.run(_agent(tel, Refusing()).run(Task("t1", 2, "gears")))
    assert outcome.error == "budget_exceeded" and outcome.tool_calls == 0
    (duration,) = _points(reader, "gen_ai.invoke_agent.duration")
    assert duration.attributes["error.type"] == "budget_exceeded"


def test_a_wrong_answer_is_a_failed_task(tel, monkeypatch):
    monkeypatch.setitem(reference.ITEMS, "gears", 99.0)  # the agent now expects a different total
    outcome = asyncio.run(_agent(tel).run(Task("t1", 2, "gears")))
    assert outcome.answer == "24.0" and outcome.error == "wrong_answer"


def test_tools_and_their_faults():
    c = TestClient(upstream.app)
    assert c.post("/tools/lookup_price", json={"item": "bolts"}).json() == {"result": 0.25}
    assert c.post("/tools/calculate", json={"expression": "3 * 4.5"}).json() == {"result": 13.5}
    assert c.post("/tools/calculate", json={"expression": "__import__('os')"}).status_code == 400
    assert c.post("/tools/lookup_price", json={"item": "unicorns"}).status_code == 404
    assert c.put("/chaos/tools", json={"mode": "loop"}).status_code == 422
    _fault("/chaos/tools", mode="error", rate=1, status=503)
    assert c.post("/tools/lookup_price", json={"item": "bolts"}).status_code == 503
    assert c.get("/chaos").json()["fault"]["mode"] == "ok"  # model faults are separate


def test_non_agent_requests_still_get_the_canned_answer():
    _fault("/chaos", mode="loop", rate=1)
    r = TestClient(upstream.app).post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["choices"][0]["message"]["content"] == upstream.ANSWER


def test_the_agent_and_the_fake_model_agree_on_prices_and_protocol():
    assert reference.ITEMS == upstream.PRICES
    assert reference.PROTOCOL.startswith(upstream.AGENT_PROTOCOL)
    assert reference.TOOL_RESULT == upstream.TOOL_RESULT


def test_gateway_requests_join_the_callers_trace(cfg, telemetry, span_exporter):
    trace_id, parent_id = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    r = TestClient(create_app(cfg, telemetry)).post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"x-gw-route": "small_only", "traceparent": f"00-{trace_id}-{parent_id}-01"})
    assert r.status_code == 200
    root = next(s for s in span_exporter.get_finished_spans() if s.name == "gateway.request")
    assert format(root.context.trace_id, "032x") == trace_id
    assert format(root.parent.span_id, "016x") == parent_id
    assert r.json()["gw"]["trace_id"] == trace_id


def test_a_model_name_is_sent_only_when_given(tel):
    seen = []

    async def app(scope, receive, send):
        if scope["type"] == "http":
            body = json.loads((await receive())["body"])
            seen.append(body.get("model"))
        await upstream.app(scope, _replay(body), send)

    def _replay(body):
        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        return receive

    asyncio.run(_agent(tel, app).run(Task("t1", 1, "bolts")))
    agent = _agent(tel, app)
    agent.model = "chaos-model"
    asyncio.run(agent.run(Task("t2", 1, "bolts")))
    assert seen == [None] * 3 + ["chaos-model"] * 3

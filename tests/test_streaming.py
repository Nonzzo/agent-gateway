"""Streaming: both adapters' event parsing, and the gateway's SSE, retries before the first token,
errors after it, cache hits and time-to-first-token metrics."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.api.app import create_app
from gateway.config import TierConfig
from gateway.providers import ChatRequest, ChatResult, Chunk, ProviderError
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.openai_compat import OpenAICompatProvider


def _cfg(provider):
    return TierConfig(provider=provider, model="m", price_in_per_mtok=1, price_out_per_mtok=2)


def _sse(*events) -> bytes:
    out = []
    for e in events:
        if isinstance(e, tuple):
            out.append(f"event: {e[0]}\ndata: {json.dumps(e[1])}\n\n")
        elif isinstance(e, str):
            out.append(e)
        else:
            out.append(f"data: {json.dumps(e)}\n\n")
    return "".join(out).encode()


def _collect(provider, req=None):
    async def run():
        return [item async for item in provider.stream(req or ChatRequest(
            messages=[{"role": "user", "content": "hi"}], model="m"))]
    return asyncio.run(run())


def _provider(cls, body: bytes, status=200, seen=None):
    def handler(request):
        if seen is not None:
            seen.update(json.loads(request.content))
        return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})
    return cls(_cfg("anthropic" if cls is AnthropicProvider else "openai_compat"), "k",
               httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _delta(**delta):
    return {"id": "c1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}


def test_openai_compat_stream_deepseek_style():
    seen = {}
    body = _sse(": keep-alive\n\n", _delta(role="assistant", content=""), _delta(reasoning_content="hmm"),
                _delta(content="Hel"), _delta(content="lo"),
                {"id": "c1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 9, "completion_tokens": 4, "prompt_cache_hit_tokens": 3}},
                "data: [DONE]\n\n")
    items = _collect(_provider(OpenAICompatProvider, body, seen=seen))
    assert items[:3] == [Chunk("hmm", reasoning=True), Chunk("Hel"), Chunk("lo")]
    result = items[-1]
    assert (result.content, result.input_tokens, result.output_tokens, result.cached_input_tokens,
            result.finish_reason, result.model) == ("Hello", 9, 4, 3, "stop", "deepseek-flash")
    assert seen["stream"] is True and seen["stream_options"] == {"include_usage": True}


def test_openai_compat_stream_openai_style_usage_chunk_and_length():
    body = _sse(_delta(content="Hi"),
                {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
                {"id": "c1", "model": "m", "choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1}},
                "data: [DONE]\n\n")
    result = _collect(_provider(OpenAICompatProvider, body))[-1]
    assert (result.content, result.truncated, result.usage_reported) == ("Hi", True, True)


@pytest.mark.parametrize("body,etype", [
    (_sse(_delta(content="Hi")), "connection_error"),  # cut off: no finish_reason, no [DONE]
    (_sse(_delta(content="Hi"), {"error": {"message": "overloaded", "type": "server_error"}}), "server_error"),
    (b"data: {not json\n\n", "bad_response"),
])
def test_openai_compat_stream_failures(body, etype):
    with pytest.raises(ProviderError) as ei:
        _collect(_provider(OpenAICompatProvider, body))
    assert ei.value.error_type == etype and ei.value.retryable


def test_openai_compat_stream_http_error_before_any_event():
    with pytest.raises(ProviderError) as ei:
        _collect(_provider(OpenAICompatProvider, b'{"error": "slow down"}', status=429))
    assert ei.value.error_type == "rate_limit"


ANTHROPIC_EVENTS = [
    ("message_start", {"type": "message_start", "message": {"id": "msg_1", "model": "claude-haiku-5-5", "content": [],
                                                           "usage": {"input_tokens": 20, "cache_read_input_tokens": 5,
                                                                     "output_tokens": 1}}}),
    ("ping", {"type": "ping"}),
    ("content_block_start", {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "thinking", "thinking": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "thinking_delta", "thinking": "let me see"}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "signature_delta", "signature": "abc"}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "text_delta", "text": "Hel"}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "text_delta", "text": "lo"}}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 15}}),
    ("message_stop", {"type": "message_stop"}),
]


def test_anthropic_stream_parses_text_thinking_and_cumulative_usage():
    seen = {}
    items = _collect(_provider(AnthropicProvider, _sse(*ANTHROPIC_EVENTS), seen=seen))
    assert items[:3] == [Chunk("let me see", reasoning=True), Chunk("Hel"), Chunk("lo")]
    result = items[-1]
    assert (result.content, result.input_tokens, result.cached_input_tokens, result.output_tokens,
            result.finish_reason, result.model) == ("Hello", 25, 5, 15, "end_turn", "claude-haiku-5-5")
    assert seen["stream"] is True


def test_anthropic_stream_error_event_and_cut_stream():
    overloaded = ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    with pytest.raises(ProviderError) as ei:
        _collect(_provider(AnthropicProvider, _sse(*ANTHROPIC_EVENTS[:6], overloaded)))
    assert (ei.value.error_type, ei.value.retryable) == ("server_error", True)
    with pytest.raises(ProviderError) as ei:
        _collect(_provider(AnthropicProvider, _sse(*ANTHROPIC_EVENTS[:7])))
    assert ei.value.error_type == "connection_error"


# --- the gateway ---

class Script:
    """A streaming provider that fails, thinks or answers as told. Each call takes the next plan."""
    name = "script"

    def __init__(self, *plans):
        self.plans = list(plans)
        self.calls = 0

    async def chat(self, req):
        raise AssertionError("not used")

    async def stream(self, req):
        plan = self.plans[min(self.calls, len(self.plans) - 1)]
        self.calls += 1
        text = []
        for step in plan:
            if isinstance(step, ProviderError):
                raise step
            if step.startswith("think:"):
                yield Chunk(step[6:], reasoning=True)
            else:
                text.append(step)
                yield Chunk(step)
        yield ChatResult(content="".join(text), model="m", input_tokens=10, output_tokens=5, finish_reason="stop")

    async def aclose(self):
        return None


def _overloaded():
    return ProviderError("overloaded", retryable=True, error_type="server_error")


def _events(r) -> list:
    out = []
    for block in r.text.split("\n\n"):
        if block.startswith("data: "):
            data = block[6:]
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def _stream(client, headers=None, text="Write a haiku about rain."):
    return client.post("/v1/chat/completions", headers={"x-gw-route": "small_only", **(headers or {})},
                       json={"messages": [{"role": "user", "content": text}], "stream": True})


def _text(events) -> str:
    return "".join(e["choices"][0]["delta"].get("content", "") for e in events
                   if isinstance(e, dict) and e.get("choices"))


def test_mock_stream_is_openai_shaped_and_reports_ttft(client, metric_reader, span_exporter):
    r = _stream(client)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _events(r)
    assert events[-1] == "[DONE]"
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert _text(events) == "mock response"
    final = events[-2]
    assert final["choices"] == [] and final["usage"]["total_tokens"] > 0
    gw = final["gw"]
    assert (gw["tier"], gw["stream"]) == ("small", True) and gw["cost_usd"] > 0
    assert gw["ttft_ms"] is not None and gw["provider_ttfc_ms"] is not None
    names = {m.name for rm in metric_reader.get_metrics_data().resource_metrics
             for sm in rm.scope_metrics for m in sm.metrics}
    assert {"gen_ai.client.inference.time_to_first_chunk", "gw.request.time_to_first_token"} <= names
    root = next(s for s in span_exporter.get_finished_spans() if s.name == "gateway.request")
    assert root.attributes["gw.stream"] is True and root.attributes["gw.time_to_first_token"] > 0
    chat = next(s for s in span_exporter.get_finished_spans() if s.name.startswith("chat "))
    assert chat.parent.span_id == root.context.span_id
    assert chat.attributes["gen_ai.response.time_to_first_chunk"] > 0


def test_errors_before_the_first_token_are_retried(cfg, telemetry):
    small = Script(["think:hmm", _overloaded()], ["Hi", " there"])
    app = create_app(cfg, telemetry, providers={"small": small, "frontier": Script(["x"])})
    events = _events(_stream(TestClient(app)))
    assert _text(events) == "Hi there" and events[-2]["gw"]["retries"] == 1 and small.calls == 2


def test_routed_stream_fails_over_before_the_first_token(cfg, telemetry):
    cfg.tiers["small"].fallback = "frontier"
    cfg.reliability.retry.max_attempts = 1
    app = create_app(cfg, telemetry, providers={"small": Script([_overloaded()]), "frontier": Script(["Backup"])})
    gw = _events(_stream(TestClient(app), {"x-gw-route": "routed"}, text="What is 2+2?"))[-2]["gw"]
    assert (gw["tier"], gw["failover_from"], gw["failover_reason"]) == ("frontier", "small", "server_error")


def test_error_after_the_first_token_ends_the_stream_with_an_error_event(cfg, telemetry, metric_reader):
    app = create_app(cfg, telemetry, providers={"small": Script(["Hal", _overloaded()]), "frontier": Script(["x"])})
    events = _events(_stream(TestClient(app)))
    assert _text(events) == "Hal"
    assert events[-2] == {"error": {"error_type": "server_error", "message": "overloaded", "tier": "small"}}
    assert events[-1] == "[DONE]"
    outcomes = {dp.attributes["gw.outcome"]: dp.value for rm in metric_reader.get_metrics_data().resource_metrics
                for sm in rm.scope_metrics for m in sm.metrics if m.name == "gw.requests"
                for dp in m.data.data_points if dp.attributes.get("gw.tier") == "small"
                and dp.attributes.get("gw.route.mode") == "small_only"}
    assert outcomes["error"] == 1


def test_error_with_nothing_sent_is_a_plain_http_error(cfg, telemetry):
    cfg.reliability.retry.max_attempts = 1
    app = create_app(cfg, telemetry, providers={"small": Script([_overloaded()]), "frontier": Script(["x"])})
    r = _stream(TestClient(app))
    assert r.status_code == 502 and r.json()["detail"]["error_type"] == "server_error"


def test_streamed_answers_fill_the_cache_and_hits_stream(cfg, telemetry):
    cfg.cache.enabled = True
    cfg.cache.strictness = "exact"
    cfg.cache.shadow.sample_rate = 0
    small = Script(["Rain ", "falls"])
    client = TestClient(create_app(cfg, telemetry, providers={"small": small, "frontier": Script(["x"])}))
    first = _events(_stream(client))[-2]["gw"]
    assert first["cache"]["stored"] is True
    events = _events(_stream(client))
    gw = events[-2]["gw"]
    assert _text(events) == "Rain falls" and gw["tier"] == "cache" and gw["ttft_ms"] is not None
    assert small.calls == 1


def test_client_leaving_mid_stream_releases_the_breaker(cfg, telemetry, metric_reader):
    from gateway.control import BudgetLedger, Store, Switches
    from gateway.reliability import TierCaller

    store = Store(None)
    caller = TierCaller(cfg, {"small": Script(["one", " two", " three"]), "frontier": Script(["x"])}, telemetry,
                        BudgetLedger({}, store), Switches(cfg, store))
    req = ChatRequest(messages=[{"role": "user", "content": "hi"}], model="")

    async def run():
        ts = await caller.stream("small", req, "acme", failover=False)
        pieces = aiter(ts)
        assert await anext(pieces) == "one"
        await pieces.aclose()  # what a disconnect does to the response generator
        return ts
    ts = asyncio.run(run())
    assert ts.result is None
    breaker = caller.breakers[cfg.tiers["small"].otel_provider_name]
    assert breaker.acquire() is not None  # the permit was given back
    errors = [dp.attributes.get("error.type") for rm in metric_reader.get_metrics_data().resource_metrics
              for sm in rm.scope_metrics for m in sm.metrics if m.name == "gen_ai.client.operation.duration"
              for dp in m.data.data_points]
    assert "client_cancelled" in errors

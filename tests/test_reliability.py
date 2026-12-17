import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.api.app import create_app
from gateway.config import BreakerConfig, GatewayConfig, RetryConfig, TierConfig, load_config
from gateway.providers import ChatRequest, ChatResult, ProviderError
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.openai_compat import OpenAICompatProvider
from gateway.reliability import CircuitBreaker, retry_delay_s

BODY = {"messages": [{"role": "user", "content": "hello"}]}
HARD = {"messages": [{"role": "user", "content": "calculate it"}]}


# --- breaker ---

class _Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def breaker():
    clock = _Clock()
    b = CircuitBreaker(BreakerConfig(window_s=60, min_calls=4, failure_rate=0.5, open_s=30), clock=clock)
    b.clock = clock
    return b


def _run(b, *outcomes):
    for ok in outcomes:
        b.record(b.acquire(), ok)


def test_breaker_needs_min_calls_and_failure_rate(breaker):
    _run(breaker, False, False, False)
    assert breaker.state == "closed"  # three calls is below min_calls
    _run(breaker, True)
    assert breaker.state == "open" and breaker.acquire() is None  # 3 of 4 failed


def test_breaker_stays_closed_below_failure_rate(breaker):
    _run(breaker, True, True, True, False, False)
    assert breaker.state == "closed"


def test_breaker_forgets_old_failures(breaker):
    _run(breaker, False, False, False)
    breaker.clock.now = 61
    _run(breaker, False)
    assert breaker.state == "closed"


@pytest.mark.parametrize("probe_ok,state", [(True, "closed"), (False, "open")])
def test_one_probe_decides_after_open_period(breaker, probe_ok, state):
    _run(breaker, False, False, False, False)
    breaker.clock.now = 10
    assert breaker.retry_after_s() == 20 and breaker.acquire() is None
    breaker.clock.now = 30
    probe = breaker.acquire()
    assert probe is not None and breaker.acquire() is None  # only one probe at a time
    breaker.record(probe, probe_ok)
    assert breaker.state == state


def test_cancelled_probe_frees_the_slot(breaker):
    _run(breaker, False, False, False, False)
    breaker.clock.now = 30
    breaker.release(breaker.acquire())
    assert breaker.acquire() is not None


def test_call_started_before_the_trip_cannot_close_the_breaker(breaker):
    slow = breaker.acquire()
    _run(breaker, False, False, False, False)
    breaker.clock.now = 30
    assert breaker.acquire() is not None
    breaker.record(slow, True)
    assert breaker.state == "half_open"


# --- retry timing ---

def _err(retryable=True, retry_after_s=None):
    return ProviderError("x", retryable=retryable, retry_after_s=retry_after_s)


def test_retry_delay():
    cfg = RetryConfig(max_attempts=3, base_delay_s=1, max_delay_s=5, budget_s=10)

    def delay(err, attempt=1, elapsed=0.0):
        return retry_delay_s(cfg, err, attempt, elapsed, rand=lambda: 1.0)

    assert [delay(_err(), a) for a in (1, 2, 3)] == [1, 2, None]
    assert delay(_err(retryable=False)) is None
    assert delay(_err(retry_after_s=3)) == 3
    assert delay(_err(retry_after_s=6)) is None  # longer than max_delay_s
    assert delay(_err(), elapsed=9.5) is None  # would pass the budget


# --- through the gateway ---

class _Scripted:
    """Raises or returns each step in turn; the last one repeats."""
    name = "scripted"

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0

    async def chat(self, req):
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if step == "ok":
            return ChatResult(content="fine", model=req.model, input_tokens=10, output_tokens=1)
        retryable = step not in ("client_error", "account_error", "unsupported_parameter")
        raise ProviderError(step, retryable=retryable, error_type=step)


@pytest.fixture
def two_providers(cfg):
    """small on provider A; small_thinking and frontier on B, each with a fallback."""
    cfg.tiers["small"].provider_name = "prov-a"
    cfg.tiers["small"].fallback = "frontier"
    cfg.tiers["frontier"].provider_name = "prov-b"
    cfg.tiers["frontier"].fallback = "small"
    return cfg


def _client(cfg, telemetry, small, frontier):
    return TestClient(create_app(cfg, telemetry, providers={
        "small": small, "small_thinking": _Scripted("ok"), "frontier": frontier}))


def _post(client, route, body=BODY):
    return client.post("/v1/chat/completions", json=body, headers={"x-gw-route": route})


def _points(reader, name):
    data = reader.get_metrics_data()
    return {tuple(sorted((k, v) for k, v in dp.attributes.items())): dp.value
            for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics if m.name == name
            for dp in m.data.data_points}


def test_transient_error_is_retried(two_providers, telemetry, span_exporter, metric_reader):
    small = _Scripted("server_error", "rate_limit", "ok")
    gw = _post(_client(two_providers, telemetry, small, _Scripted("ok")), "small_only").json()["gw"]
    assert gw["retries"] == 2 and gw["tier"] == "small" and gw["failover_from"] is None
    chats = [s for s in span_exporter.get_finished_spans() if s.name.startswith("chat ")]
    assert [s.attributes["gw.attempt"] for s in chats] == [1, 2, 3]
    assert sum(_points(metric_reader, "gw.retries").values()) == 2
    assert sum(_points(metric_reader, "gw.requests").values()) == 1


@pytest.mark.parametrize("error", ["client_error", "unsupported_parameter"])
def test_bad_requests_are_not_retried_or_failed_over(two_providers, telemetry, metric_reader, error):
    small, frontier = _Scripted(error), _Scripted("ok")
    assert _post(_client(two_providers, telemetry, small, frontier), "routed").status_code in (400, 502)
    assert (small.calls, frontier.calls) == (1, 0)
    [(attrs, _)] = _points(metric_reader, "gw.requests").items()
    assert dict(attrs)["gw.outcome"] == "client_error"


def test_routed_fails_over_and_says_so(two_providers, telemetry, metric_reader):
    small, frontier = _Scripted("server_error"), _Scripted("ok")
    r = _post(_client(two_providers, telemetry, small, frontier), "routed")
    gw = r.json()["gw"]
    assert r.status_code == 200 and (small.calls, frontier.calls) == (3, 1)
    assert (gw["tier"], gw["failover_from"], gw["failover_reason"]) == ("frontier", "small", "server_error")
    assert gw["retries"] == 2  # the failed tier's retries count too
    assert sum(_points(metric_reader, "gw.failovers").values()) == 1


def test_account_problem_fails_over_without_retrying(two_providers, telemetry):
    small, frontier = _Scripted("ok"), _Scripted("account_error")
    gw = _post(_client(two_providers, telemetry, small, frontier), "routed", HARD).json()["gw"]
    assert gw["failover_reason"] == "account_error" and frontier.calls == 1


def test_fixed_routes_never_switch_model(two_providers, telemetry):
    small, frontier = _Scripted("server_error"), _Scripted("ok")
    assert _post(_client(two_providers, telemetry, small, frontier), "small_only").status_code == 502
    assert frontier.calls == 0


def test_failed_over_answer_is_not_escalated_to_the_same_tier(two_providers, telemetry):
    small, frontier = _Scripted("server_error"), _Scripted("ok")
    body = {**BODY, "response_format": {"type": "json_object"}}  # "fine" is not JSON
    assert _post(_client(two_providers, telemetry, small, frontier), "routed", body).status_code == 200
    assert frontier.calls == 1


def test_both_providers_down_reports_the_first_problem(two_providers, telemetry):
    client = _client(two_providers, telemetry, _Scripted("timeout"), _Scripted("server_error"))
    r = _post(client, "routed")
    assert r.status_code == 504 and r.json()["detail"]["tier"] == "small"
    assert r.json()["detail"]["backup_error"].startswith("frontier: server_error")


def test_open_breaker_stops_calls_then_recovers(two_providers, telemetry, metric_reader):
    two_providers.reliability.breaker = BreakerConfig(min_calls=3, open_s=0.2)
    small = _Scripted("server_error", "server_error", "server_error", "ok")
    client = _client(two_providers, telemetry, small, _Scripted("ok"))
    assert _post(client, "small_only").status_code == 502 and small.calls == 3
    state = _points(metric_reader, "gw.breaker.state")
    assert state[(("gen_ai.provider.name", "prov-a"),)] == 2 and state[(("gen_ai.provider.name", "prov-b"),)] == 0

    r = _post(client, "small_only")
    assert r.status_code == 503 and r.headers["retry-after"] == "1" and small.calls == 3  # not called
    assert _post(client, "routed").json()["gw"]["failover_reason"] == "circuit_open"

    import time
    time.sleep(0.25)
    assert _post(client, "small_only").status_code == 200  # the probe succeeds
    moves = {dict(k)["gw.breaker.state"]: v for k, v in _points(metric_reader, "gw.breaker.transitions").items()
             if dict(k)["gen_ai.provider.name"] == "prov-a"}
    assert moves == {"open": 1, "half_open": 1, "closed": 1}


def test_no_retry_once_the_breaker_opens(two_providers, telemetry):
    two_providers.reliability.breaker = BreakerConfig(min_calls=2)
    small = _Scripted("server_error")
    gw = _post(_client(two_providers, telemetry, small, _Scripted("ok")), "routed").json()["gw"]
    assert (small.calls, gw["retries"], gw["failover_reason"]) == (2, 1, "server_error")


def test_breaker_transitions_start_at_zero(two_providers, telemetry, metric_reader):
    _client(two_providers, telemetry, _Scripted("ok"), _Scripted("ok"))
    points = _points(metric_reader, "gw.breaker.transitions")
    assert len(points) == 9 and set(points.values()) == {0}  # 3 providers x 3 states


def test_retry_and_failover_counters_start_at_zero(two_providers, telemetry, metric_reader):
    """A first retry or failover after a quiet spell must be an increase from 0, or rate() never sees it."""
    client = _client(two_providers, telemetry, _Scripted("server_error"), _Scripted("ok"))
    retries, failovers = _points(metric_reader, "gw.retries"), _points(metric_reader, "gw.failovers")
    assert retries and set(retries.values()) == {0} and failovers and set(failovers.values()) == {0}
    assert {dict(k)["gen_ai.provider.name"] for k in retries} == {"prov-a", "prov-b", "mock"}
    assert "account_error" not in {dict(k)["error.type"] for k in retries}  # never retried
    assert {(dict(k)["gw.failover.from"], dict(k)["gw.failover.to"]) for k in failovers} == {
        ("small", "frontier"), ("frontier", "small")}
    assert _post(client, "routed").json()["gw"]["failover_reason"] == "server_error"
    after_r, after_f = _points(metric_reader, "gw.retries"), _points(metric_reader, "gw.failovers")
    assert after_r.keys() == retries.keys() and after_f.keys() == failovers.keys()  # no new series
    assert sum(after_r.values()) >= 1 and sum(after_f.values()) == 1


def test_invalid_fallback_is_rejected(cfg):
    for bad in ("nope", "small"):
        tiers = {k: v.model_dump() for k, v in cfg.tiers.items()}
        tiers["small"]["fallback"] = bad
        with pytest.raises(ValidationError, match="invalid fallback"):
            GatewayConfig(tiers=tiers)


def test_mock_config_still_loads():
    assert load_config("config/gateway.mock.yaml").reliability.retry.max_attempts == 3


# --- error mapping in the adapters ---

def _chat(cls, provider, response):
    cfg = TierConfig(provider=provider, model="m", price_in_per_mtok=1, price_out_per_mtok=1)
    p = cls(cfg, "k", httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.chat(ChatRequest(messages=[{"role": "user", "content": "x"}], model="m")))
    return ei.value


@pytest.mark.parametrize("cls,provider", [(OpenAICompatProvider, "openai_compat"), (AnthropicProvider, "anthropic")])
def test_adapter_failures_are_classified(cls, provider):
    e = _chat(cls, provider, httpx.Response(429, headers={"retry-after": "7"}, text="slow down"))
    assert e.error_type == "rate_limit" and e.retry_after_s == 7
    assert _chat(cls, provider, httpx.Response(401, text="bad key")).error_type == "account_error"
    e = _chat(cls, provider, httpx.Response(200, text="<html>proxy error</html>"))
    assert e.error_type == "bad_response" and e.retryable
    assert _chat(cls, provider, httpx.Response(200, json=[])).error_type == "bad_response"


def test_anthropic_empty_balance_is_an_account_problem():
    body = {"type": "error", "error": {"type": "invalid_request_error",
                                       "message": "Your credit balance is too low to access the Anthropic API."}}
    e = _chat(AnthropicProvider, "anthropic", httpx.Response(400, json=body))
    assert e.error_type == "account_error" and not e.retryable
    other = httpx.Response(400, json={"type": "error", "error": {"message": "bad field"}})
    assert _chat(AnthropicProvider, "anthropic", other).error_type == "client_error"

"""breaker.without_fallback: what an open breaker does to a request with nothing left to fail over to."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.api.app import create_app
from gateway.config import BreakerConfig
from gateway.control import BudgetLedger, Switches
from gateway.control.store import Store
from gateway.providers import ChatRequest, ProviderError
from gateway.reliability import CircuitBreaker
from gateway.reliability.caller import BYPASS, TierCaller
from tests.test_inference_per_call import _calls
from tests.test_reliability import _client, _post, _Scripted, two_providers  # noqa: F401
from tests.test_streaming import Script, _events, _overloaded, _stream

DOWN = ["server_error"] * 3


def _breaker(cfg, mode):
    cfg.reliability.breaker = BreakerConfig(min_calls=3, open_s=30, without_fallback=mode)


def test_refuse_is_the_default_and_other_values_are_rejected():
    assert BreakerConfig().without_fallback == "refuse"
    with pytest.raises(ValidationError):
        BreakerConfig(without_fallback="maybe")


@pytest.mark.parametrize("mode,status,calls", [("refuse", 503, 3), ("try", 200, 4)])
def test_a_fixed_route_behind_an_open_breaker(two_providers, telemetry, metric_reader, mode, status, calls):
    _breaker(two_providers, mode)
    small = _Scripted(*DOWN, "ok")
    client = _client(two_providers, telemetry, small, _Scripted("ok"))
    assert _post(client, "small_only").status_code == 502  # opens the breaker
    assert _post(client, "small_only").status_code == status and small.calls == calls
    assert (("prov-a", "circuit_open") in _calls(metric_reader)) == (mode == "refuse")


def test_try_keeps_retrying_while_the_breaker_is_open(two_providers, telemetry, span_exporter):
    _breaker(two_providers, "try")
    small = _Scripted(*DOWN, "server_error", "server_error", "ok")
    client = _client(two_providers, telemetry, small, _Scripted("ok"))
    _post(client, "small_only")
    assert _post(client, "small_only").json()["gw"]["retries"] == 2 and small.calls == 6
    chats = [s for s in span_exporter.get_finished_spans() if s.name.startswith("chat ")]
    assert [s.attributes.get("gw.breaker.bypassed", False) for s in chats] == [False] * 3 + [True] * 3


def test_try_still_fails_over_when_there_is_a_fallback(two_providers, telemetry):
    _breaker(two_providers, "try")
    small, frontier = _Scripted(*DOWN, "ok"), _Scripted("ok")
    client = _client(two_providers, telemetry, small, frontier)
    _post(client, "routed")
    gw = _post(client, "routed").json()["gw"]
    assert gw["failover_reason"] == "circuit_open" and (small.calls, frontier.calls) == (3, 2)


def test_try_also_covers_the_fallback_itself(two_providers, telemetry):
    _breaker(two_providers, "try")
    small, frontier = _Scripted("server_error"), _Scripted(*DOWN, "ok")
    client = _client(two_providers, telemetry, small, frontier)
    assert _post(client, "routed").status_code == 502  # both breakers open
    assert _post(client, "routed").status_code == 200 and frontier.calls == 4


def test_try_never_overrides_a_kill_switch(two_providers, telemetry, monkeypatch):
    monkeypatch.setenv("GW_ADMIN_TOKEN", "s3cret")
    _breaker(two_providers, "try")
    small = _Scripted("ok")
    client = _client(two_providers, telemetry, small, _Scripted("ok"))
    client.patch("/admin/switches", json={"disabled_providers": ["prov-a"]},
                 headers={"authorization": "Bearer s3cret"})
    assert _post(client, "small_only").status_code == 503 and small.calls == 0


def test_background_calls_are_refused_even_with_try(two_providers, telemetry):
    _breaker(two_providers, "try")
    small, store = _Scripted(*DOWN, "ok"), Store()
    caller = TierCaller(two_providers, {"small": small}, telemetry, BudgetLedger({}, store),
                        Switches(two_providers, store))
    req = ChatRequest(messages=[{"role": "user", "content": "x"}], model="")

    def call(**kw):
        return asyncio.run(caller.call("small", req, "default", failover=False, **kw))

    with pytest.raises(ProviderError):
        call()  # opens the breaker
    with pytest.raises(ProviderError) as ei:
        call(background=True)
    assert ei.value.error_type == "circuit_open" and small.calls == 3
    assert call().result.content == "fine"  # someone is waiting for this one


def test_calls_past_the_breaker_do_not_move_it():
    now = [0.0]
    b = CircuitBreaker(BreakerConfig(min_calls=1, open_s=30), clock=lambda: now[0])
    b.record(b.acquire(), False)
    now[0] = 20
    b.record(BYPASS, False)  # would restart the 30 s wait
    b.record(BYPASS, True)
    b.release(BYPASS)
    assert b.state == "open" and b.retry_after_s() == 10


def test_a_stream_is_tried_past_an_open_breaker(cfg, telemetry):
    cfg.reliability.retry.base_delay_s = 0
    _breaker(cfg, "try")
    small = Script([_overloaded()], [_overloaded()], [_overloaded()], ["Hi"])
    client = TestClient(create_app(cfg, telemetry, providers={"small": small, "frontier": Script(["x"])}))
    _stream(client)
    assert _events(_stream(client))[-2]["gw"]["tier"] == "small" and small.calls == 4

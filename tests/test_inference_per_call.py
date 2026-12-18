"""gen_ai.client.inference.duration counts logical calls: one per call to a tier, retries included, as the
GenAI conventions define it. Failed attempts that were retried show on gw.retries and their own spans."""
import time

from fastapi.testclient import TestClient

from gateway.api.app import create_app
from gateway.config import BreakerConfig
from tests.test_reliability import BODY, _client, _post, _Scripted, two_providers  # noqa: F401
from tests.test_streaming import Script, _events, _overloaded, _stream

DURATION = "gen_ai.client.inference.duration"


def _calls(reader) -> dict[tuple[str, str], int]:
    """(provider, error_type or "ok") -> count."""
    out: dict[tuple[str, str], int] = {}
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == DURATION:
                    for dp in m.data.data_points:
                        key = (dp.attributes["gen_ai.provider.name"], dp.attributes.get("error.type", "ok"))
                        out[key] = out.get(key, 0) + dp.count
    return out


def _retries(reader) -> int:
    return sum(dp.value for rm in reader.get_metrics_data().resource_metrics for sm in rm.scope_metrics
               for m in sm.metrics if m.name == "gw.retries" for dp in m.data.data_points)


def test_a_retried_call_that_succeeds_is_one_ok_call(two_providers, telemetry, span_exporter, metric_reader):
    small = _Scripted("server_error", "rate_limit", "ok")
    assert _post(_client(two_providers, telemetry, small, _Scripted("ok")), "small_only").status_code == 200
    assert _calls(metric_reader) == {("prov-a", "ok"): 1}
    assert _retries(metric_reader) == 2  # the failed attempts stay visible here
    assert len([s for s in span_exporter.get_finished_spans() if s.name.startswith("chat ")]) == 3


def test_a_call_that_fails_every_attempt_is_one_failed_call(two_providers, telemetry, metric_reader):
    small = _Scripted("server_error")
    assert _post(_client(two_providers, telemetry, small, _Scripted("ok")), "small_only").status_code == 502
    assert small.calls == 3 and _calls(metric_reader) == {("prov-a", "server_error"): 1}


def test_its_duration_covers_every_attempt(two_providers, telemetry, metric_reader):
    class SlowFirst(_Scripted):
        async def chat(self, req):
            if self.calls == 0:
                time.sleep(0.05)
            return await super().chat(req)

    _post(_client(two_providers, telemetry, SlowFirst("server_error", "ok"), _Scripted("ok")), "small_only")
    [dp] = [dp for rm in metric_reader.get_metrics_data().resource_metrics for sm in rm.scope_metrics
            for m in sm.metrics if m.name == DURATION for dp in m.data.data_points]
    assert dp.sum >= 0.05  # the wait between the attempts is part of the call


def test_failover_is_a_second_call_to_another_provider(two_providers, telemetry, metric_reader):
    small, frontier = _Scripted("server_error"), _Scripted("ok")
    assert _post(_client(two_providers, telemetry, small, frontier), "routed").status_code == 200
    assert _calls(metric_reader) == {("prov-a", "server_error"): 1, ("prov-b", "ok"): 1}


def test_a_call_refused_by_an_open_breaker_is_a_failed_call(two_providers, telemetry, metric_reader):
    # Otherwise a provider that is down, behind an open breaker, shows only its probes failing.
    two_providers.reliability.breaker = BreakerConfig(min_calls=3, open_s=30)
    client = _client(two_providers, telemetry, _Scripted("server_error"), _Scripted("ok"))
    _post(client, "small_only")  # opens the breaker
    assert _post(client, "small_only").status_code == 503
    assert _calls(metric_reader) == {("prov-a", "server_error"): 1, ("prov-a", "circuit_open"): 1}


def test_a_provider_switched_off_by_an_operator_is_not_a_failed_call(two_providers, telemetry, metric_reader,
                                                                     monkeypatch):
    monkeypatch.setenv("GW_ADMIN_TOKEN", "s3cret")
    client = _client(two_providers, telemetry, _Scripted("ok"), _Scripted("ok"))
    r = client.patch("/admin/switches", json={"disabled_providers": ["prov-a"]},
                     headers={"authorization": "Bearer s3cret"})
    assert r.status_code == 200
    assert _post(client, "small_only").status_code == 503
    assert _calls(metric_reader) == {}


def test_a_retried_stream_is_one_call(cfg, telemetry, metric_reader):
    small = Script(["think:hmm", _overloaded()], ["Hi", " there"])
    app = create_app(cfg, telemetry, providers={"small": small, "frontier": Script(["x"])})
    events = _events(_stream(TestClient(app)))
    assert events[-2]["gw"]["retries"] == 1 and small.calls == 2
    assert {k[1]: v for k, v in _calls(metric_reader).items()} == {"ok": 1}


def test_a_stream_that_breaks_after_text_is_one_failed_call(cfg, telemetry, metric_reader):
    app = create_app(cfg, telemetry, providers={"small": Script(["Hal", _overloaded()]), "frontier": Script(["x"])})
    _stream(TestClient(app))
    assert {k[1]: v for k, v in _calls(metric_reader).items()} == {"server_error": 1}


def test_a_stream_call_is_timed_from_its_first_attempt(cfg, telemetry, metric_reader):
    class Slow(Script):
        async def stream(self, req):
            if self.calls == 0:
                time.sleep(0.05)
            async for item in super().stream(req):
                yield item

    cfg.reliability.retry.base_delay_s = 0
    app = create_app(cfg, telemetry, providers={"small": Slow([_overloaded()], ["ok"]), "frontier": Script(["x"])})
    _stream(TestClient(app))
    [dp] = [dp for rm in metric_reader.get_metrics_data().resource_metrics for sm in rm.scope_metrics
            for m in sm.metrics if m.name == DURATION for dp in m.data.data_points]
    assert dp.count == 1 and dp.sum >= 0.05

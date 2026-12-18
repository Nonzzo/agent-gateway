import pytest
from fastapi.testclient import TestClient

from gateway.api.app import create_app
from gateway.providers import ChatResult, ProviderError

BODY = {"messages": [{"role": "user", "content": "hello there"}]}


def test_default_route_is_frontier_and_response_has_cost(client):
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 200
    d = r.json()
    assert d["gw"]["tier"] == "frontier" and d["gw"]["cost_usd"] > 0
    assert d["usage"]["total_tokens"] == d["usage"]["prompt_tokens"] + d["usage"]["completion_tokens"]


def test_small_only_header_routes_to_small_and_costs_less(client):
    big = client.post("/v1/chat/completions", json=BODY, headers={"x-gw-route": "frontier_only"}).json()
    small = client.post("/v1/chat/completions", json=BODY, headers={"x-gw-route": "small_only"}).json()
    assert small["gw"]["tier"] == "small"
    assert small["gw"]["cost_usd"] < big["gw"]["cost_usd"]


def test_bad_route_rejected(client):
    assert client.post("/v1/chat/completions", json=BODY, headers={"x-gw-route": "nope"}).status_code == 400


def test_spans_carry_genai_and_gateway_attributes(client, span_exporter):
    client.post("/v1/chat/completions", json=BODY,
                headers={"x-gw-run-id": "run-1", "x-gw-task-id": "t-9", "x-gw-route": "small_only"})
    spans = {s.name: s for s in span_exporter.get_finished_spans()}
    assert {"route.decide"} <= set(spans) and "verify" not in spans  # fixed routes never escalate
    root, chat = spans["gateway.request"], spans["chat mock-small"]
    assert root.attributes["gen_ai.conversation.id"] == "run-1"
    assert root.attributes["gw.task.id"] == "t-9" and root.attributes["gw.route.tier"] == "small"
    assert chat.attributes["gen_ai.operation.name"] == "chat"
    assert chat.attributes["gen_ai.provider.name"] == "mock"
    assert chat.attributes["gen_ai.usage.input_tokens"] > 0
    assert chat.parent.span_id == root.context.span_id


def test_metrics_emitted(client, metric_reader):
    client.post("/v1/chat/completions", json=BODY)
    data = metric_reader.get_metrics_data()
    metrics = {m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}
    assert {"gen_ai.client.inference.usage.input_tokens", "gen_ai.client.inference.usage.output_tokens",
            "gen_ai.client.inference.usage.cache_read.input_tokens", "gen_ai.client.inference.duration",
            "gw.requests", "gw.cost.usd"} <= set(metrics)
    for name in ("gen_ai.client.inference.usage.input_tokens", "gen_ai.client.inference.usage.output_tokens"):
        (dp,) = metrics[name].data.data_points
        assert dp.value > 0 and dp.attributes["gen_ai.token.modality"] == "text"
    assert "gen_ai.client.token.usage" not in metrics and "gen_ai.client.operation.duration" not in metrics
    # task/run ids must never leak into metric attributes (cardinality)
    for m in metrics.values():
        for dp in m.data.data_points:
            assert not {"gw.task.id", "gen_ai.conversation.id"} & set(dp.attributes)


class _Failing:
    name = "failing"

    def __init__(self, etype):
        self.etype = etype

    async def chat(self, req):
        raise ProviderError("boom", retryable=True, error_type=self.etype)


@pytest.mark.parametrize("etype,status", [("rate_limit", 429), ("timeout", 504), ("server_error", 502)])
def test_provider_errors_map_to_http_and_mark_spans(cfg, telemetry, span_exporter, metric_reader, etype, status):
    app = create_app(cfg, telemetry, providers={"small": _Failing(etype), "frontier": _Failing(etype)})
    r = TestClient(app).post("/v1/chat/completions", json=BODY)
    assert r.status_code == status
    assert r.json()["detail"]["error_type"] == etype
    chat = next(s for s in span_exporter.get_finished_spans() if s.name.startswith("chat "))
    assert chat.attributes["error.type"] == etype and not chat.status.is_ok
    data = metric_reader.get_metrics_data()
    metrics = {m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}
    assert any(dp.attributes.get("error.type") == etype for dp in metrics["gen_ai.client.inference.duration"].data.data_points)


class _NoUsage:
    name = "nousage"

    async def chat(self, req):
        return ChatResult(content="x", model="m", input_tokens=0, output_tokens=0, usage_reported=False)


def test_unreported_usage_is_flagged_not_silently_free(cfg, telemetry):
    app = create_app(cfg, telemetry, providers={"small": _NoUsage(), "frontier": _NoUsage()})
    d = TestClient(app).post("/v1/chat/completions", json=BODY).json()
    assert d["gw"]["usage_reported"] is False


def test_unsupported_parameter_maps_to_400(cfg, telemetry):
    app = create_app(cfg, telemetry, providers={"small": _Failing("unsupported_parameter"),
                                                "frontier": _Failing("unsupported_parameter")})
    assert TestClient(app).post("/v1/chat/completions", json=BODY).status_code == 400


class _CachedTruncated:
    name = "ct"

    async def chat(self, req):
        return ChatResult(content="", model="m", input_tokens=1000, output_tokens=10,
                          cached_input_tokens=800, truncated=True)


def test_cache_and_truncation_surface_in_response_and_span(cfg, telemetry, span_exporter):
    cfg.tiers["frontier"].price_in_cached_per_mtok = 0.3  # frontier mock input price is 3.0
    app = create_app(cfg, telemetry, providers={"small": _CachedTruncated(), "frontier": _CachedTruncated()})
    gw = TestClient(app).post("/v1/chat/completions", json=BODY).json()["gw"]
    assert gw["cached_input_tokens"] == 800 and gw["truncated"] is True
    expected = (200 * 3.0 + 800 * 0.3 + 10 * 15.0) / 1_000_000
    assert gw["cost_usd"] == pytest.approx(expected)
    chat = next(s for s in span_exporter.get_finished_spans() if s.name.startswith("chat "))
    assert chat.attributes["gw.truncated"] is True and chat.attributes["gw.usage.cached_input_tokens"] == 800


def test_stopping_the_app_flushes_its_own_telemetry_only(cfg, telemetry, monkeypatch):
    from gateway.api import app as app_module

    shut = []
    monkeypatch.setattr(telemetry, "shutdown", lambda: shut.append("given"))
    with TestClient(create_app(cfg, telemetry)):
        pass
    assert shut == []  # a caller's telemetry is the caller's to stop

    class Own(type(telemetry)):
        def shutdown(self):
            shut.append("own")

    monkeypatch.setattr(app_module, "Telemetry", lambda: Own(from_env=False))
    with TestClient(create_app(cfg)):
        pass
    assert shut == ["own"]

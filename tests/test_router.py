import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from evals.runner.report import cost_per_completed_task, render_markdown, router_regret
from gateway.api.app import create_app
from gateway.config import GatewayConfig, RouterConfig
from gateway.providers import ChatResult, ProviderError
from gateway.router import RouteContext, policy_for_mode, verify

ROUTED = {"x-gw-route": "routed"}
JSON_FORMAT = {"type": "json_schema", "json_schema": {"name": "a", "schema": {"required": ["total"]}}}


def _decide(text, **cfg):
    ctx = RouteContext(tenant="t", run_id="r", messages=[{"role": "system", "content": "calculate 1 2 3"},
                                                         {"role": "user", "content": text}])
    return policy_for_mode("routed", RouterConfig(**cfg)).decide(ctx)


def test_heuristic_decisions():
    simple = _decide("Classify this review: the router works.")
    assert (simple.tier, simple.reason, simple.escalate_to) == ("small", "heuristic:simple", "frontier")
    assert _decide("How many apples are left?").reason == "heuristic:calculation"
    heavy = _decide("rows: " + " ".join(str(i) for i in range(20)))
    assert (heavy.tier, heavy.reason, heavy.escalate_to) == ("frontier", "heuristic:data_heavy", None)
    assert _decide("rows: 1 2 3", max_numbers=3).tier == "frontier"


def _result(content, **kw):
    return ChatResult(content=content, model="m", input_tokens=100, output_tokens=10, **kw)


@pytest.mark.parametrize("content,fmt,expected", [
    ("fine", None, None),
    ("  ", None, "empty"),
    ('{"total": 1}', JSON_FORMAT, None),
    ('```json\n{"total": 1}\n```', JSON_FORMAT, None),
    ("the total is 1", JSON_FORMAT, "invalid_json"),
    ("[1]", JSON_FORMAT, "invalid_json"),
    ('{"sum": 1}', JSON_FORMAT, "missing_keys"),
    ('{"sum": 1}', {"type": "json_object"}, None),
])
def test_verify(content, fmt, expected):
    assert verify(_result(content), fmt) == expected


def test_verify_truncated():
    assert verify(_result("partial", truncated=True), None) == "truncated"


class _Fixed:
    name = "fixed"

    def __init__(self, content=None, error=None):
        self.content, self.error, self.calls = content, error, 0

    async def chat(self, req):
        self.calls += 1
        if self.error:
            raise ProviderError("boom", error_type=self.error)
        return _result(self.content)


def _post(cfg, telemetry, small, frontier, prompt="Extract the total."):
    app = create_app(cfg, telemetry, providers={"small": small, "frontier": frontier})
    return TestClient(app).post("/v1/chat/completions", headers=ROUTED, json={
        "messages": [{"role": "user", "content": prompt}], "response_format": JSON_FORMAT})


def _metric(reader, name):
    data = reader.get_metrics_data()
    return [dp for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics
            if m.name == name for dp in m.data.data_points]


def test_bad_small_answer_escalates_and_bills_both_calls(cfg, telemetry, span_exporter, metric_reader):
    small, frontier = _Fixed("no json here"), _Fixed('{"total": 5}')
    d = _post(cfg, telemetry, small, frontier).json()
    assert d["choices"][0]["message"]["content"] == '{"total": 5}'
    gw = d["gw"]
    assert gw["attempts"] == ["small", "frontier"] and gw["tier"] == "frontier"
    assert gw["escalation_reason"] == "invalid_json"
    expected = (100 * 0.15 + 10 * 0.60 + 100 * 3.0 + 10 * 15.0) / 1_000_000
    assert gw["cost_usd"] == pytest.approx(expected) and d["usage"]["total_tokens"] == 220

    names = [s.name for s in sorted(span_exporter.get_finished_spans(), key=lambda s: s.start_time)]
    assert names == ["gateway.request", "route.decide", "chat mock-small", "verify", "chat mock-frontier"]
    # one client request, two provider calls
    assert sum(dp.value for dp in _metric(metric_reader, "gw.requests")) == 1
    assert sum(dp.count for dp in _metric(metric_reader, "gen_ai.client.operation.duration")) == 2
    assert sum(dp.value for dp in _metric(metric_reader, "gw.escalations")) == 1


def test_good_small_answer_and_hard_prompt_make_one_call(cfg, telemetry):
    small, frontier = _Fixed('{"total": 5}'), _Fixed('{"total": 5}')
    assert _post(cfg, telemetry, small, frontier).json()["gw"]["attempts"] == ["small"]
    assert _post(cfg, telemetry, small, frontier, "Calculate the total.").json()["gw"]["attempts"] == ["frontier"]
    assert (small.calls, frontier.calls) == (1, 1)


def test_error_during_escalation_is_reported(cfg, telemetry, metric_reader):
    r = _post(cfg, telemetry, _Fixed("bad"), _Fixed(error="rate_limit"))
    assert r.status_code == 429 and r.json()["detail"]["tier"] == "frontier"
    points = _metric(metric_reader, "gw.requests")
    assert [(dp.attributes["gw.outcome"], dp.value) for dp in points] == [("error", 1)]


def test_route_to_unconfigured_tier_is_400(cfg, telemetry):
    del cfg.tiers["small_thinking"]
    r = TestClient(create_app(cfg, telemetry)).post(
        "/v1/chat/completions", headers={"x-gw-route": "small_thinking_only"},
        json={"messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 400 and "small_thinking" in r.json()["detail"]


def test_router_config_is_validated(cfg):
    with pytest.raises(ValidationError, match="not configured"):
        GatewayConfig(tiers=cfg.tiers, router={"strong_tier": "nope"})
    with pytest.raises(ValidationError, match="bad calculation pattern"):
        RouterConfig(calculation_patterns=["("])


def test_failure_cost_reverses_the_ranking():
    def s(label, success, cost):
        return {"label": label, "n_tasks": 1, "k": 1, "success_rate": {"mean": success, "ci95": [0, 1]},
                "cost_usd": {"per_rollout": cost, "per_success": cost / success}, "latency_ms": {"p50": 1, "p95": 1},
                "schema_valid_rate": 1, "error_rate": 0}
    cheap, good = s("cheap", 0.5, 0.001), s("good", 1.0, 0.003)
    assert cost_per_completed_task(cheap, 0) < cost_per_completed_task(good, 0)
    assert cost_per_completed_task(cheap, 0.01) == pytest.approx(0.006)
    table = render_markdown([cheap, good], failure_cost=0.01).split("Cost per completed task")[1]
    assert table.index("| good") < table.index("| cheap")


def test_router_regret(tmp_path):
    def write(name, rows):
        p = tmp_path / f"{name}.rollouts.jsonl"
        p.write_text("\n".join(json.dumps({"task_id": t, "correct": c, "cost_usd": usd}) for t, c, usd in rows))
        return p
    small = write("small", [("easy", True, 1), ("hard", False, 1)])
    big = write("big", [("easy", True, 4), ("hard", True, 4)])
    routed = write("routed", [("easy", True, 4), ("hard", True, 4)])
    r = router_regret([small, big], routed, failure_cost=10)
    assert r["controls"] == {"small": 6, "big": 4} and r["best_control"] == "big"
    assert r["oracle"] == 2.5 and r["regret"] == 1.5 and r["saving_vs_best_control"] == 0
    assert r["worst_tasks"][0] == "easy"
    with pytest.raises(ValueError, match="different tasks"):
        router_regret([write("other", [("x", True, 1)])], routed, failure_cost=0)

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.api.app import create_app
from gateway.config import PeakConfig, TenantConfig, TierConfig
from gateway.control import BudgetLedger, Store, seconds_to_utc_midnight
from gateway.cost import compute_cost_usd, is_peak
from gateway.providers import ChatResult, ProviderError

ADMIN = {"authorization": "Bearer s3cret"}
SIMPLE, HARD = "hello", "calculate it"


class _Ok:
    name = "ok"

    def __init__(self, error=None):
        self.calls, self.error = 0, error

    async def chat(self, req):
        self.calls += 1
        if self.error:
            raise ProviderError("x", error_type=self.error)
        return ChatResult(content="fine", model=req.model, input_tokens=1_000_000, output_tokens=0)


@pytest.fixture
def gw(cfg, telemetry, tmp_path, monkeypatch):
    """One call costs $0.15 on small and $3 on frontier. Each tier has its own provider."""
    monkeypatch.setenv("GW_ADMIN_TOKEN", "s3cret")
    cfg.tiers["small"].provider_name, cfg.tiers["small"].fallback = "prov-a", "frontier"
    cfg.tiers["frontier"].provider_name, cfg.tiers["frontier"].fallback = "prov-b", "small"
    cfg.state_path = str(tmp_path / "state" / "gw.sqlite3")
    cfg.tenants = {"default": TenantConfig(), "acme": TenantConfig(daily_budget_usd=3.2, degrade_at=0.5)}

    class Gateway:
        def __init__(self):
            self.small, self.frontier, self.cfg = _Ok(), _Ok(), cfg
            self.start()

        def start(self):
            self.client = TestClient(create_app(cfg, telemetry, providers={
                "small": self.small, "small_thinking": _Ok(), "frontier": self.frontier}))

        def ask(self, text=SIMPLE, route="routed", tenant="acme"):
            return self.client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": text}]},
                                    headers={"x-gw-route": route, "x-gw-tenant": tenant})

        def switch(self, **change):
            return self.client.patch("/admin/switches", json=change, headers=ADMIN)

        def status(self):
            return self.client.get("/admin/status", headers=ADMIN).json()
    return Gateway()


def _points(reader, name):
    data = reader.get_metrics_data()
    return [(dict(dp.attributes), dp.value) for rm in data.resource_metrics for sm in rm.scope_metrics
            for m in sm.metrics if m.name == name for dp in m.data.data_points]


# --- budgets ---

def test_budget_degrades_then_refuses(gw):
    assert gw.ask(HARD).json()["gw"]["tier"] == "frontier"  # $3.00 of $3.20
    d = gw.ask(HARD).json()["gw"]
    assert (d["tier"], d["route_reason"]) == ("small", "budget:degraded")  # $3.15
    assert gw.ask().status_code == 200  # $3.30: the call that crosses the line still completes
    r = gw.ask()
    assert r.status_code == 429 and r.json()["detail"]["error_type"] == "budget_exceeded"
    assert 0 < int(r.headers["retry-after"]) <= 86400
    assert gw.status()["budgets"]["acme"] == {"spent_usd": pytest.approx(3.3), "limit_usd": 3.2,
                                              "status": "exhausted"}
    assert gw.ask(tenant="default").status_code == 200  # other tenants are unaffected


def test_degraded_budget_leaves_fixed_routes_alone(gw):
    gw.ask(HARD)
    assert gw.ask(route="frontier_only").json()["gw"]["tier"] == "frontier"


def test_spend_survives_a_restart(gw):
    gw.ask(HARD)
    gw.start()
    assert gw.status()["budgets"]["acme"]["spent_usd"] == pytest.approx(3.0)


def test_cost_of_a_call_is_charged_even_if_the_request_then_fails(gw):
    gw.frontier.error = "server_error"
    gw.cfg.tiers["frontier"].fallback = None
    r = gw.client.post("/v1/chat/completions", headers={"x-gw-route": "routed", "x-gw-tenant": "acme"}, json={
        "messages": [{"role": "user", "content": SIMPLE}], "response_format": {"type": "json_object"}})
    assert r.status_code == 502 and gw.status()["budgets"]["acme"]["spent_usd"] == pytest.approx(0.15)


def test_budget_resets_at_utc_midnight():
    clock = [datetime(2026, 12, 16, 23, 59, tzinfo=timezone.utc)]
    ledger = BudgetLedger({"a": TenantConfig(daily_budget_usd=1)}, Store(), now=lambda: clock[0])
    ledger.charge("a", 1)
    assert ledger.status("a") == "exhausted" and seconds_to_utc_midnight(clock[0]) == 60
    clock[0] += timedelta(minutes=1)
    assert ledger.status("a") == "ok" and ledger.spent("a") == 0


def test_unwritable_store_does_not_lose_the_answer(gw, monkeypatch):
    import sqlite3

    def fail(*args):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(Store, "add_spend", fail)
    assert gw.ask().status_code == 200


def test_unknown_tenant_is_refused_when_tenants_are_listed(gw):
    r = gw.ask(tenant="stranger")
    assert r.status_code == 403 and r.json()["detail"]["error_type"] == "unknown_tenant"
    assert gw.small.calls == 0


# --- kill switches ---

def test_stop_all_survives_a_restart_and_can_be_lifted(gw):
    assert gw.switch(stop_all=True).json()["stop_all"] is True
    gw.start()
    assert gw.ask().status_code == 503 and gw.small.calls == 0
    gw.switch(stop_all=False)
    assert gw.ask().status_code == 200


def test_force_tier_redirects_routed_only(gw):
    gw.switch(force_tier="small")
    d = gw.ask(HARD).json()["gw"]
    assert (d["tier"], d["route_reason"]) == ("small", "switch:force_tier")
    assert gw.ask(route="frontier_only").json()["gw"]["tier"] == "frontier"
    gw.switch(force_tier=None)
    assert gw.ask(HARD, tenant="default").json()["gw"]["tier"] == "frontier"


def test_disabled_provider_is_never_called(gw):
    gw.switch(disabled_providers=["prov-b"])
    d = gw.ask(HARD).json()["gw"]
    assert (d["tier"], d["failover_reason"]) == ("small", "provider_disabled")
    r = gw.ask(route="frontier_only")
    assert r.status_code == 503 and r.json()["detail"]["error_type"] == "provider_disabled"
    assert gw.frontier.calls == 0


def test_blocked_tenant(gw):
    gw.switch(blocked_tenants=["acme"])
    assert gw.ask().json()["detail"]["error_type"] == "tenant_blocked"
    assert gw.ask(tenant="default").status_code == 200


def test_changing_one_switch_keeps_the_others(gw):
    gw.switch(force_tier="small")
    assert gw.switch(blocked_tenants=["acme"]).json()["force_tier"] == "small"


@pytest.mark.parametrize("change,status", [
    ({"disabled_providers": ["typo"]}, 400), ({"force_tier": "typo"}, 400), ({"blocked_tenants": ["typo"]}, 400),
    ({"stop_all": None}, 400), ({"stop_al": True}, 422)])
def test_bad_switch_is_an_error_not_a_silent_no_op(gw, change, status):
    assert gw.switch(**change).status_code == status
    assert gw.status()["switches"] == {"stop_all": False, "force_tier": None, "disabled_providers": [],
                                       "blocked_tenants": [], "cache_off": False}


def test_admin_needs_the_token(gw, monkeypatch):
    assert gw.client.get("/admin/status").status_code == 401
    bad = {"authorization": "Bearer wrong"}
    assert gw.client.patch("/admin/switches", json={"stop_all": True}, headers=bad).status_code == 401
    monkeypatch.delenv("GW_ADMIN_TOKEN")
    assert gw.client.get("/admin/status", headers={"authorization": "Bearer "}).status_code == 403
    assert gw.ask().status_code == 200


# --- metrics ---

def test_request_counters_start_at_zero_and_count_refusals(gw, metric_reader):
    points = _points(metric_reader, "gw.requests")
    assert points and all(v == 0 for _, v in points)
    assert any(a["gw.tenant"] == "acme" and a["gw.outcome"] == "error" for a, _ in points)
    before = len(points)
    gw.ask()
    gw.switch(stop_all=True)
    gw.ask()
    points = _points(metric_reader, "gw.requests")
    assert len(points) == before  # every series a request produced already existed
    assert sorted(a["gw.outcome"] for a, v in points if v) == ["ok", "refused"]
    assert {a["gw.switch"]: v for a, v in _points(metric_reader, "gw.switch.active")}["stop_all"] == 1
    assert {a["gw.tenant"]: v for a, v in _points(metric_reader, "gw.budget.spent.usd")}["acme"] == pytest.approx(0.15)
    assert [(a["gw.tenant"], v) for a, v in _points(metric_reader, "gw.budget.limit.usd")] == [("acme", 3.2)]


def test_cost_savings_and_escalation_counters_start_at_zero(gw, metric_reader):
    cost = _points(metric_reader, "gw.cost.usd")
    assert cost and all(v == 0 for _, v in cost)
    assert {(a["gw.tenant"], a["gw.tier"]) for a, _ in cost} >= {("acme", "small"), ("acme", "frontier")}
    assert sorted(a["gw.tenant"] for a, v in _points(metric_reader, "gw.cache.saved.usd")) == ["acme", "default"]
    escalations = _points(metric_reader, "gw.escalations")
    assert {a["gw.verify.result"] for a, _ in escalations} == {"truncated", "empty", "invalid_json", "missing_keys"}
    before = len(cost)
    gw.ask()
    cost = _points(metric_reader, "gw.cost.usd")
    assert len(cost) == before and sum(v for _, v in cost) > 0  # the first charge landed on a zeroed series


# --- peak pricing ---

PEAK = PeakConfig(multiplier=2, hours_utc=["01:00-04:00", "06:00-10:00"], holidays=[date(2026, 10, 1)])
TIER = TierConfig(provider="mock", model="m", price_in_per_mtok=0.15, price_out_per_mtok=0.6,
                  price_in_cached_per_mtok=0.003, peak=PEAK)


@pytest.mark.parametrize("when,peak", [
    ("2026-12-16T00:59", False), ("2026-12-16T01:00", True), ("2026-12-16T03:59", True),
    ("2026-12-16T04:00", False), ("2026-12-16T09:59", True), ("2026-12-16T10:00", False),
    ("2026-12-19T02:00", False),  # Saturday
    ("2026-10-01T02:00", False),  # listed holiday, a Thursday
])
def test_peak_windows(when, peak):
    at = datetime.fromisoformat(when).replace(tzinfo=timezone.utc)
    assert is_peak(TIER, at) is peak
    cost = compute_cost_usd(TIER, 1_000_000, 1_000_000, 500_000, at=at)
    assert cost == pytest.approx((0.075 + 0.0015 + 0.6) * (2 if peak else 1))


@pytest.mark.parametrize("window", ["1:00-4:00", "04:00-01:00", "23:00-25:00", "nonsense"])
def test_bad_peak_window_is_rejected(window):
    with pytest.raises(ValidationError, match="bad peak window"):
        PeakConfig(multiplier=2, hours_utc=[window])

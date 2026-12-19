"""The chaos upstream speaks OpenAI well enough for the gateway's adapter, and its faults are exact."""
import asyncio
import time

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from chaos import run, upstream
from gateway.config import TierConfig
from gateway.providers import ChatRequest, ChatResult, ProviderError
from gateway.providers.openai_compat import OpenAICompatProvider

REQ = ChatRequest(messages=[{"role": "user", "content": "one two three"}], model="chaos-model")


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(upstream, "state", upstream.State())


def _provider() -> OpenAICompatProvider:
    cfg = TierConfig(provider="openai_compat", model="chaos-model", base_url="http://up/v1",
                     price_in_per_mtok=1, price_out_per_mtok=1)
    return OpenAICompatProvider(cfg, None, httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream.app)))


def _set(**fault):
    return TestClient(upstream.app).put("/chaos", json=fault)


async def _drain(p) -> tuple[list, ChatResult]:
    chunks = [c async for c in p.stream(REQ)]
    return chunks[:-1], chunks[-1]


def test_adapter_reads_plain_and_streamed_answers():
    p = _provider()
    result = asyncio.run(p.chat(REQ))
    assert result.content == upstream.ANSWER and result.usage_reported and result.input_tokens == 3
    chunks, final = asyncio.run(_drain(p))
    assert "".join(c.text for c in chunks) == upstream.ANSWER and final.output_tokens == len(upstream.ANSWER.split())


@pytest.mark.parametrize("status,error_type", [(500, "server_error"), (503, "server_error"), (429, "rate_limit")])
def test_injected_errors_map_to_provider_faults(status, error_type):
    _set(mode="error", rate=1, status=status)
    with pytest.raises(ProviderError) as ei:
        asyncio.run(_provider().chat(REQ))
    assert ei.value.error_type == error_type and ei.value.retryable


def test_rate_is_exact_over_a_few_calls():
    _set(mode="error", rate=0.6)
    p = _provider()
    outcomes = []
    for _ in range(10):
        try:
            asyncio.run(p.chat(REQ))
            outcomes.append("ok")
        except ProviderError:
            outcomes.append("err")
    assert outcomes.count("err") == 6
    state = TestClient(upstream.app).get("/chaos").json()
    assert (state["calls"], state["faulted"]) == (10, 6)


def test_latency_delays_the_first_chunk():
    _set(mode="latency", rate=1, delay_s=0.3)
    t0 = time.perf_counter()
    chunks, _ = asyncio.run(_drain(_provider()))
    assert time.perf_counter() - t0 >= 0.3 and chunks


def test_ok_clears_the_fault_and_unknown_fields_are_refused():
    assert _set(mode="error", rate=1).status_code == 200
    assert _set(mode="ok").status_code == 200
    assert asyncio.run(_provider().chat(REQ)).content == upstream.ANSWER
    assert _set(mode="error", rat=1).status_code == 422


def test_experiments_name_real_alerts():
    rules = [r for p in (run.ROOT / "slo" / "rules").glob("*.yml")
             for g in yaml.safe_load(p.read_text())["groups"] for r in g["rules"] if "alert" in r]
    real = {(r["alert"], r["labels"].get("severity")) for r in rules}
    for name, exp in run.EXPERIMENTS.items():
        for key in exp.expect:
            assert key in real, (name, key)
        for alert in exp.silent:
            assert alert in {a for a, _ in real}, (name, alert)
        upstream.Fault(**exp.fault)  # a fault the upstream accepts


def test_chaos_config_points_the_small_tier_at_the_upstream():
    cfg = yaml.safe_load((run.ROOT / "config" / "gateway.chaos.yaml").read_text())
    assert cfg["tiers"]["small"]["base_url"] == run.UPSTREAM + "/v1"
    assert cfg["tiers"]["small"]["fallback"] == "frontier"


def test_a_long_gap_between_polls_marks_the_run_unreliable():
    r = run.Run("provider-errors", run.EXPERIMENTS["provider-errors"], "http://prom", "http://grafana")
    r.tick()
    assert r.paused_s == 0
    r._last_tick -= 600  # a 10 s wait that took 10 minutes: the laptop slept
    r.tick()
    assert r.paused_s >= 600 and "asleep" in r.events[-1]["text"]


def test_a_port_in_use_stops_the_run_before_anything_starts():
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(SystemExit, match=f"port {port} is already in use"):
            run.ensure_free(port)
    run.ensure_free(port)  # free again: no exit


def test_random_faults_hit_the_rate_without_a_pattern():
    st = upstream.State()
    st.set(upstream.Fault(mode="error", rate=0.6, random=True))
    hits = [st.hit() for _ in range(5000)]
    assert 0.56 < sum(hits) / 5000 < 0.64 and st.faulted == sum(hits)
    # Three in a row (a request failing all its tries) must happen about 0.6 ** 3 of the time; evenly spaced never.
    assert 0.17 < sum(all(hits[i:i + 3]) for i in range(0, 4998, 3)) / 1666 < 0.26

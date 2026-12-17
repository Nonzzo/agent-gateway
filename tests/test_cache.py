"""Answer cache: guard, skip rules, store, and the gateway around it. No embedding server needed."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from gateway.api.app import create_app
from gateway.cache import AnswerCache, bypass_reason, mismatch, normalise, stricter
from gateway.config import CacheConfig, TenantConfig
from gateway.providers import ProviderError


@pytest.mark.parametrize("a,b,why", [
    ("Restart node 7.", "Restart node 8.", "anchors"),
    ("Refund order AB-12 for Kemi.", "Refund order AB-12 for Musa.", "anchors"),
    ("Ship from Kano to Abuja.", "Ship from Abuja to Kano.", "order"),
    ("Is the bridge open?", "Is the bridge not open?", "negation"),
    ("Is the water safe?", "Is the water unsafe?", "negation"),
    ("Show inbound traffic.", "Show outbound traffic.", "watched_word"),
    ("Rotate keys in staging.", "Rotate keys in production.", "watched_word"),
    ("Export the report as CSV.", "Export the report as JSON.", "anchors"),
    ("What is the weight in pounds?", "What is the weight in kilograms?", "watched_word"),
    ("How do I rotate an AWS access key?", "How do I rotate an AWS secret key?", "swapped_word"),
])
def test_guard_rejects_changed_specifics(a, b, why):
    assert mismatch(a, b) == why


@pytest.mark.parametrize("a,b", [
    ("How do I reset my password?", "How can I reset my password?"),
    ("why is my docker image so big", "Why is my Docker image so big?"),
    ("What does HTTP 404 mean?", "What is the meaning of HTTP 404?"),
    ("Explain ticket OPS-9 to me.", "Please explain ticket OPS-9."),
])
def test_guard_lets_rewordings_through(a, b):
    assert mismatch(a, b) is None


def test_normalise_and_stricter():
    assert normalise("  What's   UP? ") == normalise("what's up") == "what's up"
    assert stricter("semantic", None, "exact") == "exact"
    assert stricter("semantic", "off", None) == "off"


@pytest.mark.parametrize("text,why", [
    ("Delete the staging database.", "mutation"),
    ("please send the invoice to Bola", "mutation"),
    ("What is the weather in Lagos?", "time_sensitive"),
    ("Who is on call this week?", "time_sensitive"),
    ("What's the latest release?", "time_sensitive"),
    ("How do I delete a git branch?", None),
    ("What does HTTP 404 mean?", None),
])
def test_bypass_rules(text, why):
    assert bypass_reason(CacheConfig(), [{"role": "user", "content": text}], None) == why


def test_bypass_for_temperature_and_non_user_turns():
    cfg = CacheConfig()
    assert bypass_reason(cfg, [{"role": "user", "content": "Hi"}], 0.7) == "temperature"
    assert bypass_reason(cfg, [{"role": "user", "content": "Hi"}], 0) is None
    assert bypass_reason(cfg, [{"role": "assistant", "content": "Hi"}], None) == "not_user_turn"


class FakeEmbedder:
    """Vectors by keyword, so tests choose similarity directly."""
    def __init__(self, vectors: dict[str, list[float]] | None = None, fail: bool = False):
        self.vectors = vectors or {}
        self.fail = fail
        self.calls = 0

    async def embed(self, texts):
        self.calls += 1
        if self.fail:
            raise ProviderError("embedding server down", error_type="timeout")
        out = []
        for t in texts:
            v = next((vec for key, vec in self.vectors.items() if key in t.lower()), [0.0, 1.0])
            norm = sum(x * x for x in v) ** 0.5
            out.append([x / norm for x in v])
        return out


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _run(coro):
    return asyncio.run(coro)


def test_store_exact_semantic_guard_and_ttl():
    clock = Clock()
    emb = FakeEmbedder({"password": [1.0, 0.0], "node": [0.0, 1.0]})
    cache = AnswerCache(CacheConfig(ttl_s=60, threshold=0.9), emb, clock=clock)
    assert _run(cache.lookup("p", "How do I reset my password?", "semantic")).miss_reason == "empty"
    cache.put("p", "How do I reset my password?", [1.0, 0.0], {"content": "A"})
    cache.put("p", "Restart node 7.", [0.0, 1.0], {"content": "B"})

    hit = _run(cache.lookup("p", "how do I reset my password", "exact"))
    assert (hit.match, hit.entry.answer["content"]) == ("exact", "A")
    hit = _run(cache.lookup("p", "How can I reset my password?", "semantic"))
    assert (hit.match, hit.entry.answer["content"]) == ("semantic", "A")
    assert _run(cache.lookup("p", "How can I reset my password?", "exact")).entry is None

    rejected = _run(cache.lookup("p", "Restart node 8.", "semantic"))
    assert rejected.entry is None and rejected.miss_reason == "guard:anchors" and rejected.similarity == 1.0
    assert _run(cache.lookup("other", "How do I reset my password?", "semantic")).entry is None

    clock.t = 61
    assert _run(cache.lookup("p", "How do I reset my password?", "exact")).entry is None
    assert len(cache) == 0


def test_store_evicts_oldest_and_survives_embedding_failure():
    cache = AnswerCache(CacheConfig(max_entries=2), FakeEmbedder(fail=True))
    for q in ("one?", "two?", "three?"):
        cache.put("p", q, None, {"content": q})
    assert len(cache) == 2
    assert _run(cache.lookup("p", "one", "exact")).entry is None
    assert _run(cache.lookup("p", "three", "exact")).entry.answer["content"] == "three?"
    miss = _run(cache.lookup("p", "four?", "semantic"))
    assert miss.entry is None and miss.miss_reason == "embeddings_error"


@pytest.fixture
def cached(cfg, telemetry, monkeypatch):
    cfg.cache.enabled = True
    cfg.tenants = {"acme": TenantConfig(), "beta": TenantConfig(), "strict": TenantConfig(cache="exact")}
    monkeypatch.setenv("GW_ADMIN_TOKEN", "t")
    emb = FakeEmbedder({"password": [1.0, 0.0]})
    client = TestClient(create_app(cfg, telemetry, embedder=emb))

    def ask(text="How do I reset my password?", tenant="acme", **headers):
        return client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": text}]},
                           headers={"x-gw-tenant": tenant, "x-gw-route": "small_only", **headers})
    client.ask, client.emb = ask, emb
    return client


def test_second_ask_is_a_free_hit(cached, span_exporter):
    first = cached.ask().json()
    assert first["gw"]["cache"] == {"status": "miss", "reason": "empty", "similarity": None, "stored": True}
    assert first["gw"]["cost_usd"] > 0
    again = cached.ask("How can I reset my password").json()
    gw = again["gw"]
    assert again["choices"][0]["message"]["content"] == first["choices"][0]["message"]["content"]
    assert (gw["tier"], gw["cost_usd"], gw["cache"]["status"], gw["cache"]["reason"]) == ("cache", 0.0, "hit", "semantic")
    assert gw["cache"]["saved_usd"] == first["gw"]["cost_usd"]
    assert gw["cache"]["answered_by"] == "small"
    assert any(s.name == "cache.lookup" and s.attributes["gw.cache.result"] == "hit"
               for s in span_exporter.get_finished_spans())


def test_partitions_keep_tenants_scopes_and_routes_apart(cached):
    cached.ask()
    assert cached.ask(tenant="beta").json()["gw"]["cache"]["status"] == "miss"
    assert cached.ask(**{"x-gw-tool-scope": "billing:read"}).json()["gw"]["cache"]["status"] == "miss"
    assert cached.ask(**{"x-gw-route": "frontier_only"}).json()["gw"]["cache"]["status"] == "miss"
    assert cached.ask().json()["gw"]["cache"]["status"] == "hit"


def test_strictness_can_only_tighten(cached):
    cached.ask(tenant="strict")
    assert cached.ask("how do i reset my password", tenant="strict").json()["gw"]["cache"]["reason"] == "exact"
    assert cached.ask("How can I reset my password?", tenant="strict").json()["gw"]["cache"] == {
        "status": "miss", "reason": "no_exact_match", "similarity": None, "stored": True}
    assert cached.ask(**{"x-gw-cache": "off"}).json()["gw"]["cache"] == {"status": "off"}
    assert cached.ask(**{"x-gw-cache": "loose"}).status_code == 400


def test_actions_and_time_sensitive_questions_skip_the_cache(cached):
    for text, why in [("Cancel my subscription.", "mutation"), ("What's the weather now?", "time_sensitive")]:
        cached.ask(text)
        assert cached.ask(text).json()["gw"]["cache"] == {"status": "bypass", "reason": why}


def test_kill_switch_and_admin_clear(cached):
    auth = {"authorization": "Bearer t"}
    cached.ask()
    assert cached.get("/admin/status", headers=auth).json()["cache"] == {"enabled": True, "entries": 1}
    assert cached.patch("/admin/switches", json={"cache_off": True}, headers=auth).status_code == 200
    assert cached.ask().json()["gw"]["cache"] == {"status": "off"}
    cached.patch("/admin/switches", json={"cache_off": False}, headers=auth)
    assert cached.delete("/admin/cache", headers=auth).json() == {"removed": 1}
    assert cached.ask().json()["gw"]["cache"]["status"] == "miss"


def test_unusable_answers_are_not_stored(cached):
    body = {"messages": [{"role": "user", "content": "Give me JSON about passwords."}],
            "response_format": {"type": "json_object"}}
    headers = {"x-gw-tenant": "acme", "x-gw-route": "small_only"}
    first = cached.post("/v1/chat/completions", json=body, headers=headers).json()
    assert "stored" not in first["gw"]["cache"]  # the mock's answer is not JSON
    assert cached.post("/v1/chat/completions", json=body, headers=headers).json()["gw"]["cache"]["status"] == "miss"


def test_cache_metrics(cached, metric_reader):
    cached.ask()
    cached.ask()
    points = {}
    for rm in metric_reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for dp in m.data.data_points:
                    points[(m.name, tuple(sorted(dp.attributes.items())))] = getattr(dp, "value", None)
    hits = points[("gw.cache.lookups", (("gw.cache.reason", "exact"), ("gw.cache.result", "hit"),
                                        ("gw.tenant", "acme")))]
    assert hits == 1
    assert points[("gw.cache.saved.usd", (("gw.tenant", "acme"),))] > 0


def test_cache_off_by_default(client):
    r = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["gw"]["cache"] == {"status": "off"}

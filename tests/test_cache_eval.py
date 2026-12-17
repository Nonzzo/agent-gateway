import asyncio
import json

import httpx
import pytest

from evals.cache.measure import curve, load_pairs, score
from gateway.cache.embeddings import Embedder, similarity
from gateway.providers import ProviderError


def _embedder(handler):
    return Embedder("http://e/v1/", "m", "key", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_red_team_set_is_balanced_and_has_no_repeats():
    pairs = load_pairs()
    assert sum(p["label"] == "different" for p in pairs) == 80 and sum(p["label"] == "same" for p in pairs) == 48
    assert all(p["a"] != p["b"] for p in pairs)
    assert len({frozenset((p["a"], p["b"])) for p in pairs}) == len(pairs)
    assert len(load_pairs("dev")) == len(load_pairs("holdout")) == 64


def test_embedder_orders_and_normalises():
    def handler(request):
        assert str(request.url) == "http://e/v1/embeddings" and request.headers["authorization"] == "Bearer key"
        assert json.loads(request.content) == {"model": "m", "input": ["a", "b"]}
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [0, 5]}, {"index": 0, "embedding": [3, 4]}]})
    a, b = asyncio.run(_embedder(handler).embed(["a", "b"]))
    assert a == [0.6, 0.8] and b == [0, 1] and similarity(a, b) == pytest.approx(0.8)


@pytest.mark.parametrize("response,etype", [
    (httpx.Response(500, text="down"), "server_error"),
    (httpx.Response(200, json={"data": []}), "bad_response"),
    (httpx.Response(200, json={"data": [{"index": 0, "embedding": [0, 0]}]}), "bad_response"),
])
def test_embedder_failures_are_provider_errors(response, etype):
    with pytest.raises(ProviderError) as ei:
        asyncio.run(_embedder(lambda r: response).embed(["a"]))
    assert ei.value.error_type == etype


def test_curve():
    vectors = {"x": [1, 0], "X": [1, 0], "x y": [0.6, 0.8], "z": [0, 1], "x 2": [1, 0]}

    class Fake:
        async def embed(self, texts):
            return [vectors[t] for t in texts]
    pairs = [{"label": "same", "a": "x", "b": "X"}, {"label": "different", "a": "x", "b": "x y"},
             {"label": "different", "a": "x", "b": "z"}, {"label": "different", "a": "x", "b": "x 2"}]
    low, high = curve(asyncio.run(score(pairs, Fake())), [0.5, 0.9])
    # "x 2" scores 1.0 but has a number "x" lacks, so only the guard stops it
    assert low == {"threshold": 0.5, "false_hit_rate": 2 / 3, "hit_rate": 1.0,
                   "guarded_false_hit_rate": 1 / 3, "guarded_hit_rate": 1.0}
    assert high["false_hit_rate"] == 1 / 3 and high["guarded_false_hit_rate"] == 0 and high["guarded_hit_rate"] == 1


def test_shadow_calibration_flags():
    from evals.cache.shadow_calibrate import flagged
    assert not flagged({"how": "identical", "similarity": 1.0}, 0.9)
    assert flagged({"how": "json", "similarity": None, "answer_a": "{}", "answer_b": '{"a": 1}'}, 0.9)
    assert flagged({"how": "different", "similarity": 0.8}, 0.9)
    assert not flagged({"how": "similar", "similarity": 0.95}, 0.9)

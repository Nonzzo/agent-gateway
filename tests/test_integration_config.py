"""Cross-check the recommended DeepSeek + Anthropic config end to end through the gateway, with
both providers' HTTP faked from documented response shapes. Verifies what goes on the wire and
that cost matches a hand calculation."""
import json

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from gateway.api.app import create_app
from gateway.config import GatewayConfig
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.openai_compat import OpenAICompatProvider

CFG = yaml.safe_load("""
default_route: frontier_only
tiers:
  small:
    provider: openai_compat
    model: deepseek-flash
    base_url: https://api.deepseek.com
    api_key_env: DEEPSEEK_API_KEY
    price_in_per_mtok: 0.15
    price_out_per_mtok: 0.60
    price_in_cached_per_mtok: 0.003
    extra_body: {thinking: {type: disabled}}
  frontier:
    provider: anthropic
    model: claude-opus-5-5
    api_key_env: ANTHROPIC_API_KEY
    api_version: "2026-10-21"
    default_max_tokens: 8192
    price_in_per_mtok: 4.0
    price_out_per_mtok: 20.0
    price_in_cached_per_mtok: 0.20
    extra_body: {output_config: {effort: medium}}
""")


def test_recommended_config_end_to_end(telemetry):
    wire = {}

    def deepseek(request: httpx.Request):
        wire["ds_url"] = str(request.url)
        wire["ds_body"] = json.loads(request.content)
        wire["ds_auth"] = request.headers["authorization"]
        return httpx.Response(200, json={
            "model": "deepseek-flash", "choices": [{"message": {"content": "positive"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 2,
                      "prompt_cache_hit_tokens": 64, "prompt_cache_miss_tokens": 56}})

    def anthropic(request: httpx.Request):
        wire["an_url"] = str(request.url)
        wire["an_body"] = json.loads(request.content)
        wire["an_headers"] = request.headers
        return httpx.Response(200, json={
            "model": "claude-opus-5-5", "stop_reason": "end_turn",
            "content": [{"type": "thinking", "thinking": "...", "signature": "s"},
                        {"type": "text", "text": "positive"}],
            "usage": {"input_tokens": 120, "output_tokens": 300}})

    cfg = GatewayConfig.model_validate(CFG)
    providers = {
        "small": OpenAICompatProvider(cfg.tiers["small"], "ds-key",
                                      httpx.AsyncClient(transport=httpx.MockTransport(deepseek))),
        "frontier": AnthropicProvider(cfg.tiers["frontier"], "an-key",
                                      httpx.AsyncClient(transport=httpx.MockTransport(anthropic))),
    }
    client = TestClient(create_app(cfg, telemetry, providers))
    body = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}

    small = client.post("/v1/chat/completions", json=body, headers={"x-gw-route": "small_only"}).json()
    assert wire["ds_url"] == "https://api.deepseek.com/chat/completions"
    assert wire["ds_body"]["model"] == "deepseek-flash" and wire["ds_body"]["thinking"] == {"type": "disabled"}
    assert wire["ds_auth"] == "Bearer ds-key"
    assert small["gw"]["cost_usd"] == pytest.approx((56 * 0.15 + 64 * 0.003 + 2 * 0.60) / 1e6)

    big = client.post("/v1/chat/completions", json=body).json()
    assert wire["an_url"] == "https://api.anthropic.com/v1/messages"
    assert wire["an_headers"]["anthropic-version"] == "2026-10-21" and wire["an_headers"]["x-api-key"] == "an-key"
    assert wire["an_body"]["system"] == "s" and wire["an_body"]["messages"] == [{"role": "user", "content": "u"}]
    assert wire["an_body"]["output_config"] == {"effort": "medium"} and wire["an_body"]["max_tokens"] == 8192
    assert not {"temperature", "top_p", "top_k"} & set(wire["an_body"])
    assert big["choices"][0]["message"]["content"] == "positive"
    assert big["gw"]["cost_usd"] == pytest.approx((120 * 4.0 + 300 * 20.0) / 1e6)

    # temperature through the gateway to an Anthropic tier: clean 400, not a 502
    r = client.post("/v1/chat/completions", json={**body, "temperature": 0.5})
    assert r.status_code == 400 and r.json()["detail"]["error_type"] == "unsupported_parameter"

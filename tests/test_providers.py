import asyncio

import httpx
import pytest

from gateway.config import TierConfig
from gateway.providers import ChatRequest, ProviderError
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.openai_compat import OpenAICompatProvider


def _cfg(provider):
    return TierConfig(provider=provider, model="m", price_in_per_mtok=1, price_out_per_mtok=2)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _req():
    return ChatRequest(messages=[{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}],
                       model="m", max_tokens=5)


def test_openai_compat_parses_and_sends_auth():
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers["authorization"]
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"id": "x", "model": "m", "choices": [
            {"message": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}})

    p = OpenAICompatProvider(_cfg("openai_compat"), "k", _client(handler))
    res = asyncio.run(p.chat(_req()))
    assert (res.content, res.input_tokens, res.output_tokens, res.usage_reported) == ("hello", 7, 3, True)
    assert seen["auth"] == "Bearer k" and seen["url"].endswith("/chat/completions")


def test_openai_compat_flags_missing_usage():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    res = asyncio.run(OpenAICompatProvider(_cfg("openai_compat"), None, _client(handler)).chat(_req()))
    assert res.usage_reported is False


@pytest.mark.parametrize("status,etype,retryable", [(429, "rate_limit", True), (503, "server_error", True),
                                                    (529, "server_error", True), (400, "client_error", False)])
def test_status_mapping(status, etype, retryable):
    p = OpenAICompatProvider(_cfg("openai_compat"), "k", _client(lambda r: httpx.Response(status, text="no")))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.chat(_req()))
    assert ei.value.error_type == etype and ei.value.retryable is retryable


def test_timeout_mapping():
    def handler(request):
        raise httpx.ReadTimeout("slow")

    p = OpenAICompatProvider(_cfg("openai_compat"), "k", _client(handler))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.chat(_req()))
    assert ei.value.error_type == "timeout"


def test_anthropic_splits_system_and_parses():
    seen = {}

    def handler(request: httpx.Request):
        import json
        seen["body"] = json.loads(request.content)
        seen["headers"] = request.headers
        return httpx.Response(200, json={"id": "a", "model": "m", "stop_reason": "end_turn",
                                         "content": [{"type": "text", "text": "yo"}],
                                         "usage": {"input_tokens": 11, "output_tokens": 2}})

    res = asyncio.run(AnthropicProvider(_cfg("anthropic"), "k", _client(handler)).chat(_req()))
    assert seen["body"]["system"] == "be terse"
    assert all(m["role"] != "system" for m in seen["body"]["messages"])
    assert seen["headers"]["x-api-key"] == "k" and "anthropic-version" in seen["headers"]
    assert (res.content, res.input_tokens, res.output_tokens) == ("yo", 11, 2)


def test_extra_body_is_merged_and_reserved_keys_rejected():
    import json

    import pytest
    from pydantic import ValidationError

    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    cfg = TierConfig(provider="openai_compat", model="m", price_in_per_mtok=1, price_out_per_mtok=1,
                     extra_body={"thinking": {"type": "disabled"}})
    asyncio.run(OpenAICompatProvider(cfg, "k", _client(handler)).chat(_req()))
    assert seen["body"]["thinking"] == {"type": "disabled"} and seen["body"]["model"] == "m"
    with pytest.raises(ValidationError, match="may not override"):
        TierConfig(provider="openai_compat", model="m", price_in_per_mtok=1, price_out_per_mtok=1,
                   extra_body={"model": "evil"})


def _anthropic_cfg(**kw):
    return TierConfig(provider="anthropic", model="claude-opus-5-5", price_in_per_mtok=4,
                      price_out_per_mtok=20, **kw)


def test_anthropic_current_version_drops_thinking_blocks_and_normalises_usage():
    import json

    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        seen["version"] = request.headers["anthropic-version"]
        return httpx.Response(200, json={
            "id": "a", "model": "claude-opus-5-5", "stop_reason": "end_turn",
            "content": [{"type": "thinking", "thinking": "hmm", "signature": "x"}, {"type": "text", "text": "OK"}],
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 0,
                      "output_tokens": 40}})

    cfg = _anthropic_cfg(extra_body={"output_config": {"effort": "medium"}})
    res = asyncio.run(AnthropicProvider(cfg, "k", _client(handler)).chat(
        ChatRequest(messages=[{"role": "user", "content": "hi"}], model="claude-opus-5-5")))
    assert seen["version"] == "2026-10-21"
    assert seen["body"]["max_tokens"] == 8192 and "temperature" not in seen["body"]
    assert seen["body"]["output_config"] == {"effort": "medium"}
    assert res.content == "OK"  # thinking block excluded
    assert (res.input_tokens, res.cached_input_tokens, res.truncated) == (100, 90, False)


def test_anthropic_rejects_temperature_before_calling_api():
    calls = []
    p = AnthropicProvider(_anthropic_cfg(), "k", _client(lambda r: calls.append(r) or httpx.Response(200)))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}], model="m", temperature=0.2)))
    assert ei.value.error_type == "unsupported_parameter" and not calls


def test_anthropic_max_tokens_stop_is_flagged_truncated():
    def handler(request):
        return httpx.Response(200, json={"content": [], "stop_reason": "max_tokens",
                                         "usage": {"input_tokens": 5, "output_tokens": 8192}})

    res = asyncio.run(AnthropicProvider(_anthropic_cfg(), "k", _client(handler)).chat(_req()))
    assert res.truncated and res.content == ""


@pytest.mark.parametrize("usage,cached", [
    ({"prompt_tokens": 100, "completion_tokens": 5, "prompt_cache_hit_tokens": 64,
      "prompt_cache_miss_tokens": 36}, 64),                                              # DeepSeek
    ({"prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 50}}, 50),  # OpenAI
    ({"prompt_tokens": 100, "completion_tokens": 5}, 0),
])
def test_openai_compat_cache_fields_and_length_truncation(usage, cached):
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
                                         "usage": usage})

    res = asyncio.run(OpenAICompatProvider(_cfg("openai_compat"), "k", _client(handler)).chat(_req()))
    assert res.cached_input_tokens == cached and res.input_tokens == 100 and res.truncated

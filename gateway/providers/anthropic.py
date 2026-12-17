"""Adapter for the Anthropic Messages API (raw HTTP, no SDK).

Checked against the docs as of 2026-12-14:
- anthropic-version 2026-10-21 is current; it rejects temperature/top_p/top_k with a 400,
  even at default values, so the gateway refuses them up front with a clear error.
- Claude Opus 5.5 always thinks (effort controls how much; set it via extra_body
  output_config.effort). max_tokens covers thinking + answer, hence the larger default.
- Responses carry thinking blocks; only text blocks become the answer.
- usage.input_tokens excludes cache reads/writes; they are added back so input_tokens
  means "all prompt tokens" across providers.

Streaming, checked 2026-12-17: message_start carries the model and input usage; content_block_delta
carries text_delta (the answer) or thinking_delta (reasoning); message_delta carries stop_reason and
cumulative usage (sometimes none); message_stop ends it. ping events can come at any time, and an
`error` event (e.g. overloaded_error) can arrive after the 200.
"""
from __future__ import annotations

from typing import AsyncIterator

import httpx

from ..config import TierConfig
from .base import ChatRequest, ChatResult, Chunk, ProviderError
from .http_util import (bad_response, error_from_exception, error_from_response, error_from_stream, sse_events,
                        stream_cut)

DEFAULT_API_VERSION = "2026-10-21"
DEFAULT_MAX_TOKENS = 8192  # required by the API; on thinking models it is shared with thinking


class AnthropicProvider:
    def __init__(self, cfg: TierConfig, api_key: str | None, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = cfg.otel_provider_name
        self._api_key = api_key
        self._client = client or httpx.AsyncClient(timeout=cfg.timeout_s)
        self._base = (cfg.base_url or "https://api.anthropic.com").rstrip("/")
        self._version = cfg.api_version or DEFAULT_API_VERSION

    def _request(self, req: ChatRequest) -> tuple[dict, dict]:
        if req.temperature is not None and self._version >= "2026-10-21":
            raise ProviderError(
                f"temperature is rejected by Anthropic API version {self._version}; omit it",
                status=400, retryable=False, error_type="unsupported_parameter")
        system = "\n\n".join(str(m["content"]) for m in req.messages if m["role"] == "system")
        messages = [m for m in req.messages if m["role"] != "system"]
        body: dict = {"model": req.model,
                      "max_tokens": req.max_tokens or self.cfg.default_max_tokens or DEFAULT_MAX_TOKENS,
                      "messages": messages}
        if system:
            body["system"] = system
        if req.temperature is not None:  # only reachable when pinned to an older API version
            body["temperature"] = req.temperature
        body.update(self.cfg.extra_body)
        headers = {"x-api-key": self._api_key or "", "anthropic-version": self._version,
                   "content-type": "application/json"}
        return body, headers

    async def chat(self, req: ChatRequest) -> ChatResult:
        body, headers = self._request(req)
        try:
            r = await self._client.post(f"{self._base}/v1/messages", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise error_from_exception(exc) from exc
        if r.status_code >= 400:
            raise error_from_response(r)
        try:
            return self._parse(r.json(), req)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise bad_response(exc) from exc

    async def stream(self, req: ChatRequest) -> AsyncIterator[Chunk | ChatResult]:
        body, headers = self._request(req)
        body["stream"] = True
        message: dict = {"model": req.model, "usage": {}}
        parts: list[str] = []
        stopped = False
        try:
            async with self._client.stream("POST", f"{self._base}/v1/messages", json=body, headers=headers) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise error_from_response(r)
                async for event, data in sse_events(r):
                    if not isinstance(data, dict):
                        raise bad_response(ValueError(f"unexpected stream data {data!r:.100}"))
                    kind = data.get("type", event)
                    if kind == "error":
                        raise error_from_stream(data.get("error") or {})
                    if kind == "message_start":
                        message = data["message"]
                        message["usage"] = dict(message.get("usage") or {})
                    elif kind == "content_block_delta":
                        delta = data.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            parts.append(delta["text"])
                            yield Chunk(delta["text"])
                        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                            yield Chunk(delta["thinking"], reasoning=True)
                    elif kind == "message_delta":
                        message["stop_reason"] = (data.get("delta") or {}).get("stop_reason")
                        message["usage"].update(data.get("usage") or {})  # cumulative counts
                    elif kind == "message_stop":
                        stopped = True
                        break
        except httpx.HTTPError as exc:
            raise error_from_exception(exc) from exc
        if not stopped:
            raise stream_cut()
        message["content"] = [{"type": "text", "text": "".join(parts)}]
        try:
            yield self._parse(message, req)
        except (ValueError, KeyError, TypeError) as exc:
            raise bad_response(exc) from exc

    @staticmethod
    def _parse(data: dict, req: ChatRequest) -> ChatResult:
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage") or {}
        reported = "input_tokens" in usage and "output_tokens" in usage
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        # Cache writes bill above the base input rate; the gateway never sends cache_control,
        # so they should be 0. If they ever aren't, cost here is slightly understated.
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        stop = data.get("stop_reason")
        return ChatResult(
            content=text,
            model=data.get("model", req.model),
            input_tokens=int(usage.get("input_tokens", 0)) + cache_read + cache_write,
            output_tokens=int(usage.get("output_tokens", 0)),
            finish_reason=stop,
            raw_id=data.get("id"),
            usage_reported=reported,
            cached_input_tokens=cache_read,
            truncated=stop == "max_tokens",
        )

    async def aclose(self) -> None:
        await self._client.aclose()

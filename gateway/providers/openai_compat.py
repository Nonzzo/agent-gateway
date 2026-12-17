"""Adapter for OpenAI-style /chat/completions APIs (OpenAI, vLLM, Ollama, ...).

Streaming, checked against the DeepSeek docs 2026-12-17: chunks carry choices[].delta.content (and
delta.reasoning_content in thinking mode), the last chunk before `data: [DONE]` carries usage, and
stream_options.include_usage is accepted with stream: true. OpenAI instead sends usage in an extra chunk
with empty choices; both are handled.
"""
from __future__ import annotations

from typing import AsyncIterator

import httpx

from ..config import TierConfig
from .base import ChatRequest, ChatResult, Chunk
from .http_util import (bad_response, error_from_exception, error_from_response, error_from_stream, sse_events,
                        stream_cut)


class OpenAICompatProvider:
    def __init__(self, cfg: TierConfig, api_key: str | None, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = cfg.otel_provider_name
        self._api_key = api_key
        self._client = client or httpx.AsyncClient(timeout=cfg.timeout_s)
        self._base = (cfg.base_url or "https://api.openai.com/v1").rstrip("/")

    def _request(self, req: ChatRequest) -> tuple[dict, dict]:
        body: dict = {"model": req.model, "messages": req.messages}
        max_tokens = req.max_tokens if req.max_tokens is not None else self.cfg.default_max_tokens
        if max_tokens is not None:
            body[self.cfg.max_tokens_param] = max_tokens
        if req.temperature is not None:
            body["temperature"] = req.temperature
        body.update(self.cfg.extra_body)
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"
        return body, headers

    async def chat(self, req: ChatRequest) -> ChatResult:
        body, headers = self._request(req)
        try:
            r = await self._client.post(f"{self._base}/chat/completions", json=body, headers=headers)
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
        body.update(stream=True, stream_options={"include_usage": True})
        parts: list[str] = []
        usage: dict = {}
        model, raw_id, finish, done = req.model, None, None, False
        try:
            async with self._client.stream("POST", f"{self._base}/chat/completions", json=body,
                                           headers=headers) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise error_from_response(r)
                async for _, data in sse_events(r):
                    if data == "[DONE]":
                        done = True
                        break
                    if not isinstance(data, dict):
                        raise bad_response(ValueError(f"unexpected stream data {data!r:.100}"))
                    if "error" in data:
                        raise error_from_stream(data["error"] if isinstance(data["error"], dict) else {})
                    model, raw_id = data.get("model", model), data.get("id", raw_id)
                    usage = data.get("usage") or usage
                    for choice in data.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if reasoning := delta.get("reasoning_content"):
                            yield Chunk(reasoning, reasoning=True)
                        if text := delta.get("content"):
                            parts.append(text)
                            yield Chunk(text)
                        finish = choice.get("finish_reason") or finish
        except httpx.HTTPError as exc:
            raise error_from_exception(exc) from exc
        if not done and finish is None:
            raise stream_cut()
        yield self._parse({"id": raw_id, "model": model, "usage": usage,
                           "choices": [{"message": {"content": "".join(parts)}, "finish_reason": finish}]}, req)

    @staticmethod
    def _parse(data: dict, req: ChatRequest) -> ChatResult:
        choice = data["choices"][0]
        usage = data.get("usage") or {}
        reported = "prompt_tokens" in usage and "completion_tokens" in usage
        cached = usage.get("prompt_cache_hit_tokens")  # DeepSeek (automatic context caching)
        if cached is None:
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")  # OpenAI
        return ChatResult(
            content=choice["message"].get("content") or "",
            model=data.get("model", req.model),
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            finish_reason=choice.get("finish_reason"),
            raw_id=data.get("id"),
            usage_reported=reported,
            cached_input_tokens=int(cached or 0),
            truncated=choice.get("finish_reason") == "length",
        )

    async def aclose(self) -> None:
        await self._client.aclose()

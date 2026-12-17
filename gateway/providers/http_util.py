from __future__ import annotations

import json
from typing import AsyncIterator

import httpx

from .base import ProviderError


def _retry_after_s(headers) -> float | None:
    """Retry-After in seconds. The HTTP-date form is ignored."""
    try:
        return max(0.0, float(headers["retry-after"]))
    except (KeyError, ValueError):
        return None


def error_from_response(r: httpx.Response) -> ProviderError:
    err = error_from_status(r.status_code, r.text)
    err.retry_after_s = _retry_after_s(r.headers)
    return err


def bad_response(exc: Exception) -> ProviderError:
    """A 200 whose body isn't what the API documents, e.g. an HTML page from a proxy."""
    return ProviderError(f"unreadable provider response: {exc!r}", retryable=True, error_type="bad_response")


def error_from_status(status: int, body: str) -> ProviderError:
    snippet = body[:300]
    # Bad key or no credit. Retrying can't help, but another provider can. Anthropic reports an
    # empty balance as a plain 400, so that one is matched on its message.
    if status in (401, 402, 403) or (status == 400 and "credit balance is too low" in body):
        return ProviderError(f"provider account problem ({status}): {snippet}", status=status,
                             error_type="account_error")
    if status == 429:
        return ProviderError(f"rate limited: {snippet}", status=status, retryable=True, error_type="rate_limit")
    if status in (408, 504):
        return ProviderError(f"upstream timeout: {snippet}", status=status, retryable=True, error_type="timeout")
    if status >= 500:  # includes 529 (overloaded)
        return ProviderError(f"upstream error {status}: {snippet}", status=status, retryable=True,
                             error_type="server_error")
    return ProviderError(f"upstream rejected request ({status}): {snippet}", status=status, retryable=False,
                         error_type="client_error")


def error_from_exception(exc: Exception) -> ProviderError:
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError(f"timeout: {exc!r}", retryable=True, error_type="timeout")
    return ProviderError(f"transport error: {exc!r}", retryable=True, error_type="connection_error")


def stream_cut(detail: str = "the stream ended before the provider said it was done") -> ProviderError:
    return ProviderError(detail, retryable=True, error_type="connection_error")


async def sse_events(r: httpx.Response) -> AsyncIterator[tuple[str, dict | str]]:
    """(event, data) per server-sent event. data is parsed JSON, or the raw text (e.g. "[DONE]").
    Comment lines (": keep-alive") are skipped. Raises ProviderError for transport errors and bad JSON."""
    event, data = "message", []
    try:
        async for line in r.aiter_lines():
            if line == "":
                if data:
                    yield event, _decode("\n".join(data))
                event, data = "message", []
            elif line.startswith(":"):
                continue
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
        if data:
            yield event, _decode("\n".join(data))
    except httpx.HTTPError as exc:
        raise error_from_exception(exc) from exc


def _decode(text: str) -> dict | str:
    if text == "[DONE]":
        return text
    try:
        return json.loads(text)
    except ValueError as exc:
        raise bad_response(exc) from exc


# Error types an API may send inside a stream after a 200, with the status they would otherwise have.
STREAM_ERROR_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500, "timeout_error": 504,
                       "authentication_error": 401, "permission_error": 403, "billing_error": 402,
                       "invalid_request_error": 400, "not_found_error": 404, "request_too_large": 413}


def error_from_stream(error: dict) -> ProviderError:
    """An error event received mid-stream, mapped as if it had been the HTTP status."""
    kind = str(error.get("type") or error.get("code") or "api_error")
    return error_from_status(STREAM_ERROR_STATUS.get(kind, 500), f"in stream: {kind}: {error.get('message', '')}")

from __future__ import annotations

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

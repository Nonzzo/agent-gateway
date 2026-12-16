from __future__ import annotations

import httpx

from .base import ProviderError


def error_from_status(status: int, body: str) -> ProviderError:
    snippet = body[:300]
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

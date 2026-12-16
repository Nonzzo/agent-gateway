"""Retry timing: exponential backoff with full jitter, honouring Retry-After."""
from __future__ import annotations

import random

from ..config import RetryConfig
from ..providers import ProviderError


def retry_delay_s(cfg: RetryConfig, err: ProviderError, attempt: int, elapsed_s: float,
                  rand=random.random) -> float | None:
    """Seconds to wait after failed attempt number `attempt` (1-based), or None to stop retrying."""
    if not err.retryable or attempt >= cfg.max_attempts:
        return None
    delay = rand() * min(cfg.max_delay_s, cfg.base_delay_s * 2 ** (attempt - 1))
    if err.retry_after_s is not None:
        if err.retry_after_s > cfg.max_delay_s:
            return None  # too long to hold the client; fail over or report instead
        delay = max(delay, err.retry_after_s)
    # Once the budget is spent, stop: a 60s timeout should not become three of them.
    return delay if elapsed_s + delay <= cfg.budget_s else None

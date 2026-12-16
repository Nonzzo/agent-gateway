"""Cost accounting. Pricing comes from TierConfig (config), never hardcoded."""
from __future__ import annotations

from datetime import datetime

from .config import TierConfig


def is_peak(tier: TierConfig, at: datetime) -> bool:
    """at must be UTC. It is the request's start time: DeepSeek doesn't say which end it bills by."""
    peak = tier.peak
    if peak is None or at.weekday() >= 5 or at.date() in peak.holidays:
        return False
    minute = at.hour * 60 + at.minute
    return any(start <= minute < end for start, end in peak.windows())


def compute_cost_usd(tier: TierConfig, input_tokens: int, output_tokens: int,
                     cached_input_tokens: int = 0, at: datetime | None = None) -> float:
    """input_tokens counts ALL prompt tokens; cached_input_tokens is the cache-hit subset.

    Without `at`, the standard (off-peak) price applies."""
    cached = min(max(cached_input_tokens, 0), input_tokens)
    cached_price = (tier.price_in_cached_per_mtok if tier.price_in_cached_per_mtok is not None
                    else tier.price_in_per_mtok)
    cost = ((input_tokens - cached) * tier.price_in_per_mtok + cached * cached_price
            + output_tokens * tier.price_out_per_mtok) / 1_000_000
    return cost * tier.peak.multiplier if at is not None and is_peak(tier, at) else cost

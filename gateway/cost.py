"""Cost accounting. Pricing comes from TierConfig (config), never hardcoded."""
from __future__ import annotations

from .config import TierConfig


def compute_cost_usd(tier: TierConfig, input_tokens: int, output_tokens: int,
                     cached_input_tokens: int = 0) -> float:
    """input_tokens counts ALL prompt tokens; cached_input_tokens is the cache-hit subset."""
    cached = min(max(cached_input_tokens, 0), input_tokens)
    cached_price = (tier.price_in_cached_per_mtok if tier.price_in_cached_per_mtok is not None
                    else tier.price_in_per_mtok)
    return ((input_tokens - cached) * tier.price_in_per_mtok + cached * cached_price
            + output_tokens * tier.price_out_per_mtok) / 1_000_000

from __future__ import annotations

import os

from ..config import GatewayConfig
from .anthropic import AnthropicProvider
from .base import Provider
from .mock import MockProvider
from .openai_compat import OpenAICompatProvider


def build_providers(cfg: GatewayConfig) -> dict[str, Provider]:
    latency_s = float(os.environ.get("GW_MOCK_LATENCY_MS", "0")) / 1000.0
    out: dict[str, Provider] = {}
    for tier, tc in cfg.tiers.items():
        if tc.provider == "mock":
            out[tier] = MockProvider(tier, tc, latency_s=latency_s)
            continue
        key = os.environ.get(tc.api_key_env) if tc.api_key_env else None
        if tc.api_key_env and not key:
            raise RuntimeError(f"{tc.api_key_env} is not set (needed by tier {tier!r})")
        cls = OpenAICompatProvider if tc.provider == "openai_compat" else AnthropicProvider
        out[tier] = cls(tc, key)
    return out

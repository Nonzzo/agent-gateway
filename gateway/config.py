"""Gateway configuration: tiers, providers, pricing.

Prices are config, never code. A negative price is a placeholder and refuses to load,
so a half-edited config can't silently report $0 costs.
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, field_validator

DEFAULT_PROVIDER_NAMES = {"mock": "mock", "openai_compat": "openai", "anthropic": "anthropic"}


class TierConfig(BaseModel):
    provider: str  # mock | openai_compat | anthropic
    model: str
    provider_name: str | None = None  # gen_ai.provider.name; defaults by provider type
    base_url: str | None = None
    api_key_env: str | None = None
    price_in_per_mtok: float
    price_out_per_mtok: float
    timeout_s: float = 60.0
    max_tokens_param: str = "max_tokens"  # some OpenAI-compatible APIs want max_completion_tokens
    # Merged into the provider request body, e.g. DeepSeek: {"thinking": {"type": "disabled"}}
    extra_body: dict = {}
    # Cache-hit input price. None = bill cached tokens at the full input price (conservative).
    price_in_cached_per_mtok: float | None = None
    # max_tokens sent when the client gives none. On thinking models it covers thinking + answer.
    default_max_tokens: int | None = None
    # Anthropic only: anthropic-version header (adapter default: 2026-10-21).
    api_version: str | None = None

    @field_validator("price_in_per_mtok", "price_out_per_mtok", "price_in_cached_per_mtok")
    @classmethod
    def _price_is_set(cls, v: float | None) -> float | None:
        if v is not None and v < 0:
            raise ValueError("price is a placeholder (<0): set it from the provider's current price page")
        return v

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, v: str) -> str:
        if v not in DEFAULT_PROVIDER_NAMES:
            raise ValueError(f"unknown provider {v!r}; expected one of {sorted(DEFAULT_PROVIDER_NAMES)}")
        return v

    @field_validator("extra_body")
    @classmethod
    def _no_reserved_keys(cls, v: dict) -> dict:
        clash = {"model", "messages"} & set(v)
        if clash:
            raise ValueError(f"extra_body may not override {sorted(clash)}")
        return v

    @property
    def otel_provider_name(self) -> str:
        return self.provider_name or DEFAULT_PROVIDER_NAMES[self.provider]


class GatewayConfig(BaseModel):
    default_route: str = "frontier_only"
    pricing_as_of: str | None = None
    tiers: dict[str, TierConfig]

    @field_validator("tiers")
    @classmethod
    def _need_both_tiers(cls, v: dict[str, TierConfig]) -> dict[str, TierConfig]:
        missing = {"small", "frontier"} - set(v)
        if missing:
            raise ValueError(f"missing tiers: {sorted(missing)}")
        return v


def load_config(path: str | os.PathLike | None = None) -> GatewayConfig:
    p = Path(path or os.environ.get("GW_CONFIG", "config/gateway.mock.yaml"))
    with p.open() as f:
        return GatewayConfig.model_validate(yaml.safe_load(f))

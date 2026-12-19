"""Gateway configuration: tiers, providers, pricing.

Prices are config, never code. A negative price is a placeholder and refuses to load,
so a half-edited config can't silently report $0 costs.
"""
from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_PROVIDER_NAMES = {"mock": "mock", "openai_compat": "openai", "anthropic": "anthropic"}


class PeakConfig(BaseModel):
    """Weekday hours (UTC) when every price of a tier is multiplied, e.g. DeepSeek's peak tariff."""
    multiplier: float = Field(gt=0)
    hours_utc: list[str]  # "01:00-04:00"; the end is exclusive
    # Dates billed off-peak all day. Leave one out and that day's cost is overstated, not understated.
    holidays: list[date] = []

    def windows(self) -> list[tuple[int, int]]:
        out = []
        for span in self.hours_utc:
            m = re.fullmatch(r"(\d\d):([0-5]\d)-(\d\d):([0-5]\d)", span)
            start, end = (int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])) if m else (0, 0)
            if not 0 <= start < end <= 24 * 60:
                raise ValueError(f"bad peak window {span!r}; expected e.g. '01:00-04:00', start before end")
            out.append((start, end))
        return out

    @model_validator(mode="after")
    def _windows_parse(self) -> PeakConfig:
        self.windows()
        return self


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
    # Tier to use when this one's provider is down (`routed` mode only). Pick a different provider.
    fallback: str | None = None
    # Prices above are off-peak; this multiplies them during peak hours.
    peak: PeakConfig | None = None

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


def _valid_patterns(v: list[str]) -> list[str]:
    for p in v:
        try:
            re.compile(p)
        except re.error as exc:
            raise ValueError(f"bad pattern {p!r}: {exc}") from exc
    return v


class RouterConfig(BaseModel):
    """Settings for the `routed` mode. Tune on the dev split only."""
    cheap_tier: str = "small"
    strong_tier: str = "frontier"
    # Prompts with at least this many numbers are treated as work over data, not simple extraction.
    max_numbers: int = 20
    calculation_patterns: list[str] = [r"\b(calculate|compute|solve|work out|how many|how much)\b"]

    _patterns_valid = field_validator("calculation_patterns")(classmethod(lambda cls, v: _valid_patterns(v)))


class RetryConfig(BaseModel):
    max_attempts: int = Field(3, ge=1)  # including the first; 1 turns retries off
    base_delay_s: float = Field(0.5, ge=0)
    max_delay_s: float = Field(8.0, ge=0)  # also the longest Retry-After worth waiting for
    budget_s: float = Field(30.0, ge=0)  # no new retry starts once a tier has used this much time


class BreakerConfig(BaseModel):
    window_s: float = Field(60.0, gt=0)
    min_calls: int = Field(5, ge=1)  # never trip on fewer calls than this
    failure_rate: float = Field(0.5, gt=0, le=1)
    open_s: float = Field(30.0, gt=0)  # how long to stop calling before sending one probe
    # What an open breaker does to a request with nothing to fail over to. refuse: an error at once, and no
    # load on the provider. try: call anyway, since a provider failing half its calls still answers the rest.
    without_fallback: Literal["refuse", "try"] = "refuse"


class ReliabilityConfig(BaseModel):
    retry: RetryConfig = RetryConfig()
    breaker: BreakerConfig = BreakerConfig()


Strictness = Literal["off", "exact", "semantic"]
STRICTNESS_ORDER = ("off", "exact", "semantic")  # least to most lenient


class ShadowConfig(BaseModel):
    """Re-ask the model for a sample of cache hits and compare (gateway/cache/shadow.py)."""
    sample_rate: float = Field(0.05, ge=0, le=1)  # share of hits checked; 0 turns checks off
    # Answer similarity counted as agreeing. Measured with python -m evals.cache.shadow_calibrate (dev).
    answer_threshold: float = Field(0.85, gt=0, le=1)
    daily_budget_usd: float = Field(0.10, ge=0)  # UTC day; no checks start once it is spent
    keep: int = Field(50, ge=1)  # disagreements kept for GET /admin/cache/shadow


class CacheConfig(BaseModel):
    """Answer cache. Off unless enabled. Chosen on the dev split of evals/cache/pairs.yaml."""
    enabled: bool = False
    # off: never; exact: same text after folding case, spaces and end punctuation; semantic: also a similar
    # prompt that passes the guard in gateway/cache/guard.py. Tenants and requests can only make it stricter.
    strictness: Strictness = "semantic"
    embeddings_base_url: str = "http://localhost:11434/v1"  # any OpenAI-style /embeddings API
    embeddings_model: str = "nomic-embed-text-t4"  # `make embeddings EMBED_MODEL=nomic-embed-text`
    embeddings_api_key_env: str | None = None
    embeddings_timeout_s: float = Field(1.0, gt=0)  # slower than this counts as a miss, never an error
    threshold: float = Field(0.92, gt=0, le=1)
    ttl_s: float = Field(3600, gt=0)
    max_entries: int = Field(10_000, ge=1)  # across all partitions; the oldest go first
    shadow: ShadowConfig = ShadowConfig()
    # Matched against the last user message, ignoring case. A match skips the cache both ways.
    time_sensitive_patterns: list[str] = [
        r"\b(today|tonight|tomorrow|yesterday|now|currently|current|latest|recent|recently|so far|"
        r"at the moment|up to date|live|real[- ]?time|weather|news|stock price|exchange rate|score)\b",
        r"\b(this|last|next) (morning|afternoon|evening|night|hour|week|weekend|month|quarter|year)\b",
    ]
    # Requests that ask for something to be done rather than answered.
    mutation_patterns: list[str] = [
        r"^\W*(please\s+)?(delete|remove|drop|cancel|refund|send|email|transfer|pay|book|create|add|update|"
        r"change|set|deploy|restart|reboot|grant|revoke|disable|enable|scale|lock|unlock|approve|reject|"
        r"submit|post|publish|merge|roll ?back|terminate|kill|shut ?down|purchase|order|subscribe|"
        r"unsubscribe|reset|rotate|run|execute|open|close)\b",
    ]

    _patterns_valid = field_validator("time_sensitive_patterns", "mutation_patterns")(
        classmethod(lambda cls, v: _valid_patterns(v)))


class TenantConfig(BaseModel):
    daily_budget_usd: float | None = Field(None, ge=0)  # UTC day; None = no limit
    # From this share of the budget, `routed` requests all use the cheap tier.
    degrade_at: float | None = Field(None, gt=0, le=1)
    cache: Strictness | None = None  # None = cache.strictness


class GatewayConfig(BaseModel):
    default_route: str = "frontier_only"
    pricing_as_of: str | None = None
    tiers: dict[str, TierConfig]
    router: RouterConfig = RouterConfig()
    reliability: ReliabilityConfig = ReliabilityConfig()
    # When set, requests from any other tenant are refused. Empty = accept any tenant, no budgets.
    # x-gw-tenant is taken at its word: put authentication in front before trusting it.
    tenants: dict[str, TenantConfig] = {}
    state_path: str | None = None  # SQLite file for spend and kill switches; None = lost on restart
    cache: CacheConfig = CacheConfig()

    @field_validator("tiers")
    @classmethod
    def _need_both_tiers(cls, v: dict[str, TierConfig]) -> dict[str, TierConfig]:
        missing = {"small", "frontier"} - set(v)
        if missing:
            raise ValueError(f"missing tiers: {sorted(missing)}")
        return v

    @model_validator(mode="after")
    def _router_tiers_exist(self) -> GatewayConfig:
        unknown = {self.router.cheap_tier, self.router.strong_tier} - set(self.tiers)
        if unknown:
            raise ValueError(f"router uses tiers that are not configured: {sorted(unknown)}")
        for name, tier in self.tiers.items():
            if tier.fallback is not None and (tier.fallback == name or tier.fallback not in self.tiers):
                raise ValueError(f"tier {name!r} has an invalid fallback {tier.fallback!r}")
        return self


def load_config(path: str | os.PathLike | None = None) -> GatewayConfig:
    p = Path(path or os.environ.get("GW_CONFIG", "config/gateway.mock.yaml"))
    with p.open() as f:
        return GatewayConfig.model_validate(yaml.safe_load(f))

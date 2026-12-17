"""Routing policies.

Fixed policies are the control groups. `routed` is the heuristic router: it sends a request to the
small tier unless the prompt looks like calculation or aggregation over data, and the gateway then
escalates small answers that fail verification (see verifier.py).

The router sees only what a real client sends (the messages), never eval labels.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from ..config import RouterConfig

_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")


@dataclass(frozen=True)
class RouteContext:
    tenant: str
    run_id: str
    messages: list[dict]


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    reason: str  # low-cardinality: it is also a metric attribute
    escalate_to: str | None = None  # tier to retry on when verification fails


class RoutePolicy(Protocol):
    mode: str

    def decide(self, ctx: RouteContext) -> RouteDecision: ...


class FixedTierPolicy:
    def __init__(self, mode: str, tier: str):
        self.mode = mode
        self._tier = tier

    def decide(self, ctx: RouteContext) -> RouteDecision:
        return RouteDecision(tier=self._tier, reason=f"fixed:{self.mode}")


class HeuristicPolicy:
    mode = "routed"

    def __init__(self, cfg: RouterConfig):
        self._cfg = cfg
        self._calc = [re.compile(p, re.IGNORECASE) for p in cfg.calculation_patterns]

    def decide(self, ctx: RouteContext) -> RouteDecision:
        text = "\n".join(m["content"] for m in ctx.messages if m["role"] == "user")
        if any(p.search(text) for p in self._calc):
            return RouteDecision(self._cfg.strong_tier, "heuristic:calculation")
        if len(_NUMBER.findall(text)) >= self._cfg.max_numbers:
            return RouteDecision(self._cfg.strong_tier, "heuristic:data_heavy")
        return RouteDecision(self._cfg.cheap_tier, "heuristic:simple", escalate_to=self._cfg.strong_tier)


_FIXED = {"frontier_only": "frontier", "small_only": "small", "small_thinking_only": "small_thinking"}


def available_modes() -> list[str]:
    return sorted([*_FIXED, HeuristicPolicy.mode])


def policy_for_mode(mode: str, router: RouterConfig | None = None) -> RoutePolicy:
    if mode == HeuristicPolicy.mode:
        return HeuristicPolicy(router or RouterConfig())
    if mode not in _FIXED:
        raise ValueError(f"unknown route mode {mode!r}; expected one of {available_modes()}")
    return FixedTierPolicy(mode, _FIXED[mode])


def reachable_routes(tiers: list[str]) -> list[tuple[str, str]]:
    """Every (mode, tier) pair a request can end on, given the configured tiers."""
    fixed = [(mode, tier) for mode, tier in _FIXED.items() if tier in tiers]
    return fixed + [(HeuristicPolicy.mode, tier) for tier in tiers]

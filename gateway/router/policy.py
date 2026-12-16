"""Routing policies.

Week 1 ships only the two fixed baselines (frontier_only, small_only) so the eval harness
has something to measure. Week 2 adds the heuristic tier and escalation on schema/verifier
failure behind the same RoutePolicy interface.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RouteContext:
    tenant: str
    run_id: str
    messages: list[dict]


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    reason: str


class RoutePolicy(Protocol):
    mode: str

    def decide(self, ctx: RouteContext) -> RouteDecision: ...


class FixedTierPolicy:
    def __init__(self, mode: str, tier: str):
        self.mode = mode
        self._tier = tier

    def decide(self, ctx: RouteContext) -> RouteDecision:
        return RouteDecision(tier=self._tier, reason=f"fixed:{self.mode}")


_FIXED = {"frontier_only": "frontier", "small_only": "small"}


def available_modes() -> list[str]:
    return sorted(_FIXED)


def policy_for_mode(mode: str) -> RoutePolicy:
    if mode not in _FIXED:
        raise ValueError(f"unknown route mode {mode!r}; expected one of {available_modes()}")
    return FixedTierPolicy(mode, _FIXED[mode])

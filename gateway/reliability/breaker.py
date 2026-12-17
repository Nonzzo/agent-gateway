"""Per-provider circuit breaker over a rolling time window.

closed -> open when enough recent calls fail; open -> half_open after open_s; then a single probe
decides: success closes the breaker, failure opens it again. State is in memory, so each gateway
replica keeps its own.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable

from ..config import BreakerConfig

CLOSED, HALF_OPEN, OPEN = "closed", "half_open", "open"


class CircuitBreaker:
    def __init__(self, cfg: BreakerConfig, *, clock: Callable[[], float] = time.monotonic,
                 on_transition: Callable[[str], None] = lambda state: None):
        self._cfg = cfg
        self._clock = clock
        self._on_transition = on_transition
        self._state = CLOSED
        self._outcomes: deque[tuple[float, bool]] = deque()  # (time, ok)
        self._opened_at = 0.0
        self._probing = False
        self._generation = 0  # bumped per transition, so calls started earlier can't affect the new state

    @property
    def state(self) -> str:
        return self._state

    def retry_after_s(self) -> float:
        """Seconds until an open breaker will let a probe through."""
        if self._state != OPEN:
            return 0.0
        return max(0.0, self._opened_at + self._cfg.open_s - self._clock())

    def acquire(self) -> int | None:
        """A permit to hand back to record() or release(), or None if the call must not be made."""
        if self._state == OPEN and self.retry_after_s() <= 0:
            self._move(HALF_OPEN)
        if self._state == OPEN or (self._state == HALF_OPEN and self._probing):
            return None
        self._probing = self._state == HALF_OPEN
        return self._generation

    def record(self, permit: int, ok: bool) -> None:
        if permit != self._generation:
            return
        if self._state == HALF_OPEN:
            self._move(CLOSED if ok else OPEN)
            return
        now = self._clock()
        self._outcomes.append((now, ok))
        while self._outcomes and self._outcomes[0][0] < now - self._cfg.window_s:
            self._outcomes.popleft()
        failures = sum(1 for _, good in self._outcomes if not good)
        if len(self._outcomes) >= self._cfg.min_calls and failures / len(self._outcomes) >= self._cfg.failure_rate:
            self._move(OPEN)

    def release(self, permit: int) -> None:
        """The call says nothing about provider health (cancelled, or rejected before it was sent)."""
        if permit == self._generation:
            self._probing = False

    def _move(self, state: str) -> None:
        self._state = state
        self._generation += 1
        self._probing = False
        self._outcomes.clear()
        if state == OPEN:
            self._opened_at = self._clock()
        self._on_transition(state)

"""Deterministic offline provider for pipeline checks.

When a request carries a mock oracle (eval runner --mock-oracle), the provider answers
correctly with a probability set by (tier, declared difficulty), seeded by (tier, task,
rollout) so runs are reproducible. THE NUMBERS THIS PRODUCES ARE NOT RESULTS. They only
prove the harness, accounting, and telemetry work end to end.
"""
from __future__ import annotations

import asyncio
import hashlib

from ..config import TierConfig
from .base import ChatRequest, ChatResult, Chunk

DEFAULT_ACCURACY = {
    "small": {"easy": 0.95, "medium": 0.70, "hard": 0.35},
    "small_thinking": {"easy": 0.99, "medium": 0.93, "hard": 0.80},
    "frontier": {"easy": 0.99, "medium": 0.95, "hard": 0.85},
}


def _uniform(*parts) -> float:
    digest = hashlib.sha256(":".join(map(str, parts)).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


class MockProvider:
    name = "mock"

    def __init__(self, tier: str, cfg: TierConfig, accuracy: dict | None = None,
                 latency_s: float = 0.0, seed: str = "gw-mock"):
        self.tier = tier
        self.cfg = cfg
        self.accuracy = (accuracy or DEFAULT_ACCURACY).get(tier, DEFAULT_ACCURACY["small"])
        self.latency_s = latency_s
        self.seed = seed

    async def chat(self, req: ChatRequest) -> ChatResult:
        prompt_chars = sum(len(str(m.get("content", ""))) for m in req.messages)
        input_tokens = max(1, prompt_chars // 4)
        oracle = req.metadata.get("mock_oracle")
        if oracle:
            p = self.accuracy.get(oracle.get("difficulty", "medium"), 0.5)
            u = _uniform(self.seed, self.tier, oracle["task_id"], oracle.get("rollout", 0))
            text = oracle["reference"] if u < p else oracle.get("wrong", "WRONG")
        else:
            text = "mock response"
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        return ChatResult(content=text, model=self.cfg.model, input_tokens=input_tokens,
                          output_tokens=max(1, len(text) // 4), finish_reason="stop",
                          raw_id=f"mock-{self.tier}")

    async def stream(self, req: ChatRequest):
        result = await self.chat(req)  # waits latency_s: the time to the first chunk
        for i, word in enumerate(result.content.split(" ")):
            yield Chunk(word if i == 0 else " " + word)
        yield result

    async def aclose(self) -> None:
        return None

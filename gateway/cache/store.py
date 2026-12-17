"""In-memory answer cache, partitioned so an answer is only ever reused under the same conditions.

A partition is everything that can change the right answer besides the wording of the last question:
tenant, tool scope, route mode, response format, max_tokens and the earlier messages (system prompt
included). Within a partition, a lookup tries the exact text first and then, if allowed, the most similar
earlier question that passes the guard.

In memory on purpose: a restart empties it, and nothing is shared between gateway processes yet.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from ..config import STRICTNESS_ORDER, CacheConfig, Strictness
from ..providers import ProviderError
from .embeddings import Embedder, similarity
from .guard import mismatch

log = logging.getLogger("gateway.cache")
_END_PUNCTUATION = re.compile(r"[\s.?!]+$")


def normalise(text: str) -> str:
    return _END_PUNCTUATION.sub("", " ".join(text.casefold().split()))


def stricter(*levels: Strictness | None) -> Strictness:
    return min((lv for lv in levels if lv), key=STRICTNESS_ORDER.index)


def partition_key(*, tenant: str, tool_scope: str, route_mode: str, context: list[dict],
                  response_format: dict | None, max_tokens: int | None) -> str:
    parts = {"tenant": tenant, "tool_scope": tool_scope, "route_mode": route_mode, "context": context,
             "response_format": response_format, "max_tokens": max_tokens}
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def bypass_reason(cfg: CacheConfig, messages: list[dict], temperature: float | None) -> str | None:
    """Why this request must neither read nor fill the cache, if so."""
    last = messages[-1]
    if last["role"] != "user":
        return "not_user_turn"
    if temperature:
        return "temperature"  # the caller asked for varied answers
    text = last["content"]
    if any(re.search(p, text, re.IGNORECASE) for p in cfg.mutation_patterns):
        return "mutation"
    if any(re.search(p, text, re.IGNORECASE) for p in cfg.time_sensitive_patterns):
        return "time_sensitive"
    return None


@dataclass
class Entry:
    prompt: str
    vector: list[float] | None
    answer: dict  # content, model, tier, cost_usd
    created: float


@dataclass
class Lookup:
    entry: Entry | None = None
    match: str | None = None  # exact | semantic
    similarity: float | None = None
    miss_reason: str | None = None  # empty | below_threshold | guard:<why> | embeddings_error
    vector: list[float] | None = field(default=None, repr=False)  # reused when the answer is stored


class AnswerCache:
    def __init__(self, cfg: CacheConfig, embedder: Embedder | None, clock=time.monotonic):
        self.cfg = cfg
        self._embedder = embedder
        self._clock = clock
        self._entries: OrderedDict[tuple[str, str], Entry] = OrderedDict()  # oldest first
        self._partitions: dict[str, set[str]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def _live(self, partition: str) -> list[tuple[str, Entry]]:
        now = self._clock()
        out = []
        for norm in list(self._partitions.get(partition, ())):
            entry = self._entries[(partition, norm)]
            if now - entry.created > self.cfg.ttl_s:
                self._drop(partition, norm)
            else:
                out.append((norm, entry))
        return out

    def _drop(self, partition: str, norm: str) -> None:
        del self._entries[(partition, norm)]
        self._partitions[partition].discard(norm)
        if not self._partitions[partition]:
            del self._partitions[partition]

    async def lookup(self, partition: str, prompt: str, strictness: Strictness) -> Lookup:
        live = self._live(partition)
        norm = normalise(prompt)
        for key, entry in live:
            if key == norm:
                return Lookup(entry=entry, match="exact", similarity=1.0)
        if strictness != "semantic":
            return Lookup(miss_reason="empty" if not live else "no_exact_match")
        vector = await self._embed(prompt)
        if vector is None:
            return Lookup(miss_reason="embeddings_error")
        scored = sorted(((similarity(vector, e.vector), e) for _, e in live if e.vector is not None),
                        key=lambda pair: -pair[0])
        result = Lookup(miss_reason="empty" if not scored else "below_threshold", vector=vector)
        for sim, entry in scored:
            if sim < self.cfg.threshold:
                break
            if why := mismatch(prompt, entry.prompt):
                if result.miss_reason == "below_threshold":
                    result.miss_reason, result.similarity = f"guard:{why}", sim
                continue
            return Lookup(entry=entry, match="semantic", similarity=sim, vector=vector)
        if result.similarity is None and scored:
            result.similarity = scored[0][0]
        return result

    async def _embed(self, prompt: str) -> list[float] | None:
        if self._embedder is None:
            return None
        try:
            return (await self._embedder.embed([prompt]))[0]
        except ProviderError as exc:
            # The cache is an optimisation: when it can't look, the request goes to a model as usual.
            log.warning("cache embeddings failed: %s", exc)
            return None

    def put(self, partition: str, prompt: str, vector: list[float] | None, answer: dict) -> None:
        key = (partition, normalise(prompt))
        self._entries.pop(key, None)
        self._entries[key] = Entry(prompt, vector, answer, self._clock())
        self._partitions.setdefault(partition, set()).add(key[1])
        while len(self._entries) > self.cfg.max_entries:
            self._drop(*next(iter(self._entries)))

    def clear(self) -> int:
        n = len(self._entries)
        self._entries.clear()
        self._partitions.clear()
        return n

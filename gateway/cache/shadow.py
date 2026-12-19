"""Shadow checks: after serving a sampled cache hit, ask the model again and compare the answers.

A wrong hit looks exactly like a right one to the client, so this is the only way to see the cache's
error rate on real traffic. One check proves little: on the dev red-team set (deepseek-flash, threshold 0.85)
comparing answers flagged 37.5% of wrong hits, 12.5% of right hits on a reworded question and 1.6% of the same
question asked twice. Watch the rate instead: semantic hits disagreeing well above ~12.5% means wrong hits.

The check runs after the response is sent, through the normal tier caller (retries, breakers, kill
switches), and is charged to its own ledger entry with its own daily cap, never to the tenant.
"""
from __future__ import annotations

import logging
import random
import time
from collections import Counter, deque
from dataclasses import dataclass

from opentelemetry.trace import Link, SpanContext

from ..config import ShadowConfig
from ..providers import ChatRequest, ProviderError
from ..router.verifier import _parse_json, verify
from ..telemetry import names as n
from .embeddings import Embedder, similarity
from .store import Entry, normalise

log = logging.getLogger("gateway.cache")
SHADOW_TENANT = "cache-shadow"


@dataclass
class Verdict:
    result: str  # agree | disagree | unusable | error
    how: str  # identical | json | similar | different | why it couldn't judge
    similarity: float | None = None


async def compare_answers(cached: str, fresh: str, embedder: Embedder | None, threshold: float) -> Verdict:
    if normalise(cached) == normalise(fresh):
        return Verdict("agree", "identical", 1.0)
    try:
        a, b = _parse_json(cached), _parse_json(fresh)
    except ValueError:
        pass
    else:
        return Verdict("agree" if a == b else "disagree", "json")
    if embedder is None:
        return Verdict("error", "no_embedder")
    try:
        va, vb = await embedder.embed([cached, fresh])
    except ProviderError as exc:
        return Verdict("error", exc.error_type)
    sim = similarity(va, vb)
    return Verdict("agree" if sim >= threshold else "disagree", "similar" if sim >= threshold else "different", sim)


class ShadowChecker:
    def __init__(self, cfg: ShadowConfig, caller, embedder: Embedder | None, ledger, switches, tel,
                 rng=random.random):
        self.cfg = cfg
        self._caller = caller
        self._embedder = embedder
        self._ledger = ledger
        self._switches = switches
        self._tel = tel
        self._rng = rng
        self.counts: Counter[tuple[str, str]] = Counter()  # (match, result)
        self.disagreements: deque[dict] = deque(maxlen=cfg.keep)
        self.in_progress = 0  # a check waits for a full model answer: seconds, after the client has its reply

    def sample(self) -> bool:
        """Whether to check this hit. Stops for the day once the shadow budget is spent."""
        if self.cfg.sample_rate <= 0 or self._rng() >= self.cfg.sample_rate:
            return False
        return self._ledger.spent(SHADOW_TENANT) < self.cfg.daily_budget_usd

    async def check(self, *, tenant: str, match: str, prompt_similarity: float | None, entry: Entry,
                    messages: list[dict], max_tokens: int | None, response_format: dict | None,
                    trace_id: str, request_span: SpanContext | None = None) -> Verdict:
        if self._switches.state.stop_all or self._switches.state.cache_off:
            return Verdict("error", "switched_off")
        self.in_progress += 1
        try:
            return await self._check(tenant=tenant, match=match, prompt_similarity=prompt_similarity, entry=entry,
                                     messages=messages, max_tokens=max_tokens, response_format=response_format,
                                     trace_id=trace_id, request_span=request_span)
        finally:
            self.in_progress -= 1

    async def _check(self, *, tenant: str, match: str, prompt_similarity: float | None, entry: Entry,
                     messages: list[dict], max_tokens: int | None, response_format: dict | None,
                     trace_id: str, request_span: SpanContext | None) -> Verdict:
        tier = entry.answer["tier"]
        links = [Link(request_span)] if request_span is not None else []
        with self._tel.tracer.start_as_current_span("cache.shadow", links=links) as span:
            span.set_attribute(n.GW_TENANT, tenant)
            span.set_attribute(n.GW_CACHE_REASON, match)
            req = ChatRequest(messages=messages, model="", max_tokens=max_tokens)
            try:
                call = await self._caller.call(tier, req, SHADOW_TENANT, failover=False, background=True)
            except ProviderError as exc:
                verdict = Verdict("error", exc.error_type)
            else:
                if why := verify(call.result, response_format):
                    verdict = Verdict("unusable", why)
                else:
                    verdict = await compare_answers(entry.answer["content"], call.result.content,
                                                    self._embedder, self.cfg.answer_threshold)
            span.set_attribute(n.GW_SHADOW_RESULT, verdict.result)
            span.set_attribute(n.GW_SHADOW_HOW, verdict.how)
            if verdict.similarity is not None:
                span.set_attribute(n.GW_SHADOW_SIMILARITY, verdict.similarity)
        self.counts[(match, verdict.result)] += 1
        self._tel.record_shadow(tenant=tenant, match=match, result=verdict.result)
        if verdict.result == "disagree":
            log.warning("cache shadow check disagreed: tenant=%s match=%s answer_similarity=%s trace_id=%s",
                        tenant, match, verdict.similarity, trace_id)
            self.disagreements.append({
                "at": time.time(), "tenant": tenant, "match": match, "trace_id": trace_id,
                "prompt_similarity": prompt_similarity, "answer_similarity": verdict.similarity,
                "prompt": messages[-1]["content"], "cached_prompt": entry.prompt,
                "cached_answer": entry.answer["content"], "fresh_answer": call.result.content,
            })
        return verdict

    def summary(self) -> dict:
        out: dict = {"in_progress": self.in_progress, "spent_today_usd": self._ledger.spent(SHADOW_TENANT),
                     "daily_budget_usd": self.cfg.daily_budget_usd, "by_match": {}}
        for (match, result), count in sorted(self.counts.items()):
            out["by_match"].setdefault(match, {})[result] = count
        for counts in out["by_match"].values():
            judged = counts.get("agree", 0) + counts.get("disagree", 0)
            counts["disagree_rate"] = counts.get("disagree", 0) / judged if judged else None
        out["disagreements"] = list(self.disagreements)
        return out

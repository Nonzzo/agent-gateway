"""Calls a tier with retries, a per-provider breaker and optional failover.

Retrying is safe because chat completions have no side effects here. A call that timed out may
still be billed by the provider, and that cost is invisible to the gateway.

Streams are retried and failed over only until the first answer text arrives: after that the client
has part of an answer, so an error ends the stream instead. Reasoning chunks don't count, so an error
while a model is still thinking can be retried.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from typing import AsyncIterator, Awaitable, Callable

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from ..config import GatewayConfig
from ..control import BudgetLedger, Switches
from ..cost import compute_cost_usd, is_peak
from ..providers import ChatRequest, ChatResult, Chunk, Provider, ProviderError
from ..telemetry import Telemetry
from ..telemetry import names as n
from .breaker import OPEN, CircuitBreaker
from .retry import retry_delay_s

# Errors that say the provider (or our account with it) is unhealthy, as opposed to a bad request.
PROVIDER_FAULTS = frozenset({"rate_limit", "timeout", "server_error", "connection_error", "bad_response",
                             "account_error"})
# The provider faults worth retrying: an account problem won't fix itself in seconds.
RETRYABLE_FAULTS = PROVIDER_FAULTS - {"account_error"}
# What sends a `routed` request to its tier's fallback: provider faults, or the gateway not calling at all.
FAILOVER_ERRORS = PROVIDER_FAULTS | {"circuit_open", "provider_disabled"}
# Permit of a call made past an open breaker. It matches no breaker generation, so the outcome changes nothing
# there: only the breaker's own probes decide when it closes.
BYPASS = -1


@dataclass
class TierCall:
    tier: str
    result: ChatResult
    cost_usd: float
    peak_pricing: bool = False
    retries: int = 0
    failover_from: str | None = None
    failover_reason: str | None = None


class TierStream:
    """An answer streaming from one tier. Iterate for answer text; result and cost are set when it ends."""

    def __init__(self, caller: TierCaller, tier: str, items: AsyncIterator[Chunk | ChatResult],
                 first: Chunk | ChatResult, span, permit, common: dict, sent_at, t0: float,
                 ttfc_s: float | None):
        self.tier = tier
        self.ttfc_s = ttfc_s  # to the first chunk of any kind, from the start of the whole call
        self.retries = 0
        self.failover_from: str | None = None
        self.failover_reason: str | None = None
        self.result: ChatResult | None = None
        self.cost_usd = 0.0
        self.peak_pricing = False
        self._caller, self._items, self._first = caller, items, first
        self._span, self._permit, self._common, self._sent_at = span, permit, common, sent_at
        self.call_t0 = t0  # start of the call to this tier, retries included; _with_retries sets it

    async def __aiter__(self) -> AsyncIterator[str]:
        caller = self._caller
        breaker = caller.breakers[self._common["provider"]]
        try:
            item = self._first
            while True:
                if isinstance(item, ChatResult):
                    self._finish(item)
                    return
                if not item.reasoning:
                    yield item.text
                try:
                    item = await anext(self._items)
                except StopAsyncIteration:
                    raise ProviderError("the stream ended without a final result", retryable=True,
                                        error_type="bad_response") from None
        except ProviderError as exc:
            caller._record_failure(self._span, breaker, self._permit, exc)
            caller._tel.record_call(duration_s=time.perf_counter() - self.call_t0, error_type=exc.error_type,
                                    **self._common)
            raise
        except BaseException:
            # The client went away (or the task was cancelled). The provider may still bill for it.
            caller._tel.record_call(duration_s=time.perf_counter() - self.call_t0, error_type="client_cancelled",
                                    **self._common)
            self._span.set_attribute(n.ERROR_TYPE, "client_cancelled")
            raise
        finally:
            breaker.release(self._permit)
            self._span.end()
            await self._items.aclose()

    def _finish(self, result: ChatResult) -> None:
        caller, cfg = self._caller, self._caller._cfg.tiers[self.tier]
        caller.breakers[self._common["provider"]].record(self._permit, ok=True)
        self.result = result
        self.cost_usd = compute_cost_usd(cfg, result.input_tokens, result.output_tokens,
                                         result.cached_input_tokens, at=self._sent_at)
        self.peak_pricing = is_peak(cfg, self._sent_at)
        caller._ledger.charge(self._common["tenant"], self.cost_usd)
        caller._annotate(self._span, result, self.cost_usd, self.peak_pricing)
        caller._tel.record_call(duration_s=time.perf_counter() - self.call_t0, input_tokens=result.input_tokens,
                                output_tokens=result.output_tokens, cached_input_tokens=result.cached_input_tokens,
                                cost_usd=self.cost_usd,
                                usage_reported=result.usage_reported, **self._common)


class TierCaller:
    def __init__(self, cfg: GatewayConfig, providers: dict[str, Provider], tel: Telemetry,
                 ledger: BudgetLedger, switches: Switches):
        self._cfg = cfg
        self._providers = providers
        self._tel = tel
        self._ledger = ledger
        self._switches = switches
        self.breakers: dict[str, CircuitBreaker] = {}
        for tier in cfg.tiers.values():
            name = tier.otel_provider_name
            if name not in self.breakers:
                self.breakers[name] = CircuitBreaker(
                    cfg.reliability.breaker,
                    on_transition=lambda state, name=name: tel.record_breaker_transition(name, state))
        tel.watch_breakers(self.breakers)
        tel.watch_reliability(self.breakers, [(t, c.fallback) for t, c in cfg.tiers.items() if c.fallback],
                              sorted(RETRYABLE_FAULTS), sorted(FAILOVER_ERRORS))

    async def call(self, tier: str, req: ChatRequest, tenant: str, *, failover: bool,
                   background: bool = False) -> TierCall:
        """background: nobody is waiting for the answer, so an open breaker always refuses it."""
        return await self._with_failover(tier, failover, lambda t, bypass: self._with_retries(
            t, tenant, lambda attempt: self._call_once(t, req, tenant, attempt, bypass), bypass), background)

    async def stream(self, tier: str, req: ChatRequest, tenant: str, *, failover: bool) -> TierStream:
        """Opens a stream and waits for its first answer text (or its end), retrying and failing over
        until then. Errors after that come out of the iteration."""
        started = time.perf_counter()
        return await self._with_failover(tier, failover, lambda t, bypass: self._with_retries(
            t, tenant, lambda attempt: self._stream_once(t, req, tenant, attempt, started, bypass), bypass))

    async def _with_failover(self, tier: str, failover: bool, run: Callable[[str, bool], Awaitable],
                             background: bool = False):
        backup = self._cfg.tiers[tier].fallback if failover else None
        last_resort = self._cfg.reliability.breaker.without_fallback == "try" and not background
        try:
            return await run(tier, last_resort and backup is None)
        except ProviderError as exc:
            if backup is None or exc.error_type not in FAILOVER_ERRORS:
                raise
            self._tel.record_failover(from_tier=tier, to_tier=backup, error_type=exc.error_type)
            trace.get_current_span().add_event("failover", {
                n.GW_FAILOVER_FROM: tier, n.GW_FAILOVER_TO: backup, n.ERROR_TYPE: exc.error_type})
            try:
                call = await run(backup, last_resort)
            except ProviderError as backup_exc:
                # Report the original problem; the backup's is a detail.
                exc.backup_error = f"{backup}: {backup_exc.error_type}: {backup_exc}"
                raise exc from backup_exc
            call.failover_from, call.failover_reason = tier, exc.error_type
            call.retries += exc.retries
            return call

    async def _with_retries(self, tier: str, tenant: str, once: Callable[[int], Awaitable], bypass: bool):
        """One logical inference call to a tier: its attempts, and the one data point the GenAI conventions
        ask for, timed from the first attempt to the answer or the last failure. Attempts that failed and
        were retried show on gw.retries and on their own spans."""
        started = time.monotonic()
        t0 = time.perf_counter()
        wanted = False  # whether the provider was wanted: anything but an operator's switch-off
        attempt = 1
        while True:
            try:
                call = await once(attempt)
                call.retries = attempt - 1
                if isinstance(call, TierStream):
                    call.call_t0 = t0  # it records the call when the stream ends
                else:
                    self._tel.record_call(duration_s=time.perf_counter() - t0, input_tokens=call.result.input_tokens,
                                          output_tokens=call.result.output_tokens,
                                          cached_input_tokens=call.result.cached_input_tokens, cost_usd=call.cost_usd,
                                          usage_reported=call.result.usage_reported, **self._common(tier, tenant))
                return call
            except ProviderError as exc:
                wanted = wanted or exc.error_type != "provider_disabled"
                delay = retry_delay_s(self._cfg.reliability.retry, exc, attempt, time.monotonic() - started)
                # If that failure opened the breaker, a retry would only be refused after the wait.
                refused = self.breakers[self._cfg.tiers[tier].otel_provider_name].state == OPEN and not bypass
                if delay is None or refused:
                    exc.retries = attempt - 1
                    # A call refused by an open breaker failed (circuit_open): without it, a provider that is
                    # down and behind an open breaker would barely show here, only its probes failing. One the
                    # operator switched off is a decision, not a fault, so it isn't recorded.
                    if wanted:
                        self._tel.record_call(duration_s=time.perf_counter() - t0, error_type=exc.error_type,
                                              **self._common(tier, tenant))
                    raise
                self._tel.record_retry(provider=self._cfg.tiers[tier].otel_provider_name,
                                       error_type=exc.error_type)
            await asyncio.sleep(delay)
            attempt += 1

    def _admit(self, tier: str, tenant: str, attempt: int, bypass: bool):
        """Kill switch and breaker checks; the breaker permit, metric labels and span attributes."""
        cfg = self._cfg.tiers[tier]
        provider = cfg.otel_provider_name
        if provider in self._switches.state.disabled_providers:
            raise ProviderError(f"{provider} is switched off by an operator", error_type="provider_disabled")
        breaker = self.breakers[provider]
        permit = breaker.acquire()
        bypassed = permit is None and bypass
        if bypassed:
            permit = BYPASS
        if permit is None:
            raise ProviderError(f"circuit breaker for {provider} is open", error_type="circuit_open",
                                retry_after_s=breaker.retry_after_s())
        common = self._common(tier, tenant)
        attrs = {n.GEN_AI_OPERATION_NAME: "chat", n.GEN_AI_PROVIDER_NAME: provider,
                 n.GEN_AI_REQUEST_MODEL: cfg.model, n.GW_TIER: tier, n.GW_ATTEMPT: attempt}
        if bypassed:
            attrs[n.GW_BREAKER_BYPASSED] = True
        return cfg, breaker, permit, common, attrs

    def _common(self, tier: str, tenant: str) -> dict:
        """Metric labels for a call to this tier."""
        cfg = self._cfg.tiers[tier]
        return dict(operation="chat", provider=cfg.otel_provider_name, request_model=cfg.model, tier=tier,
                    tenant=tenant)

    @staticmethod
    def _record_failure(span, breaker, permit, exc: ProviderError) -> None:
        """One failed attempt: its span and the breaker. The call's metric is recorded once, by the caller."""
        span.set_attribute(n.ERROR_TYPE, exc.error_type)
        span.set_status(Status(StatusCode.ERROR, str(exc)))
        if exc.error_type in PROVIDER_FAULTS:
            breaker.record(permit, ok=False)
        elif exc.error_type == "client_error":
            breaker.record(permit, ok=True)  # it answered: the request was bad, not the provider

    @staticmethod
    def _annotate(span, result: ChatResult, cost: float, peak: bool) -> None:
        span.set_attribute(n.GEN_AI_RESPONSE_MODEL, result.model)
        span.set_attribute(n.GEN_AI_USAGE_INPUT_TOKENS, result.input_tokens)
        span.set_attribute(n.GEN_AI_USAGE_OUTPUT_TOKENS, result.output_tokens)
        span.set_attribute(n.GW_COST_USD, cost)
        span.set_attribute(n.GW_PEAK, peak)
        span.set_attribute(n.GW_USAGE_REPORTED, result.usage_reported)
        span.set_attribute(n.GW_CACHED_INPUT_TOKENS, result.cached_input_tokens)
        span.set_attribute(n.GW_TRUNCATED, result.truncated)

    async def _stream_once(self, tier: str, req: ChatRequest, tenant: str, attempt: int,
                           started: float, bypass: bool) -> TierStream:
        cfg, breaker, permit, common, attrs = self._admit(tier, tenant, attempt, bypass)
        sent_at = self._ledger.now()
        t0 = time.perf_counter()
        span = self._tel.tracer.start_span(f"chat {cfg.model}", kind=SpanKind.CLIENT, attributes=attrs)
        items = self._providers[tier].stream(replace(req, model=cfg.model))
        ttfc = None
        try:
            while True:
                item = await anext(items)
                if ttfc is None and isinstance(item, Chunk):
                    ttfc = time.perf_counter() - started
                    span.set_attribute(n.GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK, ttfc)
                    self._tel.record_time_to_first_chunk(ttfc, provider=common["provider"],
                                                         request_model=cfg.model)
                if isinstance(item, ChatResult) or not item.reasoning:
                    break
        except StopAsyncIteration:
            exc = ProviderError("the stream ended without a final result", retryable=True,
                                error_type="bad_response")
        except ProviderError as err:
            exc = err
        except BaseException:
            breaker.release(permit)
            span.end()
            raise
        else:
            return TierStream(self, tier, items, item, span, permit, common, sent_at, t0, ttfc)
        self._record_failure(span, breaker, permit, exc)
        breaker.release(permit)
        span.end()
        await items.aclose()
        raise exc

    async def _call_once(self, tier: str, req: ChatRequest, tenant: str, attempt: int,
                         bypass: bool) -> TierCall:
        """One attempt: the breaker check, its span, and the breaker's record. Metrics are per call, in
        _with_retries."""
        cfg, breaker, permit, _, attrs = self._admit(tier, tenant, attempt, bypass)
        sent_at = self._ledger.now()
        try:
            with self._tel.tracer.start_as_current_span(f"chat {cfg.model}", kind=SpanKind.CLIENT,
                                                        attributes=attrs) as span:
                try:
                    result = await self._providers[tier].chat(replace(req, model=cfg.model))
                except ProviderError as exc:
                    self._record_failure(span, breaker, permit, exc)
                    raise
                breaker.record(permit, ok=True)
                cost = compute_cost_usd(cfg, result.input_tokens, result.output_tokens,
                                        result.cached_input_tokens, at=sent_at)
                peak = is_peak(cfg, sent_at)
                self._ledger.charge(tenant, cost)
                self._annotate(span, result, cost, peak)
        finally:
            breaker.release(permit)  # no-op unless the outcome was never recorded, e.g. the client hung up
        return TierCall(tier, result, cost, peak_pricing=peak)

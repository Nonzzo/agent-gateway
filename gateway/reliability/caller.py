"""Calls a tier with retries, a per-provider breaker and optional failover.

Retrying is safe because chat completions have no side effects here. A call that timed out may
still be billed by the provider, and that cost is invisible to the gateway.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from ..config import GatewayConfig
from ..control import BudgetLedger, Switches
from ..cost import compute_cost_usd, is_peak
from ..providers import ChatRequest, ChatResult, Provider, ProviderError
from ..telemetry import Telemetry
from ..telemetry import names as n
from .breaker import OPEN, CircuitBreaker
from .retry import retry_delay_s

# Errors that say the provider (or our account with it) is unhealthy, as opposed to a bad request.
PROVIDER_FAULTS = frozenset({"rate_limit", "timeout", "server_error", "connection_error", "bad_response",
                             "account_error"})


@dataclass
class TierCall:
    tier: str
    result: ChatResult
    cost_usd: float
    peak_pricing: bool = False
    retries: int = 0
    failover_from: str | None = None
    failover_reason: str | None = None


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

    async def call(self, tier: str, req: ChatRequest, tenant: str, *, failover: bool) -> TierCall:
        try:
            return await self._call_with_retries(tier, req, tenant)
        except ProviderError as exc:
            backup = self._cfg.tiers[tier].fallback if failover else None
            if backup is None or exc.error_type not in PROVIDER_FAULTS | {"circuit_open", "provider_disabled"}:
                raise
            self._tel.record_failover(from_tier=tier, to_tier=backup, error_type=exc.error_type)
            trace.get_current_span().add_event("failover", {
                n.GW_FAILOVER_FROM: tier, n.GW_FAILOVER_TO: backup, n.ERROR_TYPE: exc.error_type})
            try:
                call = await self._call_with_retries(backup, req, tenant)
            except ProviderError as backup_exc:
                # Report the original problem; the backup's is a detail.
                exc.backup_error = f"{backup}: {backup_exc.error_type}: {backup_exc}"
                raise exc from backup_exc
            call.failover_from, call.failover_reason = tier, exc.error_type
            call.retries += exc.retries
            return call

    async def _call_with_retries(self, tier: str, req: ChatRequest, tenant: str) -> TierCall:
        started = time.monotonic()
        attempt = 1
        while True:
            try:
                call = await self._call_once(tier, req, tenant, attempt)
                call.retries = attempt - 1
                return call
            except ProviderError as exc:
                delay = retry_delay_s(self._cfg.reliability.retry, exc, attempt, time.monotonic() - started)
                # If that failure opened the breaker, a retry would only be refused after the wait.
                if delay is None or self.breakers[self._cfg.tiers[tier].otel_provider_name].state == OPEN:
                    exc.retries = attempt - 1
                    raise
                self._tel.record_retry(provider=self._cfg.tiers[tier].otel_provider_name,
                                       error_type=exc.error_type)
            await asyncio.sleep(delay)
            attempt += 1

    async def _call_once(self, tier: str, req: ChatRequest, tenant: str, attempt: int) -> TierCall:
        """One provider call with its breaker check, span and metrics."""
        cfg = self._cfg.tiers[tier]
        provider = cfg.otel_provider_name
        if provider in self._switches.state.disabled_providers:
            raise ProviderError(f"{provider} is switched off by an operator", error_type="provider_disabled")
        breaker = self.breakers[provider]
        permit = breaker.acquire()
        if permit is None:
            raise ProviderError(f"circuit breaker for {provider} is open", error_type="circuit_open",
                                retry_after_s=breaker.retry_after_s())
        common = dict(operation="chat", provider=provider, request_model=cfg.model, tier=tier, tenant=tenant)
        attrs = {n.GEN_AI_OPERATION_NAME: "chat", n.GEN_AI_PROVIDER_NAME: provider,
                 n.GEN_AI_REQUEST_MODEL: cfg.model, n.GW_TIER: tier, n.GW_ATTEMPT: attempt}
        sent_at = self._ledger.now()
        t0 = time.perf_counter()
        try:
            with self._tel.tracer.start_as_current_span(f"chat {cfg.model}", kind=SpanKind.CLIENT,
                                                        attributes=attrs) as span:
                try:
                    result = await self._providers[tier].chat(replace(req, model=cfg.model))
                except ProviderError as exc:
                    span.set_attribute(n.ERROR_TYPE, exc.error_type)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    self._tel.record_call(duration_s=time.perf_counter() - t0, error_type=exc.error_type, **common)
                    if exc.error_type in PROVIDER_FAULTS:
                        breaker.record(permit, ok=False)
                    elif exc.error_type == "client_error":
                        breaker.record(permit, ok=True)  # it answered: the request was bad, not the provider
                    raise
                breaker.record(permit, ok=True)
                cost = compute_cost_usd(cfg, result.input_tokens, result.output_tokens,
                                        result.cached_input_tokens, at=sent_at)
                peak = is_peak(cfg, sent_at)
                self._ledger.charge(tenant, cost)
                span.set_attribute(n.GEN_AI_RESPONSE_MODEL, result.model)
                span.set_attribute(n.GEN_AI_USAGE_INPUT_TOKENS, result.input_tokens)
                span.set_attribute(n.GEN_AI_USAGE_OUTPUT_TOKENS, result.output_tokens)
                span.set_attribute(n.GW_COST_USD, cost)
                span.set_attribute(n.GW_PEAK, peak)
                span.set_attribute(n.GW_USAGE_REPORTED, result.usage_reported)
                span.set_attribute(n.GW_CACHED_INPUT_TOKENS, result.cached_input_tokens)
                span.set_attribute(n.GW_TRUNCATED, result.truncated)
        finally:
            breaker.release(permit)  # no-op unless the outcome was never recorded, e.g. the client hung up
        self._tel.record_call(duration_s=time.perf_counter() - t0, input_tokens=result.input_tokens,
                              output_tokens=result.output_tokens, cost_usd=cost,
                              usage_reported=result.usage_reported, **common)
        return TierCall(tier, result, cost, peak_pricing=peak)

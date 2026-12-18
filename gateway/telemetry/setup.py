"""Tracer/meter construction. No globals: each Telemetry owns its providers, which keeps
tests hermetic and lets the eval runner run the app in-process."""
from __future__ import annotations

import os
from typing import Iterable

from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

from ..router.verifier import ESCALATION_REASONS
from . import names as n

CLIENT_ERRORS = frozenset({"client_error", "unsupported_parameter"})
STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}

# Advised by the GenAI conventions for inference duration and time to first chunk.
DURATION_BUCKETS = [0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60]


class Telemetry:
    def __init__(self, *, span_processors: Iterable[SpanProcessor] = (),
                 metric_readers: Iterable[MetricReader] = (),
                 service_name: str = "agent-gateway", from_env: bool = True):
        resource = Resource.create({"service.name": service_name})
        procs = list(span_processors)
        readers = list(metric_readers)
        if from_env and os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            procs.append(BatchSpanProcessor(OTLPSpanExporter()))
            readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=5000))
        if from_env and os.environ.get("GW_OTEL_CONSOLE"):
            procs.append(SimpleSpanProcessor(ConsoleSpanExporter()))

        self.tracer_provider = TracerProvider(resource=resource)
        for p in procs:
            self.tracer_provider.add_span_processor(p)
        self.tracer = self.tracer_provider.get_tracer("agent-gateway")

        views = [
            View(instrument_name=name, aggregation=ExplicitBucketHistogramAggregation(DURATION_BUCKETS))
            for name in (n.METRIC_INFERENCE_DURATION, n.METRIC_TIME_TO_FIRST_CHUNK, n.METRIC_REQUEST_TTFT)
        ]
        self.meter_provider = MeterProvider(resource=resource, metric_readers=readers, views=views)
        meter = self.meter_provider.get_meter("agent-gateway")
        self._op_duration = meter.create_histogram(n.METRIC_INFERENCE_DURATION, unit="s",
                                                   description="GenAI client inference duration")
        self._input_tokens = meter.create_counter(n.METRIC_INPUT_TOKENS, unit="{token}",
                                                  description="Input tokens, cached included")
        self._output_tokens = meter.create_counter(n.METRIC_OUTPUT_TOKENS, unit="{token}",
                                                   description="Output tokens, reasoning included")
        self._cache_read_tokens = meter.create_counter(n.METRIC_CACHE_READ_TOKENS, unit="{token}",
                                                       description="Input tokens served from the provider's cache")
        self._ttfc = meter.create_histogram(n.METRIC_TIME_TO_FIRST_CHUNK, unit="s",
                                            description="Time to the first chunk of a streamed provider response")
        self._request_ttft = meter.create_histogram(n.METRIC_REQUEST_TTFT, unit="s",
                                                    description="Request arrival to the first answer text sent")
        self._requests = meter.create_counter(n.METRIC_REQUESTS, unit="{request}",
                                              description="Gateway requests by tier and outcome")
        # "{USD}" is an annotation, so the Prometheus name is gw_cost_usd_total, not gw_cost_usd_USD_total
        self._cost = meter.create_counter(n.METRIC_COST, unit="{USD}", description="Accumulated cost")

        self._escalations = meter.create_counter(n.METRIC_ESCALATIONS, unit="{request}",
                                                 description="Requests escalated after failed verification")

        self._retries = meter.create_counter(n.METRIC_RETRIES, unit="{retry}", description="Provider calls retried")
        self._failovers = meter.create_counter(n.METRIC_FAILOVERS, unit="{request}",
                                               description="Calls moved to another tier's provider")
        self._breaker_transitions = meter.create_counter(n.METRIC_BREAKER_TRANSITIONS, unit="{transition}",
                                                         description="Circuit breaker state changes")
        self._cache_lookups = meter.create_counter(n.METRIC_CACHE_LOOKUPS, unit="{request}",
                                                   description="Answer cache lookups by result")
        self._cache_saved = meter.create_counter(n.METRIC_CACHE_SAVED, unit="{USD}",
                                                 description="What cache hits cost when first answered")
        self._cache_shadow = meter.create_counter(n.METRIC_CACHE_SHADOW, unit="{check}",
                                                  description="Cache hits re-asked and compared, by result")
        self._breakers: dict = {}
        meter.create_observable_gauge(n.METRIC_BREAKER_STATE, callbacks=[self._observe_breakers],
                                      description="0 closed, 1 half-open, 2 open")

        self._ledger, self._switches, self._tenants = None, None, []
        for name, observe, about in [
            (n.METRIC_BUDGET_LIMIT, self._observe_budget_limit, "Daily budget per tenant"),
            (n.METRIC_BUDGET_SPENT, self._observe_budget_spent, "Spent since 00:00 UTC per tenant"),
            (n.METRIC_SWITCH_ACTIVE, self._observe_switches, "1 while a kill switch is on")]:
            meter.create_observable_gauge(name, callbacks=[observe], description=about)

    def watch_control(self, ledger, switches, tenants: Iterable[str],
                      routes: Iterable[tuple[str, str]]) -> None:
        """Report budgets and switches, and zero the request counters of known tenants so a first burst
        (of errors, above all) is visible to increase(). routes: the (mode, tier) pairs that can occur."""
        self._ledger, self._switches, self._tenants = ledger, switches, list(tenants)
        routes = list(routes)
        for tenant in self._tenants:
            for mode, tier in routes:
                for outcome in ("ok", "error", "client_error"):
                    self._requests.add(0, {n.GW_TIER: tier, n.GW_TENANT: tenant, n.GW_ROUTE_MODE: mode,
                                           n.GW_OUTCOME: outcome})
            for mode in {m for m, _ in routes}:
                self._requests.add(0, {n.GW_TIER: "none", n.GW_TENANT: tenant, n.GW_ROUTE_MODE: mode,
                                       n.GW_OUTCOME: "refused"})
                self._requests.add(0, {n.GW_TIER: "cache", n.GW_TENANT: tenant, n.GW_ROUTE_MODE: mode,
                                       n.GW_OUTCOME: "ok"})
            for tier in {t for _, t in routes}:
                self._cost.add(0, {n.GW_TIER: tier, n.GW_TENANT: tenant})
            self._cache_saved.add(0, {n.GW_TENANT: tenant})
            for reason in ESCALATION_REASONS:
                self._escalations.add(0, {n.GW_VERIFY_RESULT: reason, n.GW_TENANT: tenant})
            for match in ("exact", "semantic"):
                self._cache_lookups.add(0, {n.GW_TENANT: tenant, n.GW_CACHE_RESULT: "hit", n.GW_CACHE_REASON: match})
                for result in ("agree", "disagree"):
                    self._cache_shadow.add(0, {n.GW_TENANT: tenant, n.GW_CACHE_REASON: match,
                                               n.GW_SHADOW_RESULT: result})

    def _observe_budget_limit(self, options) -> list[Observation]:
        return [Observation(limit, {n.GW_TENANT: t}) for t in self._tenants
                if (limit := self._ledger.limit(t)) is not None]

    def _observe_budget_spent(self, options) -> list[Observation]:
        return [Observation(self._ledger.spent(t), {n.GW_TENANT: t}) for t in self._tenants]

    def _observe_switches(self, options) -> list[Observation]:
        active = self._switches.active() if self._switches else {}
        return [Observation(v, {n.GW_SWITCH: name}) for name, v in active.items()]

    def record_refused(self, *, tenant: str, route_mode: str) -> None:
        """Refused before any routing, by a budget or a kill switch. Policy, not an outage."""
        self._requests.add(1, {n.GW_TIER: "none", n.GW_TENANT: tenant, n.GW_ROUTE_MODE: route_mode,
                               n.GW_OUTCOME: "refused"})

    def watch_breakers(self, breakers: dict) -> None:
        """Report each provider's breaker, with zeroed transition counters so the first trip is visible
        to increase() (see teardown/what-broke.md)."""
        self._breakers = breakers
        for provider in breakers:
            for state in STATE_VALUES:
                self._breaker_transitions.add(0, {n.GEN_AI_PROVIDER_NAME: provider, n.GW_BREAKER_STATE: state})

    def watch_reliability(self, providers: Iterable[str], fallbacks: Iterable[tuple[str, str]],
                          retry_errors: Iterable[str], failover_errors: Iterable[str]) -> None:
        """Zero the retry and failover counters, so the first retry or failover after a quiet spell is
        visible to rate() and increase(). fallbacks: (tier, fallback tier) pairs."""
        retry_errors, failover_errors = list(retry_errors), list(failover_errors)
        for provider in providers:
            for error_type in retry_errors:
                self._retries.add(0, {n.GEN_AI_PROVIDER_NAME: provider, n.ERROR_TYPE: error_type})
        for tier, backup in fallbacks:
            for error_type in failover_errors:
                self._failovers.add(0, {n.GW_FAILOVER_FROM: tier, n.GW_FAILOVER_TO: backup, n.ERROR_TYPE: error_type})

    def _observe_breakers(self, options) -> list[Observation]:
        return [Observation(STATE_VALUES[b.state], {n.GEN_AI_PROVIDER_NAME: p}) for p, b in self._breakers.items()]

    def record_breaker_transition(self, provider: str, state: str) -> None:
        self._breaker_transitions.add(1, {n.GEN_AI_PROVIDER_NAME: provider, n.GW_BREAKER_STATE: state})

    def record_retry(self, *, provider: str, error_type: str) -> None:
        self._retries.add(1, {n.GEN_AI_PROVIDER_NAME: provider, n.ERROR_TYPE: error_type})

    def record_failover(self, *, from_tier: str, to_tier: str, error_type: str) -> None:
        self._failovers.add(1, {n.GW_FAILOVER_FROM: from_tier, n.GW_FAILOVER_TO: to_tier, n.ERROR_TYPE: error_type})

    def record_call(self, *, operation: str, provider: str, request_model: str, tier: str, tenant: str,
                    duration_s: float, input_tokens: int = 0, output_tokens: int = 0, cached_input_tokens: int = 0,
                    cost_usd: float = 0.0, usage_reported: bool = True,
                    error_type: str | None = None) -> None:
        """One logical call to a tier, its retries included, as the GenAI conventions define an inference
        call. A request that escalates or fails over makes two."""
        # Metrics attributes stay low-cardinality (no task/run ids; those live on spans only).
        base = {n.GEN_AI_OPERATION_NAME: operation, n.GEN_AI_PROVIDER_NAME: provider,
                n.GEN_AI_REQUEST_MODEL: request_model}
        dur_attrs = dict(base)
        if error_type:
            dur_attrs[n.ERROR_TYPE] = error_type
        self._op_duration.record(duration_s, dur_attrs)
        if error_type is None:
            if usage_reported:
                tokens = {**base, n.GEN_AI_TOKEN_MODALITY: "text"}
                self._input_tokens.add(input_tokens, tokens)
                self._output_tokens.add(output_tokens, tokens)
                self._cache_read_tokens.add(cached_input_tokens, tokens)
                self._cost.add(cost_usd, {n.GW_TIER: tier, n.GW_TENANT: tenant})

    def record_request(self, *, tier: str, tenant: str, route_mode: str, usage_reported: bool = True,
                       error_type: str | None = None, escalation_reason: str | None = None) -> None:
        """One client request, however many provider calls it took. tier is the one that answered."""
        if error_type in CLIENT_ERRORS:
            outcome = "client_error"  # the caller's fault: keep it out of availability SLIs
        else:
            outcome = "error" if error_type else ("ok" if usage_reported else "ok_usage_unreported")
        if escalation_reason:
            self._escalations.add(1, {n.GW_VERIFY_RESULT: escalation_reason, n.GW_TENANT: tenant})
        self._requests.add(1, {n.GW_TIER: tier, n.GW_TENANT: tenant, n.GW_ROUTE_MODE: route_mode,
                               n.GW_OUTCOME: outcome})

    def record_cache(self, *, tenant: str, result: str, reason: str, saved_usd: float = 0.0) -> None:
        self._cache_lookups.add(1, {n.GW_TENANT: tenant, n.GW_CACHE_RESULT: result, n.GW_CACHE_REASON: reason})
        if saved_usd:
            self._cache_saved.add(saved_usd, {n.GW_TENANT: tenant})

    def record_shadow(self, *, tenant: str, match: str, result: str) -> None:
        self._cache_shadow.add(1, {n.GW_TENANT: tenant, n.GW_CACHE_REASON: match, n.GW_SHADOW_RESULT: result})

    def record_time_to_first_chunk(self, seconds: float, *, provider: str, request_model: str) -> None:
        self._ttfc.record(seconds, {n.GEN_AI_OPERATION_NAME: "chat", n.GEN_AI_PROVIDER_NAME: provider,
                                    n.GEN_AI_REQUEST_MODEL: request_model})

    def record_request_ttft(self, seconds: float, *, tier: str, tenant: str, route_mode: str, cache: str) -> None:
        self._request_ttft.record(seconds, {n.GW_TIER: tier, n.GW_TENANT: tenant, n.GW_ROUTE_MODE: route_mode,
                                            n.GW_CACHE_RESULT: cache})

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()

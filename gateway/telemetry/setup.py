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

from . import names as n

CLIENT_ERRORS = frozenset({"client_error", "unsupported_parameter"})
STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}

DURATION_BUCKETS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92]
TTFC_BUCKETS = [0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60]  # advised by the GenAI conventions
TOKEN_BUCKETS = [1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864]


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
            View(instrument_name=n.METRIC_OPERATION_DURATION,
                 aggregation=ExplicitBucketHistogramAggregation(DURATION_BUCKETS)),
            View(instrument_name=n.METRIC_TOKEN_USAGE,
                 aggregation=ExplicitBucketHistogramAggregation(TOKEN_BUCKETS)),
            View(instrument_name=n.METRIC_TIME_TO_FIRST_CHUNK,
                 aggregation=ExplicitBucketHistogramAggregation(TTFC_BUCKETS)),
            View(instrument_name=n.METRIC_REQUEST_TTFT,
                 aggregation=ExplicitBucketHistogramAggregation(TTFC_BUCKETS)),
        ]
        self.meter_provider = MeterProvider(resource=resource, metric_readers=readers, views=views)
        meter = self.meter_provider.get_meter("agent-gateway")
        self._op_duration = meter.create_histogram(n.METRIC_OPERATION_DURATION, unit="s",
                                                   description="GenAI client operation duration")
        self._token_usage = meter.create_histogram(n.METRIC_TOKEN_USAGE, unit="{token}",
                                                   description="Input/output tokens per call")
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

    def _observe_breakers(self, options) -> list[Observation]:
        return [Observation(STATE_VALUES[b.state], {n.GEN_AI_PROVIDER_NAME: p}) for p, b in self._breakers.items()]

    def record_breaker_transition(self, provider: str, state: str) -> None:
        self._breaker_transitions.add(1, {n.GEN_AI_PROVIDER_NAME: provider, n.GW_BREAKER_STATE: state})

    def record_retry(self, *, provider: str, error_type: str) -> None:
        self._retries.add(1, {n.GEN_AI_PROVIDER_NAME: provider, n.ERROR_TYPE: error_type})

    def record_failover(self, *, from_tier: str, to_tier: str, error_type: str) -> None:
        self._failovers.add(1, {n.GW_FAILOVER_FROM: from_tier, n.GW_FAILOVER_TO: to_tier, n.ERROR_TYPE: error_type})

    def record_call(self, *, operation: str, provider: str, request_model: str, tier: str, tenant: str,
                    duration_s: float, input_tokens: int = 0, output_tokens: int = 0,
                    cost_usd: float = 0.0, usage_reported: bool = True,
                    error_type: str | None = None) -> None:
        """One provider call. A request that escalates makes two."""
        # Metrics attributes stay low-cardinality (no task/run ids; those live on spans only).
        base = {n.GEN_AI_OPERATION_NAME: operation, n.GEN_AI_PROVIDER_NAME: provider,
                n.GEN_AI_REQUEST_MODEL: request_model}
        dur_attrs = dict(base)
        if error_type:
            dur_attrs[n.ERROR_TYPE] = error_type
        self._op_duration.record(duration_s, dur_attrs)
        if error_type is None:
            if usage_reported:
                self._token_usage.record(input_tokens, {**base, n.GEN_AI_TOKEN_TYPE: "input"})
                self._token_usage.record(output_tokens, {**base, n.GEN_AI_TOKEN_TYPE: "output"})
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

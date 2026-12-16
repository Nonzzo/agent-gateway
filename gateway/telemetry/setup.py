"""Tracer/meter construction. No globals: each Telemetry owns its providers, which keeps
tests hermetic and lets the eval runner run the app in-process."""
from __future__ import annotations

import os
from typing import Iterable

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

from . import names as n

DURATION_BUCKETS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92]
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
        ]
        self.meter_provider = MeterProvider(resource=resource, metric_readers=readers, views=views)
        meter = self.meter_provider.get_meter("agent-gateway")
        self._op_duration = meter.create_histogram(n.METRIC_OPERATION_DURATION, unit="s",
                                                   description="GenAI client operation duration")
        self._token_usage = meter.create_histogram(n.METRIC_TOKEN_USAGE, unit="{token}",
                                                   description="Input/output tokens per call")
        self._requests = meter.create_counter(n.METRIC_REQUESTS, unit="{request}",
                                              description="Gateway requests by tier and outcome")
        # "{USD}" is an annotation, so the Prometheus name is gw_cost_usd_total, not gw_cost_usd_USD_total
        self._cost = meter.create_counter(n.METRIC_COST, unit="{USD}", description="Accumulated cost")

    def record_call(self, *, operation: str, provider: str, request_model: str, tier: str, tenant: str,
                    route_mode: str, duration_s: float, input_tokens: int = 0, output_tokens: int = 0,
                    cost_usd: float = 0.0, usage_reported: bool = True,
                    error_type: str | None = None) -> None:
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
        outcome = "error" if error_type else ("ok" if usage_reported else "ok_usage_unreported")
        self._requests.add(1, {n.GW_TIER: tier, n.GW_TENANT: tenant, n.GW_ROUTE_MODE: route_mode,
                               n.GW_OUTCOME: outcome})

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()

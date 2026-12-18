# The SLO pack on LiteLLM

The vendor-neutral half of the SLO pack is meant to work on any gateway that emits OpenTelemetry GenAI
metrics. This demo puts that claim to the test with [LiteLLM](https://github.com/BerriAI/litellm), a widely
used open-source gateway, version 1.114.1 (the newest release on 2026-12-18).

```
make up
make litellm-demo
```

It starts LiteLLM in Docker (port 4000, [config.yaml](config.yaml)) and the fake upstream (port 8101), runs
the [reference agent](../../agents/README.md) through LiteLLM for about 3 minutes (healthy, then agent faults,
then model errors), shows what reached Prometheus, and stops everything. Free: the model and tools are fake.
To look around while it runs, it's under service `litellm` in Jaeger and `job="litellm"` in Prometheus.

## What works as is

- **Agent SLOs** (task success, runaway, tool errors) work unchanged: the agent emits those metrics, not the
  gateway. The demo's agent-fault phase reads 80% success, 20% loops and 30% failed tool calls, the same as
  through this repo's gateway.
- **Traces**: LiteLLM joins the agent's trace through the W3C `traceparent` header, so one task shows the
  agent's spans and LiteLLM's in one trace.

## What doesn't, and the bridge

LiteLLM emits an older version of the GenAI conventions than the one the pack is written against
(open-telemetry/semantic-conventions-genai at be91a29, 2026-12-18):

| | LiteLLM 1.114.1 | Current conventions, and the SLO pack |
|---|---|---|
| model call duration | `gen_ai.client.operation.duration` | `gen_ai.client.inference.duration` |
| time to first token | `gen_ai.server.time_to_first_token` | `gen_ai.client.inference.time_to_first_chunk` |
| `error.type` | exception class: `InternalServerError`, `RateLimitError`, `BadRequestError`... | the conventions leave values to each instrumentation; the pack uses `server_error`, `rate_limit`, `client_error`... |

So out of the box, the pack's model-call SLOs see nothing from LiteLLM. The fix is in the OTel Collector,
where telemetry from different sources should be normalized anyway: `transform/litellm` in
[deploy/otel-collector.yaml](../otel-collector.yaml) copies the two metrics to the current names and maps
LiteLLM's exception classes onto the pack's error types (a class it doesn't know keeps its name and counts as
a provider fault: loud rather than hidden). It only touches `service.name="litellm"`, and keeps the originals
for LiteLLM's own dashboards.

## Things to know about LiteLLM's telemetry

- **Metrics are off by default.** They need `LITELLM_OTEL_V2=true`, `LITELLM_OTEL_INTEGRATION_ENABLE_METRICS=true`
  and the `otel` callback.
- **Its default metric attributes are per request.** Without an `include_list` (in [config.yaml](config.yaml)),
  every request gets its own time series: a cardinality problem, and `rate()` has nothing to work with.
- **Histogram buckets are the SDK defaults** (0, 5, 10, 25... meant for milliseconds) where the conventions
  advise 0.01 to 60 seconds. Every call under 5 s lands in one bucket, so LiteLLM's p50 and p95 are guesses.
  The pack's 5-second first-token SLO still works, because 5 happens to be a boundary. A Collector can't fix
  buckets after the fact; LiteLLM would have to set them.
- **One data point per request, after its retries.** That is what the conventions ask for. This repo's gateway
  records one per attempt instead, so the same SLO measures different things on the two (see
  [what-broke](../../teardown/what-broke.md)).
- **It retries with backoff.** In the model-error phase each failed task took about 4.8 s before the agent
  heard about it.
- **Metrics are exported every 60 s by default**; the demo sets `OTEL_METRIC_EXPORT_INTERVAL=5000`.

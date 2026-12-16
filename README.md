# agent-gateway

A cost-aware LLM routing gateway, the eval harness that proves it works, and an agent SLO pack
that shows how to run it. Build, measure, operate.

**Status: week 1 of 4.** Gateway skeleton, provider adapters (OpenAI-compatible, Anthropic, mock),
OTel traces and metrics, cost accounting, fixed-tier baselines, and the eval runner. Routing,
breakers, cache, and SLOs are stubbed by directory and land in weeks 2-4.

## Quickstart (no API keys needed)

```bash
python3 -m venv .venv && source .venv/bin/activate   # Python 3.10+
pip install -e ".[dev]"
make test
make baseline-mock        # both baselines through the full pipeline, in-process
```

`baseline-mock` uses the **mock oracle**: a deterministic fake provider that answers correctly
with a probability set per tier and declared difficulty. It proves the harness, accounting, and
telemetry work. **Its numbers are not results**, and every report flags them.

## Real baselines

```bash
cp config/gateway.example.yaml config/gateway.yaml   # set models, and prices from the provider price pages
cp .env.example .env                                  # API keys
export GW_CONFIG=config/gateway.yaml
make verify                                           # one live request per tier; fix anything it flags first
make serve                                            # gateway on :8000

python -m evals.runner run --route frontier_only --label frontier-only --split holdout --k 5
python -m evals.runner run --route small_only    --label small-only    --split holdout --k 5
python -m evals.runner report --csv evals/results/points.csv
python -m evals.runner measure-difficulty --rollouts evals/results/small-only.rollouts.jsonl
```

Negative prices in the config are placeholders and the gateway refuses to start with them, so a
half-edited config can't report $0 costs. Responses with no token usage are flagged
(`usage_reported=false`) instead of silently counted as free.

## Provider notes (checked against provider docs 2026-12-14)

- **Anthropic:** the adapter sends `anthropic-version: 2026-10-21`, which rejects `temperature`,
  `top_p`, and `top_k`, so the gateway refuses them up front (HTTP 400, `unsupported_parameter`).
  Claude Opus 5.5 always thinks; set depth with `extra_body.output_config.effort` and leave room in
  `default_max_tokens`, which covers thinking plus answer. Thinking blocks are dropped from the answer.
- **DeepSeek:** use API ids (`deepseek-flash`, `deepseek-v4-pro`), not display names. Thinking is on
  by default; disable it with `extra_body.thinking.type: disabled`. Prices have peak/off-peak tariffs,
  and automatic context caching bills hits at a much lower rate (`price_in_cached_per_mtok`).
- **Cross-provider comparisons:** tokenizers differ, so compare cost per success, never raw token counts.
- `input_tokens` always means all prompt tokens; cache hits are tracked separately and billed at the
  cached price. Truncation at `max_tokens` is flagged per rollout (`truncated_rate`), never scored silently.

## Observability

```bash
make up    # gateway + OTel Collector + Jaeger + Prometheus + Grafana (deploy/docker-compose.yml)
```

Traces: `gateway.request` (root) -> `chat {model}` (provider call). Metrics: `gen_ai.client.token.usage`,
`gen_ai.client.operation.duration`, `gw.requests`, `gw.cost.usd`. The Collector's Prometheus exporter
adds unit/type suffixes; the resulting Prometheus series are `gen_ai_client_token_usage_*`,
`gen_ai_client_operation_duration_seconds_*`, `gw_requests_total`, and `gw_cost_usd_total`.

The OTel GenAI semantic conventions are still in Development status. Every `gen_ai.*` name lives in
`gateway/telemetry/names.py`; re-verify them against the upstream repo before publishing and record
the version here: **verified against: _(fill in)_**. Run/task ids go on spans only, never on metrics
(cardinality); a test enforces this.

## Layout

```
gateway/   api, router, providers (openai_compat, anthropic, mock), telemetry, cost, config
           cache/ and budgets/ are week 3 / week 2 stubs
evals/     tasks/ (generator + family_a.jsonl), runner/ (checks, stats, run, report, cli)
deploy/    Dockerfile, compose, collector, prometheus, grafana datasources
agents/ slo/ chaos/   week 4 stubs      teardown/   what-broke.md template
```

## Eval design notes

- Family A: 144 synthetic schema-bound tasks (sentiment, invoice extraction, arithmetic, SLA credits,
  log triage, ledger reconciliation) with deterministic checks. Tests recompute the last three kinds'
  reference answers from the prompt text; dev/holdout split balanced per (family, difficulty). Tune on dev, report on holdout.
- Declared difficulty is a placeholder. `measure-difficulty` derives it from small-model pass rate.
- k rollouts per task; the unit of independence is the task, so CIs bootstrap over tasks.
- Cost per success = total cost of *all* rollouts / successes (failures still cost money).
- HTTP failures count as failed rollouts and surface as `error_rate`; nothing is dropped.
- Families B (tool use, state-based checks) and C (code with unit tests) are next, and the
  synthetic Family A should be supplemented with realistic workloads before publishing conclusions.

## What is and isn't verified

- Verified by tests: config/price validation, both provider adapters against mocked HTTP (including
  429/5xx/529/timeout mapping and missing-usage detection), routing headers, span and metric
  attributes, error mapping, eval checkers, stats, end-to-end baselines, run reproducibility.
  Also smoke-tested over a real uvicorn server, and with an unreachable OTLP endpoint.
- Verified by running it (2026-12-16, mock traffic): `deploy/docker-compose.yml` end to end, with the
  Prometheus cost total matching the eval runner's total per tier.
- Verified live (2026-12-16): the DeepSeek adapter, with traces and metrics reaching the stack, and the
  Anthropic adapter with Claude Haiku 4.5 and 5.5.
- **Not verified:** a live Claude Opus 5.5 call.

## Roadmap

| Week | Adds |
|---|---|
| 2 | Heuristic router + escalation on schema/verifier failure, per-provider breakers and retries/backoff, failover, per-tenant budgets, kill switches. Router regret and first cost/success curve on holdout. |
| 3 | Partitioned semantic cache, bypass rules, cache red-team set, shadow verification, streaming + TTFT. |
| 4 | SLO specs and burn-rate alerts, dashboards, runbooks, chaos tests, teardown write-up. |

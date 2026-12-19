# agent-gateway

A cost-aware LLM routing gateway, the eval harness that proves it works, and an agent SLO pack
that shows how to run it. Build, measure, operate.

**Start with the [teardown](teardown/README.md):** what the measurements and failure experiments showed, and what to
check in your own system. Every failure behind it, with cause and fix, is in the [failure log](teardown/what-broke.md).
Short on time? Read the [one-page case study](teardown/case-study.md).

**Status:** the gateway, eval harness, answer cache, SLO pack, chaos experiments and LiteLLM demo are built.
Measured with real models: accuracy, cost and the router (Claude Haiku 5.5, deepseek-flash). Outages, alerts and
agents were tested with fake ones.

## Routes

Chosen per request with the `x-gw-route` header.

| Route | What it does |
|---|---|
| `small_only`, `small_thinking_only`, `frontier_only` | Fixed tiers: the control groups |
| `routed` | Calculation wording or number-heavy prompts go to the strong tier, everything else to the cheap one |

In `routed` mode, a cheap answer that is empty, truncated, or not the JSON asked for in `response_format`
is retried on the strong tier, and the response bills both calls. These checks can't catch a well-formed
wrong answer. Thresholds live under `router:` in the config; tune them on the dev split only.

## When a provider fails

| Step | Behaviour (defaults; set under `reliability:`) |
|---|---|
| Retry | Timeouts, 429s, 5xx and unreadable responses: up to 3 attempts, exponential backoff with jitter. Honours `Retry-After` up to 8 s. No new retry once a tier has used 30 s |
| Breaker | One per `provider_name`. Opens when at least half of 5 or more calls in 60 s failed; after 30 s a single probe decides whether it closes |
| Failover | `routed` mode only, to the tier's `fallback`. Bad keys and empty balances fail over without retrying |

Fixed routes retry but never fail over: they are the control groups, so they must not switch models. With the
breaker open they return 503 and `Retry-After`, unless `breaker.without_fallback` is `try`: then requests with nothing
to fail over to are still sent, retries included, and only the breaker's own probes decide when it closes. The `gw` block reports `retries`, `failover_from` and
`failover_reason`. Breaker state is in memory, so each gateway replica keeps its own.

## Budgets and kill switches

List tenants in the config and every other `x-gw-tenant` is refused. The header is taken at its word, so put
authentication in front before trusting it. Each tenant can have:

- `daily_budget_usd`: past it, requests get a 429 until 00:00 UTC. Cost is known only after a call, so requests
  already in flight can overshoot slightly.
- `degrade_at`: from this share of the budget, `routed` requests all use the cheap tier.

Set `GW_ADMIN_TOKEN` to turn on the admin API (`Authorization: Bearer ...`). `GET /admin/status` shows switches,
breakers and spend. `PATCH /admin/switches` changes only the fields you send:

| Switch | Effect |
|---|---|
| `stop_all` | Refuse every request |
| `disabled_providers` | Never call these. `routed` fails over; fixed routes get a 503 |
| `force_tier` | Send all `routed` requests to one tier (`null` turns it off) |
| `blocked_tenants` | Refuse these tenants |
| `cache_off` | Serve nothing from the answer cache and store nothing in it |

Spend and switches live in the SQLite file at `state_path`, so a restart can't reset them. Processes on one host
share it; replicas on different hosts would each count their own spend.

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
  by default; disable it with `extra_body.thinking.type: disabled`. Peak prices are double, set with `peak:` per
  tier: 01:00-04:00 and 06:00-10:00 UTC on weekdays, except Chinese public holidays, which you list yourself.
  Their docs don't say whether a request is priced by its start or end; the gateway uses the start,
  and automatic context caching bills hits at a much lower rate (`price_in_cached_per_mtok`).
- **Cross-provider comparisons:** tokenizers differ, so compare cost per success, never raw token counts.
- `input_tokens` always means all prompt tokens; cache hits are tracked separately and billed at the
  cached price. Truncation at `max_tokens` is flagged per rollout (`truncated_rate`), never scored silently.

## Observability

```bash
make up    # gateway + OTel Collector + Jaeger + Prometheus + Grafana (deploy/docker-compose.yml)
```

Traces: `gateway.request` (root) -> `route.decide` -> `chat {model}` -> `verify` -> `chat {model}` if it
escalates. Metrics: `gen_ai.client.inference.duration`, `gen_ai.client.inference.usage.input_tokens`,
`.output_tokens` and `.cache_read.input_tokens`, `gw.requests` (one per
client request), `gw.cost.usd`, `gw.escalations`, `gw.retries`, `gw.failovers`, `gw.breaker.state` (0 closed,
1 half-open, 2 open), `gw.breaker.transitions`, `gw.budget.spent.usd`, `gw.budget.limit.usd`,
`gw.switch.active`, and for streams `gen_ai.client.inference.time_to_first_chunk` and
`gw.request.time_to_first_token` (see Streaming). Budget and switch refusals count as `gw.outcome="refused"`, not as errors. The Collector's Prometheus exporter
adds unit/type suffixes; the resulting Prometheus series include `gen_ai_client_inference_duration_seconds_*`,
`gen_ai_client_inference_usage_input_tokens_total`, `gw_requests_total`, and `gw_cost_usd_total`.

The OTel GenAI semantic conventions are still in Development status. Every `gen_ai.*` name lives in
`gateway/telemetry/names.py`; re-verify them against the upstream repo before publishing and record
the version here: **verified against open-telemetry/semantic-conventions-genai `main` at e07e65d27b66
(2026-12-16), checked 2026-12-17; none of the names used here is deprecated there**. The agent names were checked
2026-12-18 at be91a29. Run/task ids go on spans only, never on metrics
(cardinality); a test enforces this.

A request carrying a W3C `traceparent` header joins the caller's trace, so an agent's task, its gateway
requests and the provider calls under them show up as one trace. The reference agent does this
([agents/README.md](agents/README.md)).

## Streaming

`"stream": true` returns OpenAI-style server-sent events (`chat.completion.chunk`, then `data: [DONE]`). The
last chunk before `[DONE]` has empty `choices`, the `usage`, and the `gw` block.

- **Retries and failover still apply until the first answer text is sent.** Reasoning chunks aren't sent, so
  an error while a model is still thinking is retried. If nothing can be sent, the client gets a normal HTTP
  error. After the first text, an error ends the stream with a `data: {"error": {...}}` event, since the 200
  has gone out, and counts as a failed request.
- **No escalation** in `routed` mode: the client is reading the first answer as it is written.
- **Cache:** hits stream as one chunk; streamed answers are stored once complete and usable.
- **A client that leaves mid-stream** frees its breaker slot and is recorded as `client_cancelled`. The
  provider may still bill for that call, and the gateway can't see the cost.
- **Time to first token, two ways.** `gen_ai.client.inference.time_to_first_chunk` (GenAI conventions) runs
  per provider call from before the first attempt to the first chunk of output, reasoning included.
  `gw.request.time_to_first_token` runs from the request reaching the gateway to the first answer text
  sent, which is what a user waits for; it is the one to put an SLO on. Both are in the `gw` block as
  `provider_ttfc_ms` and `ttft_ms`. On thinking models the gap between them is time spent thinking.
- `python -m evals.runner run ... --stream` records time to first token per rollout, and `report` adds a table.

## Answer cache

Off unless `cache: {enabled: true}` is in the config. Start the embedding service with
`make embeddings EMBED_MODEL=nomic-embed-text` (Ollama in Docker, capped at 4 threads; see
`teardown/what-broke.md`). Every response says what the cache did in `gw.cache`.

- **Partitions.** An answer is reused only for the same tenant, `x-gw-tool-scope` header, route mode,
  `response_format`, `max_tokens` and earlier messages (system prompt included). Only the last question may differ.
- **Strictness.** `off`, `exact` (same text after folding case, spaces and end punctuation) or `semantic`
  (a similar question, at `threshold`, that also passes the guard). Set it in `cache.strictness`, per tenant
  (`cache: exact`) or per request (`x-gw-cache`). Each can only make it stricter.
- **Guard.** Embeddings miss changed specifics: "How much does Ada owe Chidi?" and "How much does Chidi owe
  Ada?" score 0.99. `gateway/cache/guard.py` rejects a match when numbers, IDs, names, their order, negation,
  opposites, environments, units, formats or a single content word differ.
- **Skipped both ways:** requests that ask for an action (they start with a verb such as delete, send or
  deploy), time-sensitive questions (today, latest, weather...), `temperature` above 0, and turns that don't
  end with a user message. The patterns are config.
- **Stored only if usable:** not cut off, not empty, and valid JSON when `response_format` asks for it.
- **Kept in memory:** a restart empties it, `DELETE /admin/cache` clears it, and the `cache_off` switch stops it.
- **Metrics:** `gw.cache.lookups` (by result and reason) and `gw.cache.saved.usd` (what hits cost when first
  answered). Hits count in `gw.requests` with `tier="cache"`.
- **Eval runs bypass it** (`x-gw-cache: off`) unless `--cache` is given, so the k rollouts stay independent.
- **Shadow checks.** After a sampled hit is served (`shadow.sample_rate`, default 5%), the gateway asks the
  model that gave the cached answer again and compares the two answers: same text, equal JSON, or embedding
  similarity at `shadow.answer_threshold`. Read the rate, not single checks (numbers below). Checks run after
  the response, through the normal retries and breakers. They are charged to a `cache-shadow` ledger entry with
  their own `shadow.daily_budget_usd`, never to the tenant. `GET /admin/cache/shadow` shows counts and the
  latest disagreements with both answers; `gw.cache.shadow.checks` counts them by match and result.
  nomic-embed-text reads at most 2,048 tokens, so for longer answers only the start is compared.

Measured on the dev split of `evals/cache/pairs.yaml` (handwritten traps and rewordings):

```
python -m evals.cache.measure --model nomic-embed-text-t4 --split dev
```

| Dev split, nomic-embed-text, threshold 0.92 | False hits on 40 traps | Hits on 24 rewordings |
|---|---|---|
| Similarity alone | 45.0% | 66.7% |
| Similarity and guard | 2.5% | 58.3% |

all-minilm and bge-m3 do the same with the guard (2.5% false hits), keeping 50% of rewordings at 0.92.
nomic-embed-text keeps the most and takes about 20 ms per lookup. The traps are deliberately hard and I wrote
both them and the guard's rules, so these rates compare designs; they don't predict real traffic.
The one trap left on dev is "API gateway depends on auth service" vs the reverse: no rule here sees it.

`python -m evals.cache.shadow_calibrate --split dev` measures whether comparing answers can tell the traps
from rewordings and from the model's own variation, using real answers through a running gateway (cache off).
With deepseek-flash (182 calls, $0.035) and nomic-embed-text:

| Answer threshold | Flags the same question asked twice | Flags true rewordings | Flags traps |
|---|---|---|---|
| 0.80 | 1.6% | 4.2% | 12.5% |
| **0.85 (default)** | 1.6% | 12.5% | 37.5% |
| 0.90 | 10.9% | 37.5% | 60.0% |

So one check misses most wrong hits, and the rate is the signal. Right hits on reworded questions are flagged
about 12.5% of the time (mostly "I don't have enough information" answers worded differently), so that, not
the exact-hit rate, is the baseline for semantic hits. It rests on 24 pairs, so treat it as rough.

## SLO pack

`slo/` holds SLO specs in Sloth format, the Prometheus burn-rate rules generated from them, a few
hand-written alerts (tenant spend, kill switch left on, breaker stuck open), `promtool` unit tests and
three Grafana dashboards generated from code.
One layer is vendor-neutral, built only on OpenTelemetry GenAI metrics: model calls, and agents (task success,
runaway loops, tool errors). The other uses this gateway's own.
`make slo` regenerates the rules, `make slo-check` validates them and runs the tests, and the compose
stack's Prometheus loads them. Every alert links to a runbook in [slo/runbooks/](slo/runbooks/README.md):
what it means, what to check, likely causes and the kill switch or config change that fixes each.
`make dashboards` regenerates the dashboards. Details in [slo/README.md](slo/README.md).

## Chaos experiments

`make chaos EXP=provider-errors` (or `provider-errors-try`, `failover`, `slow-first-token`) injects a fault through a fake
OpenAI-compatible upstream, records when each alert fired, runs the runbook's first checks, removes the fault
and records when the page cleared. Every model is fake, so a run is free. From the first runs:

| Experiment | Clients saw | Fired after the fault | Cleared after the fix |
|---|---|---|---|
| 60% of calls fail, no failover | 72% errors | ticket 1m 10s, page 2m 10s | page 30m 23s |
| same, with `breaker.without_fallback: try` | 20% errors | ticket and page 1m 30s | not measured |
| half the streams 6 s slow | p95 first token 7.7 s | ticket 1m 40s, page 12m 51s | page 1m 00s |
| every call fails, failover on | no errors | ticket 1m 20s, no page | |

`make breaker-compare` runs both breaker settings side by side in about 2 minutes, without the stack.
Why the breaker made 60% failures a 72% outage, and why the page outlived the incident by 30 minutes:
[chaos/README.md](chaos/README.md).

## The SLO pack on LiteLLM

`make litellm-demo` runs the reference agent through [LiteLLM](https://github.com/BerriAI/litellm) 1.114.1
instead of this gateway. The agent SLOs work unchanged and LiteLLM joins the agent's traces, but its model-call
metrics follow an older version of the GenAI conventions, so the pack saw nothing from them until a small
Collector bridge copied them to the current names and mapped its error types. Details and what else to know
about LiteLLM's telemetry: [deploy/litellm/README.md](deploy/litellm/README.md).

## Layout

```
gateway/   api, router, providers (openai_compat, anthropic, mock), telemetry, cost, config
           reliability/ (retries, breakers, failover), control/ (budgets, kill switches), cache/ (answer cache)
evals/     tasks/ (generator + family_a.jsonl), runner/ (checks, stats, run, report, cli), cache/ (red-team set)
deploy/    Dockerfile, compose, collector (with the LiteLLM bridge), prometheus, grafana provisioning, litellm/
slo/       SLO specs, generated rules, ops alerts, promtool tests, runbooks, dashboards
chaos/     fake upstream with switchable faults, experiment runner (timelines in chaos/results/)
agents/    reference agent: tool-using, emits the GenAI agent metrics (make agent)
teardown/  README.md (findings), case-study.md (one page), what-broke.md (failure log)
```

## Eval design notes

- Family A: 144 synthetic schema-bound tasks (sentiment, invoice extraction, arithmetic, SLA credits,
  log triage, ledger reconciliation) with deterministic checks. Tests recompute the last three kinds'
  reference answers from the prompt text; dev/holdout split balanced per (family, difficulty). Tune on dev, report on holdout.
- Declared difficulty is a placeholder. `measure-difficulty` derives it from small-model pass rate.
- k rollouts per task; the unit of independence is the task, so CIs bootstrap over tasks.
- Cost per success = total cost of *all* rollouts / successes (failures still cost money).
- That still treats a failure as nearly free, so `report --failure-cost 0.01` adds model cost plus failure
  rate x the cost of putting a failure right. `regret` compares a routed run with the best tier per task.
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
| 3 | Done: partitioned cache, skip rules, red-team set, shadow checks, streaming + time to first token. |
| 4 | Done: SLO specs, burn-rate alerts, runbooks, dashboards, provider chaos tests, reference agent with fault modes, agent SLOs, LiteLLM demo, per-call inference metrics, teardown write-up, one-page case study. Next: demo video. |

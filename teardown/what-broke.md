# What broke (append as you go; this becomes the most credible section of the teardown)

Format per entry: date | what you expected | what happened | root cause | fix | how you'd detect it in prod


## 2026-12-16 | A burst of requests was invisible to `increase()`

- **Expected:** `increase(gw_requests_total[5m])` shows about 180 small-tier requests after a 180-request run.
- **Happened:** it returned 0 for the small tier and about 132 of 180 for the frontier tier.
- **Root cause:** an OTel counter does not exist until its first `add()`. The small-tier burst finished
  between exports, so Prometheus first saw the series already at 180 and had no earlier value to subtract.
- **Fix:** breaker and request counters now start at zero for every configured provider and tenant. A burst of 8
  requests then showed up in full. The zeros must be exported and scraped first, so a burst in roughly the first
  10 seconds after startup can still be missed.
- **Detecting it in prod:** compare the raw counter with `increase()` after a deploy. It matters most for
  error counters: a burn-rate alert would miss the first burst of errors.

## 2026-12-16 | The first benchmark was too easy to justify a router

- **Expected:** the small model fails enough tasks for routing to matter.
- **Happened:** `deepseek-flash` without thinking passed 96% of the dev split (36 tasks, k=5). The holdout also
  had two duplicate prompts, and all four of its medium sentiment tasks shared one template.
- **Root cause:** difficulty was declared, never measured, and templates were reused across "independent" tasks.
- **Fix:** one distinct sentence per sentiment task, plus SLA-credit, log-triage, and ledger tasks whose
  answers are recomputed from the prompt in tests. The same model now passes 75% of dev (72 tasks, k=5).
  With thinking on it passed 72 of 72 (k=1), so the hard tasks are solvable.
- **Detecting it in prod:** measure the cheap model's pass rate on a workload before building routing for it.

## 2026-12-16 | The router worked and barely saved anything

- **Expected:** sending simple requests to the cheap model cuts cost noticeably at equal quality.
- **Happened:** on dev (72 tasks, k=5) the router kept 100% success and sent 39% of requests to the cheap
  model, but cost only 2% less than always using Claude Haiku 5.5, which is within run-to-run noise.
- **Root cause:** Haiku 5.5 decides how much to think, so on simple tasks it already costs about the same as
  `deepseek-flash` ($0.000011 vs $0.000009 for sentiment). The money goes on hard tasks, which need the strong
  model anyway. Picking the best tier per task with hindsight would save 26% on dev.
- **Fix:** open. The saving depends on the price gap between tiers, so measure that gap first.
- **Detecting it in prod:** compare cost per request by tier on the same traffic before building a router.

## 2026-12-16 | An empty account balance looked like a bad request

- **Expected:** provider-side problems are told apart from client mistakes.
- **Happened:** Anthropic reports "credit balance is too low" as HTTP 400 `invalid_request_error`, so the gateway
  filed it under `client_error`. Failover would have ignored it and availability metrics would have hidden it.
- **Root cause:** errors were classified by status code alone.
- **Fix:** 401, 402, 403 and that message now map to `account_error`, which skips retries and fails over.
- **Detecting it in prod:** alert on `error_type="account_error"`. One is enough: it never fixes itself.

## 2026-12-16 | Failover hid the retries that came before it

- **Expected:** the response's `retries` field counts every retry made for the request.
- **Happened:** in an outage drill it said 0 after two retries and a failover. Unit tests had passed.
- **Root cause:** only the tier that answered reported its retries; the failed tier's count was dropped.
- **Fix:** the count travels with the error, and the failover test now checks it.
- **Detecting it in prod:** compare `gw_retries_total` with the retries reported in responses.

## 2026-12-16 | A kill switch looked on after it was off

- **Expected:** `gw_switch_active` shows the current state of each switch.
- **Happened:** for minutes after a restart, Prometheus also showed the stopped gateway's last values.
- **Root cause:** each process reports under its own instance id, and the Collector's Prometheus exporter keeps
  a silent series for 5 minutes by default.
- **Fix:** `metric_expiration: 30s`. A stopped gateway's series were gone when checked 45 seconds later.
- **Detecting it in prod:** alert when more instances report metrics than are running.

## 2026-12-17 | Looking in the cache took longer than some model calls

- **Expected:** embedding a short prompt with a 45 MB local model takes a few milliseconds.
- **Happened:** each lookup took about 630 ms on an idle 15-core Mac. Pinning the container to four cores made
  it 2.5 to 5 seconds.
- **Root cause:** Ollama started one thread per core and the threads spent their time waiting on each other.
  Pinning cores left the same 15 threads fighting over four.
- **Fix:** `make embeddings` creates a copy of the model capped at 4 threads. Lookups now take 5 to 8 ms.
- **Detecting it in prod:** time the cache lookup separately from the model call and alert on its p95.

## 2026-12-17 | No similarity threshold makes the cache safe

- **Expected:** a high enough threshold rejects questions that need a different answer.
- **Happened:** on dev (40 traps, 24 true rewordings) every one of the three embedding models still accepted 5%
  of the traps at 0.99, where it caught at most 25% of the rewordings. "How much does Ada owe Chidi?" and
  "How much does Chidi owe Ada?" score 0.987 to 0.993.
- **Root cause:** embeddings measure what a question is about. Swapped names, IDs and dates barely move them.
- **Fix:** similarity only proposes a match; `gateway/cache/guard.py` must approve it. With nomic-embed-text at
  0.92, dev false hits fell from 45% to 2.5%, and hits on rewordings from 66.7% to 58.3%.
- **Detecting it in prod:** answer a sample of cache hits again with the model and compare (shadow checks).

## 2026-12-17 | The guard passed every trap and still let a wrong answer through

- **Expected:** with the guard, "How do I rotate an AWS secret key?" would not get the cached answer to
  "How do I rotate an AWS access key?".
- **Happened:** in the first live check it was a hit at similarity 0.936. No number, name, negation or listed
  word differed, so the guard had nothing to object to.
- **Root cause:** the guard only checked lists of words I had thought of. An ordinary noun swapped for another
  passed whenever similarity was high.
- **Fix:** reject when exactly one content word differs on each side. Dev traps let through fell from 4 to 2;
  one rewording ("owns" vs "is the owner of") is now missed. The case is a unit test.
- **Detecting it in prod:** shadow checks of sampled hits (next): a wrong hit looks like a correct answer.

## 2026-12-17 | Exact hits were the wrong baseline for shadow checks

- **Expected:** exact hits show how much a model's answers vary by themselves, so semantic hits disagreeing
  more often than exact hits would mean wrong hits.
- **Happened:** on the dev red-team set, comparing answers flagged 1.6% of repeats of the same question but
  12.5% of true rewordings, at threshold 0.85. Correct semantic hits would have looked like an alarm.
- **Root cause:** a reworded question gets a more differently worded answer, mostly when the model says it
  doesn't know. Comparing answers by embedding can't tell that apart from a different answer.
- **Fix:** the baseline for semantic hits is the rewording rate (about 12.5%, from 24 pairs), stated in the
  README. One check catches only 37.5% of wrong hits, so alerts must use the rate over many checks.
- **Detecting it in prod:** calibrate on your own traffic: label a sample of shadow disagreements by hand.

## 2026-12-17 | The first cache lookup after a quiet spell took 300 ms

- **Expected:** a cache lookup adds about 20 ms before the model call.
- **Happened:** in the first live streaming test, the gateway took 314 ms longer than the provider to reach the
  first token (`ttft_ms` 1270 vs `provider_ttfc_ms` 956). The next request lost only 38 ms.
- **Root cause:** Ollama unloads a model after 5 idle minutes, and reloading nomic-embed-text took about 0.3 s.
  Measured after the fix: 308 ms for the first lookup, then 20 ms.
- **Fix:** `OLLAMA_KEEP_ALIVE: "-1"` in `deploy/docker-compose.yml`. The first lookup after a container restart
  still pays the load.
- **Detecting it in prod:** compare `gw.request.time_to_first_token` with
  `gen_ai.client.inference.time_to_first_chunk`. The gap is time spent in the gateway.

## 2026-12-17 | Sloth's 30-day error budget was NaN after one quiet 5 minutes

- **Expected:** the dashboard's "Error budget left" shows each SLO's remaining 30-day budget.
- **Happened:** every budget showed as an empty red box. Prometheus had `NaN` for
  `slo:period_error_budget_remaining:ratio` on every SLO, even after a drill sent hundreds of requests.
- **Root cause:** Sloth v0.16.0 computes the 30-day error ratio as the average of its 5-minute error ratios
  (`sum_over_time` / `count_over_time` of `slo:sli_error:ratio_rate5m`). A 5 minutes without traffic is 0/0 = NaN,
  and one NaN makes the average NaN for the next 30 days. An idle lab gateway hits this at once; real traffic with
  quiet hours would too. The average also weighs a quiet 5 minutes the same as a busy one.
  The alerts are unaffected: their windows (5m to 3d) divide errors by total requests over the whole window.
- **Fix:** the dashboards compute the budget from each spec's own SLI queries over `[30d]`: errors divided by
  events, divided by the allowed error ratio. A test fails if a dashboard goes back to the Sloth recording rule.
- **Detecting it in prod:** `slo:period_error_budget_remaining:ratio` is `NaN` while
  `slo:sli_error:ratio_rate1h` has values. Worth checking in any Sloth setup with uneven traffic.

## 2026-12-17 | One failover after a quiet spell never showed on a graph

- **Expected:** a drill with a dead provider shows its retries and failovers on the dashboard.
- **Happened:** "Retries per second" and "Failovers per second" stayed at 0, although the gateway had counted
  2 retries and 1 failover.
- **Root cause:** a counter series appears in Prometheus with whatever value it has at its first export, and
  `rate()` / `increase()` only measure change between samples. Both events happened before the first export,
  so the series started at 1 and 2 and never changed. Request, cache and breaker counters were already sent as 0
  at startup; retries, failovers, cost, cache savings and escalations were not. The cost gap also hid a
  tenant's first charge from `GatewayTenantSpendingTooFast`.
- **Fix:** the gateway sends 0 at startup for each of those series: retries per provider and retryable error
  type, failovers per fallback pair and error type, cost per tenant and tier, savings per tenant, escalations
  per tenant and reason. Tests fail if a first event creates a new series.
- **Still open:** histograms can't be sent as 0 without recording a fake observation, so the first call that fails
  with a new `error_type` is still missed by `gen_ai.client.inference.duration`-based SLIs. One event, once
  per series.
- **Detecting it in prod:** `increase(x[1h])` is 0 while the raw counter `x` is above 0 and its series is younger
  than the window.

## 2026-12-18 | The page stayed open 30 minutes after users were fine

- **Expected:** after a 2-minute provider outage, the page clears within minutes of the fix.
- **Happened:** in the `provider-errors` chaos run, clients stopped seeing errors 4 s after the fix, and
  `GatewayRequestErrors` (page) cleared 30m 23s later.
- **Root cause:** not a bug. Sloth's 6x page fires on a 30-minute window and a 6-hour window together, and
  stays on until both are back under 6x the budget. The outage's errors kept the 30-minute window above it
  until they aged out.
- **Fix:** documented in [request-errors.md](../slo/runbooks/request-errors.md) with the check that tells the
  two apart (`rate(...{gw_outcome="error"}[5m])` back at 0), so an on-call engineer doesn't hunt for a second fault.
- **Detecting it in prod:** a page whose 5-minute error ratio is 0.

## 2026-12-18 | The breaker made a 60% fault look like a 72% outage

- **Expected:** with 3 tries, 60% failed calls leave about 22% failed requests (0.6³).
- **Happened:** clients on `small_only` saw 72% errors.
- **Root cause:** at a 60% failure rate the breaker opens (50% of at least 5 calls in 60 s) and refuses every
  call for 30 s, then a single failed probe reopens it. Right for a provider that is down; on a route with no
  fallback it turns a partial outage into a near-total one.
- **Fix:** clients that can take any tier should use `routed`, where the `failover` chaos run saw 0 client errors
  through a full outage. For routes with no fallback, `breaker.without_fallback: try` (2026-12-19) keeps calling
  the provider; the next entry has the numbers. The default is still to refuse.
- **Detecting it in prod:** `gw_breaker_state == 2` together with errors on a fixed route.

## 2026-12-19 | The 72% was only the first two minutes

- **Expected:** measuring the breaker fix would compare 72% errors before with about 22% after.
- **Happened:** side by side for 100 s, the old behaviour failed 98% of requests and the new one 21%.
- **Root cause:** the 72% run lasted 2m 10s after 90 s of healthy traffic, so part of it was before the breaker
  opened. Once open, it lets one probe through every 30 s, 6 in 10 probes fail, and after a lucky one it opens
  again within seconds. Also, the fake provider spaced its faults evenly, so three tries in a row by one client
  could never all fail. That would have flattered the fix.
- **Fix:** `make breaker-compare` runs both settings at once, with faults drawn at random (`"random": true`).
  The price of `try` is load: 1.94 provider calls per request instead of 0.05, and 3 when the provider is dead.
- **Detecting it:** an error rate that is still climbing when the experiment ends.

## 2026-12-18 | A chaos run's timings were wrong after the laptop slept

- **Expected:** a 40-minute run with the page clearing in the middle.
- **Happened:** the run took 2 hours and recorded no "page cleared" time.
- **Root cause:** the Mac slept on battery for about 95 minutes, pausing the run and Prometheus in OrbStack.
- **Fix:** `make chaos` runs under `caffeinate -i`, and the runner marks a run failed when a 10 s poll takes
  over a minute.

## 2026-12-18 | A short agent run left no rate in Prometheus

- **Expected:** after 40 reference-agent tasks, the task success SLI query shows 90%.
- **Happened:** every `rate()` and `increase()` query on the agent metrics returned NaN, while the raw counts
  were right.
- **Root cause:** the OTel SDK gives every process its own `service.instance.id`, which becomes the
  Prometheus `instance` label, so each run starts new series. `rate()` can't see a series' first value (the
  same blind spot as the first failover above), and a run under a second exports only that first value, at exit.
  Short-lived agent processes (batch jobs, CLI runs) all have this problem.
- **Fix:** `make agent` sends steady traffic for 2 minutes (4 workers, a task a second each), so only the first
  5 s export is lost; the SLIs then read exactly 0.90 success, 0.10 loop rate and 0.20 tool errors, matching
  the injected faults. For real short-lived agents, the counts need to outlive the process, for example by
  aggregating in the Collector without the instance label. Not tried here.
- **Detecting it in prod:** agent SLIs that are NaN or blank while `*_count` series exist.

## 2026-12-18 | The gateway lost its last seconds of telemetry when it stopped

- **Expected:** the gateway's spans for the agent's last tasks appear in Jaeger under the agent's trace.
- **Happened:** none of them did; the agent's own spans were there.
- **Root cause:** spans and metrics are batched and sent every few seconds, and the app had no shutdown hook,
  so a stop dropped whatever was still batched. Every restart or deploy lost up to 5 s of telemetry.
- **Fix:** a lifespan hook flushes the gateway's own telemetry when it stops (with a test).
- **Detecting it in prod:** traces whose child services are missing around deploy times.

## 2026-12-18 | Two demo runs shared one stack, and the second measured the first

- **Expected:** `make agent LOOP=0.2 TOOL_ERRORS=0.3` gives 80% success, 20% loops, 30% failed tool calls.
- **Happened:** 53% success, 12% loops and 166 tasks failed with `connection_error`.
- **Root cause:** ports 8100 and 8101 were already in use, so the run's own upstream and gateway failed to
  start. The readiness check got an answer from whatever held the ports and took it as success. The leading
  guess is an earlier run that was still going: its gateway then served this run's traffic until it stopped.
- **Fix:** the stack (used by `make agent` and `make chaos`) now refuses to start when either port is in use,
  with a test. The same command on free ports gave 80%, 20% and 30%.
- **Detecting it:** a readiness check should prove it reached the process it started, not just any process.

## 2026-12-18 | The "vendor-neutral" SLOs saw nothing from LiteLLM

- **Expected:** the model-call SLOs, built only on OpenTelemetry GenAI metrics, work on LiteLLM as they are.
- **Happened:** LiteLLM 1.114.1's model calls never appeared in them.
- **Root cause:** the GenAI conventions are still in Development and changed: model calls moved from
  `gen_ai.client.operation.duration` to `gen_ai.client.inference.duration`, and LiteLLM still emits the older
  name. Its `error.type` values are exception class names (`InternalServerError`), which the conventions allow,
  so "the caller's errors don't count" needs a mapping per source anyway.
- **Fix:** a `transform/litellm` processor in the Collector copies LiteLLM's metrics to the current names and
  maps its error classes ([deploy/litellm/README.md](../deploy/litellm/README.md)); `make litellm-demo` shows
  the result, with tests on the mapping. "Vendor-neutral" means a pinned convention version plus a small
  bridge per source, not zero work.
- **Detecting it in prod:** a gateway that serves traffic but is missing from `job` values in the SLO's
  queries. Checking which jobs appear in each SLI should be part of onboarding a new source.

## 2026-12-18 | This gateway counts model calls per attempt; the conventions count per logical call

- **Expected:** the gateway's `gen_ai.client.inference.duration` follows the conventions.
- **Happened:** found while comparing with LiteLLM: the conventions define an inference call as the logical
  operation "including automatic retries". The gateway records one data point per attempt, LiteLLM one per
  request.
- **Root cause:** the gateway's retries live in its caller, which records each attempt so that provider faults
  stay visible even when a retry saves the request.
- **Fix:** the gateway now records one data point per call to a tier, timed from its first attempt to the
  answer or the last failure, with the final error type; a failover is a second call to another provider.
  Calls refused by an open breaker count as failed (next entry); calls refused by a kill switch don't count.
  Failed attempts stay visible on `gw.retries` and their own spans. Tests check each case. Still different:
  the `chat {model}` spans are one per attempt, where the conventions want one span per call around them.
- **Detecting it:** the same provider showing a higher error ratio through one gateway than another.

## 2026-12-18 | A provider that was down, behind an open breaker, barely showed in its SLO

- **Expected:** the `failover` chaos run still opens the `GenAIProviderCallErrors` ticket after counting calls
  per logical call instead of per attempt (it fired at 1m 20s before).
- **Happened:** no ticket in 15 minutes of a full outage.
- **Root cause:** with the provider down, its breaker stays open and the gateway refuses nearly every call to it
  without calling, and refused calls were never recorded. After an opening burst of about 60 failures, only one
  probe every 30 s failed, next to 4 calls a second answered by the failover tier. Of 3,572 requests in the
  outage, 87 were recorded as failed calls, leaving failures at 0.7% of the last 2 hours' calls and 0.5% of the
  last 6, under the ticket's 3% and 1%. The gap was there all along. The earlier run passed mainly because it was the first
  traffic in hours: its opening burst alone was 17% of a 2-hour window holding 765 calls, against 22,000 this
  time. Counting attempts also made that burst bigger.
- **Fix:** a call refused by an open breaker is now a failed call (`error_type="circuit_open"`): the caller
  wanted that provider and couldn't have it. A provider an operator switched off still isn't counted. Tests
  check both, and the rerun opened the ticket at 1m 30s. Errors left in the windows by the failed run helped it
  fire that early, but the fix doesn't depend on them: counting the failed run's refusals would have put its
  6-hour window near 10%.
- **Detecting it:** a breaker open for minutes (`GatewayProviderBreakerOpen`) while its provider's SLO looks fine.

## 2026-12-20 | The runaway alert would never fire on Prometheus 3

- **Expected:** the agent SLOs work for any agent that emits the OpenTelemetry metrics.
- **Happened:** copied into another project, `AgentRunaway` stayed silent with every task over the limit. It works in
  this repo's stack.
- **Root cause:** the rules asked for the bucket `le="8"`. This stack (Prometheus 2.53, behind the collector) stores `8`.
  Prometheus 3 stores `8.0`, and so does any version when Python's Prometheus client is scraped directly. A missing
  bucket gives no result, so nothing fails. Both "slow first token" SLOs had the same problem.
- **Fix:** the specs accept both. They also skip quiet periods, so Sloth's recorded 30-day budget is a number again
  (see 2026-12-17). One runbook still pointed at that budget, and the first query in the runaway runbook returned
  nothing on any version: it subtracted series whose labels differ.
- **Detecting it in prod:** after upgrading Prometheus, check that `slo:sli_error:ratio_rate1h` still has a value for
  every SLO.

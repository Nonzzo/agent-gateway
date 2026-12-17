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

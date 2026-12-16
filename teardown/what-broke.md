# What broke (append as you go; this becomes the most credible section of the teardown)

Format per entry: date | what you expected | what happened | root cause | fix | how you'd detect it in prod


## 2026-12-16 | A burst of requests was invisible to `increase()`

- **Expected:** `increase(gw_requests_total[5m])` shows about 180 small-tier requests after a 180-request run.
- **Happened:** it returned 0 for the small tier and about 132 of 180 for the frontier tier.
- **Root cause:** an OTel counter does not exist until its first `add()`. The small-tier burst finished
  between exports, so Prometheus first saw the series already at 180 and had no earlier value to subtract.
- **Fix:** open. Export zero-valued series at startup for every known tier/tenant/outcome. This needs a
  fixed tenant list, which arrives with per-tenant budgets.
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

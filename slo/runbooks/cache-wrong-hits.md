# Cache wrong hits

**Alert:** `GatewayCacheWrongHits` (ticket)
**SLO:** `agent-gateway` / `cache-correctness`: 80% of shadow-checked semantic hits agree with a fresh
answer.

## What it means

The answer cache is serving answers to questions that only look like earlier ones. The gateway re-asks
the model for a sample of cache hits (`shadow.sample_rate`, 5% by default) and compares the answers.
Only semantic hits count here: exact hits are the same question asked again.

Expect some disagreement even when the cache is right: two answers to the same question asked twice
differed 1.6% of the time in calibration, and answers to true rewordings 12.5% of the time. The 80%
objective leaves room for that. Well beyond it, the cache is matching different questions.

Wrong answers reach users until this is fixed, so act on it the same day.

## Check

1. Results per tenant over the last 6 hours:

   ```
   sum by (gw_tenant, gw_cache_reason, gw_shadow_result) (increase(gw_cache_shadow_checks_total[6h]))
   ```

   Few checks mean a noisy rate: at low traffic, a handful of disagreements can fire the ticket.

2. Read the disagreements. Each one shows the stored question, the new question and both answers:

   ```
   curl -s localhost:8000/admin/cache/shadow -H "Authorization: Bearer $GW_ADMIN_TOKEN" | python3 -m json.tool
   ```

   Each also has the tenant and a `trace_id` to open in Jaeger. The list resets on restart and keeps
   the latest 50.

3. For each disagreement, decide: is the new question really the same question?

## Causes and fixes

| You see | Do |
|---|---|
| Different questions matched (different service, environment, number, a word negated) | Stop serving now: `{"cache_off": true}`. Clear what is stored: `curl -s -X DELETE localhost:8000/admin/cache -H "Authorization: Bearer $GW_ADMIN_TOKEN"`. Then tighten (below) |
| Same question, answers differ in wording only | The answer comparison is too strict for this traffic, not the cache. Check `answer_threshold` against `evals/cache/shadow_calibrate.py` on the dev split |
| Same question, answers differ because facts changed (time, state) | Add the pattern to `time_sensitive_patterns` so those questions are never cached |
| Disagreements from one tenant's traffic | Set that tenant to `cache: exact` in `config/gateway.yaml` and restart |

To tighten: add the confusing pair to `evals/cache/pairs.yaml` (dev split), then either raise
`cache.threshold` or add the deciding words to the guard (`gateway/cache/guard.py`). Re-run
`evals/cache/measure.py` and check that traps stay low without losing all rewordings. Tune on the dev split
only.

## When it's over

Turn the cache back on (`{"cache_off": false}`) once the fix is deployed. The ticket clears as new
checks agree; with 5% sampling that can take days at low traffic.

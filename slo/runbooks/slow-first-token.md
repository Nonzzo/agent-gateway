# Slow first token

**Alerts:**
- `GatewaySlowFirstToken` (page and ticket), SLO `agent-gateway` / `time-to-first-token`: 95% of streamed
  requests send their first answer text within 5 s of arriving.
- `GenAISlowFirstChunk` (ticket only), SLO `genai-inference` / `time-to-first-chunk`: 95% of streamed
  model calls get their first chunk from the provider within 5 s.

## What it means

Streaming users are waiting too long before anything appears. The two alerts split where the time goes:

| Firing | Where the time goes |
|---|---|
| both | the provider is slow to start answering |
| only `GatewaySlowFirstToken` | the gateway adds the delay: cache lookup, retries or failover before the first token |
| only `GenAISlowFirstChunk` | the provider is slow, but on few requests, or retries hide it from users |

## Check (any gateway)

1. p95 first chunk per provider and model:

   ```
   histogram_quantile(0.95, sum by (le, gen_ai_provider_name, gen_ai_request_model) (rate(gen_ai_client_inference_time_to_first_chunk_seconds_bucket[10m])))
   ```

2. Did it start with traffic or with prompt size? Compare input tokens per call:

   ```
   sum by (gen_ai_provider_name) (rate(gen_ai_client_inference_usage_input_tokens_total[10m])) / sum by (gen_ai_provider_name) (rate(gen_ai_client_inference_duration_seconds_count[10m]))
   ```

   Long prompts take longer to start. So does thinking: a model that thinks before answering and streams
   no thinking text spends that time before its first chunk.

## Check (agent-gateway)

3. p95 first token per tier and cache result:

   ```
   histogram_quantile(0.95, sum by (le, gw_tier, gw_cache_result) (rate(gw_request_time_to_first_token_seconds_bucket[10m])))
   ```

4. In Jaeger, pick a slow streamed request (tag `gw.stream=true`) and compare `gw.time_to_first_token`
   with the provider call's time to first chunk. The gap is the gateway's own time: the cache lookup span,
   and any retry or failover before the first token.

## Causes and fixes

| You see | Cause | Do |
|---|---|---|
| One provider's p95 up, no prompt growth | provider slow | Check its status page. For `routed` traffic, `{"force_tier": ...}` to another tier, or `{"disabled_providers": [...]}` to fail over |
| p95 up on `small_thinking` or `frontier` only | thinking time before the first chunk | Expected for hard prompts. If it's new, look for a prompt mix change (step 2) |
| Gateway slower than provider, `gw_cache_result` = `miss` | embeddings slow: the cache model was unloaded or the host is busy | `docker compose -f deploy/docker-compose.yml exec embeddings ollama ps` should show the model with `UNTIL` `Forever`. If the lookup stays slow, `{"cache_off": true}` while you fix it. A lookup slower than `embeddings_timeout_s` (1 s) already counts as a miss |
| Gateway slower, spans show `gw.attempt` above 1 or a failover | retries before the first token | See [provider-call-errors.md](provider-call-errors.md) |

## When it's over

Clears as the p95 drops. If you set `force_tier`, `disabled_providers` or `cache_off`, turn them off
([kill-switch-left-on.md](kill-switch-left-on.md)).

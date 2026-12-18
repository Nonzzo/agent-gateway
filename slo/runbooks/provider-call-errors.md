# Provider call errors

**Alerts:**
- `GenAIProviderCallErrors` (ticket), SLO `genai-inference` / `provider-call-availability`: 99% of model
  calls succeed, not counting calls that failed for the caller's reasons.
- `GatewayProviderBreakerOpen` (ticket): a circuit breaker has stayed open for 5 minutes.

## What it means

A provider is failing calls even after the gateway's retries: a call counts once, however many attempts it
took, as the OpenTelemetry GenAI conventions define it. Users may not notice yet: failover hides many of these
failures, which is why these are tickets. If users are affected, [request-errors.md](request-errors.md) pages too.

An open breaker means at least half of a provider's last calls failed (at least 5 calls in 60 s), so the
gateway stops calling it, sends one probe every 30 s, and closes it again when a probe succeeds. Open for
5 minutes means the probes keep failing.

## Check (any gateway)

1. Errors by provider and type:

   ```
   sum by (gen_ai_provider_name, error_type) (rate(gen_ai_client_inference_duration_seconds_count{error_type!=""}[5m]))
   ```

2. Read `error_type`:

   | `error_type` | Meaning | Who fixes it |
   |---|---|---|
   | `rate_limit` | 429 from the provider | you: account limits, or less traffic |
   | `timeout` | no answer in time | provider, unless `timeout_s` is too tight for the prompts |
   | `server_error` | 5xx from the provider | provider |
   | `connection_error` | DNS, TLS, connection reset, stream cut short | network or provider |
   | `bad_response` | the provider answered, but not in the expected format | provider change, or an adapter bug |
   | `account_error` | key, billing or quota problem | you |
   | `circuit_open` | the gateway didn't call: the provider's breaker is open. Counted, or a provider that is down would only show its probes failing | follows from the above |

   Not counted either: `provider_disabled` (an operator switched the provider off: a decision, not a fault).

   Not counted: `client_error`, `unsupported_parameter`, `client_cancelled`. Those are the caller's.

3. The provider's status page.

## Check (agent-gateway)

4. Breaker states: `/admin/status`, field `breakers` (see [README](README.md#before-you-start)).
   Prometheus: `gw_breaker_state` is 0 closed, 1 half-open, 2 open.
5. Failover is working if `gw_failovers_total` is rising and [request errors](request-errors.md) are not.
6. Failed attempts that a retry fixed, which this SLO doesn't count, often show a problem starting:

   ```
   sum by (gen_ai_provider_name, error_type) (rate(gw_retries_total[5m]))
   ```

## Causes and fixes

| You see | Do |
|---|---|
| `server_error`, `timeout` or `connection_error` from one provider | Provider incident. Failover covers `routed` traffic. To stop sending it probes and retries, `{"disabled_providers": ["<name>"]}`. Fixed routes keep failing until it recovers |
| `rate_limit` | Check the provider console for your limits. Retries honour `Retry-After` up to 8 s. If one tenant's burst causes it, see [tenant-budget.md](tenant-budget.md) |
| `account_error` | Key or billing. Fix it in the provider console, update `.env`, restart the gateway |
| `bad_response` after a provider release | Capture one response (gateway log), compare with the adapter in `gateway/providers/`, fix, add a test |
| `timeout` only on long prompts | Raise the tier's `timeout_s`, or check whether prompt size grew |

## When it's over

The breaker closes on its own once a probe succeeds. Turn off `disabled_providers` when the provider
is healthy again: `{"disabled_providers": []}`. The ticket stays open for a while because its windows
are 1 and 3 days long.

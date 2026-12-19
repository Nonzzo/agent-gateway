# Request errors

**Alert:** `GatewayRequestErrors` (page at 14.4x or 6x burn, ticket at 3x or 1x)
**SLO:** `agent-gateway` / `request-availability`: 99.5% of requests get an answer.

## What it means

Clients are getting server errors after the gateway ran out of options: retries, then failover to the
tier's `fallback` (in `routed` mode only). A page means that, at this rate, the 30-day error budget is
gone in about 2 days (14.4x) or 5 days (6x).

Not counted: caller mistakes (`client_error`) and refusals by budget or kill switch (`refused`). If those
are rising, this alert stays quiet by design.

## Check

1. Which routes and tiers fail? In Prometheus:

   ```
   sum by (gw_route_mode, gw_tier) (rate(gw_requests_total{gw_outcome="error"}[5m]))
   ```

2. Is a provider failing underneath? The error types:

   ```
   sum by (gen_ai_provider_name, error_type) (rate(gen_ai_client_inference_duration_seconds_count{error_type!=""}[5m]))
   ```

3. Breakers and switches: `/admin/status` (see [README](README.md#before-you-start)). A breaker in
   `open` means the gateway has stopped calling that provider for 30 s at a time.

4. One failing request in Jaeger: service `agent-gateway`, tag `gw.outcome=error`. Each provider call
   is a `chat <model>` child span with `gw.attempt` and `error.type`; a failover is a `failover` event on
   the `gateway.request` span.

## Causes and fixes

| You see | Cause | Do |
|---|---|---|
| Provider errors on one provider, errors on fixed routes (`small_only`, `frontier_only`) | provider outage; fixed routes never fail over | Tell the clients on fixed routes to switch to `routed`, or wait it out. See [provider-call-errors.md](provider-call-errors.md) |
| Same, and the provider still answers some calls (some `chat` spans succeed), but most requests fail with `circuit_open` | the breaker refuses calls that could have worked | If clients can't switch to `routed`, set `breaker.without_fallback: try` and restart. See below |
| Errors on `routed` with `gw_tier="frontier"` | the frontier provider is down and has no fallback | Nothing to fail over to. If the small tier answers well enough for now, `{"force_tier": "small"}` |
| Errors on `routed` with small tiers, frontier also failing | both providers down, or the backup is rate limited by the failover traffic | Check both providers' status pages. Consider `{"force_tier": ...}` to the healthier one |
| `error_type="account_error"` | key revoked, billing, quota | Fix the account. Retries and failover can't help |
| No provider errors at all | a gateway bug: the error is in the gateway's own code | Read the stack trace in the gateway log and the failing span in Jaeger. Roll back the last deploy |

### An open breaker on a route with no fallback

`breaker.without_fallback` decides what happens to a request that has nowhere else to go:

- `refuse` (default): an error at once. Right when the provider is dead or rate limiting you: calling it can't
  help, and the load can slow its recovery.
- `try`: call anyway, with the usual retries. Right when the provider still answers a fair share of calls and an
  answer matters more than the extra load. The breaker stays open, so `routed` requests still skip the provider.

Measured with `make breaker-compare` (fake provider, 100 s, 4 clients per gateway):

| Provider calls failing | `refuse` (default): requests failed | `try`: requests failed | Provider calls per request, `refuse` / `try` |
|---|---|---|---|
| 60%, at random | 98% | 21% | 0.05 / 1.94 |
| 100% | 100% | 100% | 0.02 / 3.00 |

With a dead provider, `try` only makes clients wait for every retry before the same error. It is a config
setting, so changing it needs a restart. To stop all calls at once, use the `disabled_providers` switch, which
`try` never overrides.

## When it's over

A page can stay open for about 30 minutes after the fix, even when users stopped seeing errors at once:
the 6x page also needs its 30-minute window below the threshold, so it waits for the incident's errors to
age out. Measured in a chaos run: errors stopped 4 s after the fix, the page cleared 30 minutes later. If
`rate(gw_requests_total{gw_outcome="error"}[5m])` is back at 0, there is no second fault to look for.
The ticket windows (1d, 3d) keep a ticket open longer; that is expected and shows the budget that was used.

Afterwards: write down how much error budget the incident used (Prometheus,
`slo:period_error_budget_remaining:ratio{sloth_slo="request-availability"}`), and turn off any
kill switch you set ([kill-switch-left-on.md](kill-switch-left-on.md)).

# Tenant budget

**Alerts:**
- `GatewayTenantBudgetNearlySpent` (ticket): a tenant has spent over 80% of its daily budget for
  5 minutes.
- `GatewayTenantSpendingTooFast` (ticket): a tenant's last hour of spend, kept up for 24 hours, would be
  more than its daily budget.

Both carry `gw_tenant`.

## What it means

Budgets are per UTC day. When a tenant reaches its budget, the gateway refuses its requests with 429
`budget_exceeded` and a `Retry-After` until 00:00 UTC. Requests already running can take it slightly past
the limit. If the tenant has `degrade_at`, its `routed` requests move to the cheap tier from that share of
the budget.

Act before it runs out: a tenant that hits its budget at noon is cut off for 12 hours.

## Check

1. Spend and status: `/admin/status`, field `budgets` (see [README](README.md#before-you-start)).
   `status` is `ok`, `degraded` or `exhausted`.

2. What is the money going on? Spend per tier over the last hour:

   ```
   sum by (gw_tier) (increase(gw_cost_usd_total{gw_tenant="<tenant>"}[1h]))
   ```

3. More requests, or dearer ones?

   ```
   sum by (gw_tier, gw_route_mode) (increase(gw_requests_total{gw_tenant="<tenant>"}[1h]))
   ```

4. Jaeger, tag `gw.tenant=<tenant>`: look for many near-identical requests close together (a retry loop
   or an agent stuck repeating a step) or for very long prompts (`gen_ai.usage.input_tokens`).

## Causes and fixes

| You see | Cause | Do |
|---|---|---|
| Request count up many times, same prompts | client retry loop or agent loop | Tell the owner. If it can't wait, `{"blocked_tenants": ["<tenant>"]}` (send every tenant that should stay blocked) |
| Request count normal, more on `frontier` | more escalations or a route change to `frontier_only` | Check the router's escalation reasons in Jaeger (`gw.route.reason`). Set `degrade_at` for the tenant |
| Input tokens per request up | longer prompts or growing conversation history | Tell the owner; consider answer cache for repeated questions |
| Real growth | the budget is too small | Raise `daily_budget_usd` in `config/gateway.yaml` and restart the gateway |

Peak pricing also raises spend for the same traffic: check the span attribute `gw.peak_pricing`.

## When it's over

`GatewayTenantBudgetNearlySpent` clears at 00:00 UTC, when spend resets, or when the budget is raised.
`GatewayTenantSpendingTooFast` clears as the hourly rate drops. If you blocked the tenant, unblock it:
`{"blocked_tenants": []}`.

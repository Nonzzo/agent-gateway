# Runbooks

One page per alert. Every alert in `../rules/` links to its page through its `runbook` annotation, and
`tests/test_slo_pack.py` fails if a link points to a page that doesn't exist.

| Runbook | Alerts | Severity |
|---|---|---|
| [request-errors.md](request-errors.md) | `GatewayRequestErrors` | page, ticket |
| [slow-first-token.md](slow-first-token.md) | `GatewaySlowFirstToken`, `GenAISlowFirstChunk` | page, ticket |
| [provider-call-errors.md](provider-call-errors.md) | `GenAIProviderCallErrors`, `GatewayProviderBreakerOpen` | ticket |
| [cache-wrong-hits.md](cache-wrong-hits.md) | `GatewayCacheWrongHits` | ticket |
| [tenant-budget.md](tenant-budget.md) | `GatewayTenantBudgetNearlySpent`, `GatewayTenantSpendingTooFast` | ticket |
| [kill-switch-left-on.md](kill-switch-left-on.md) | `GatewayKillSwitchLeftOn` | ticket |
| [agent-task-failures.md](agent-task-failures.md) | `AgentTaskFailures` | page, ticket |
| [agent-runaway.md](agent-runaway.md) | `AgentRunaway` | page, ticket |
| [agent-tool-errors.md](agent-tool-errors.md) | `AgentToolErrors` | ticket |

`provider-call-errors.md`, `slow-first-token.md` and the three `agent-*` pages start with checks that use
only OpenTelemetry GenAI metrics, so they work for any gateway, SDK or agent framework that emits them. The sections marked *agent-gateway* use
this gateway's admin API.

## Before you start

The admin API needs the token from `.env`. Load it without printing it:

```
export GW_ADMIN_TOKEN=$(grep '^GW_ADMIN_TOKEN=' .env | cut -d= -f2-)
curl -s localhost:8000/admin/status -H "Authorization: Bearer $GW_ADMIN_TOKEN" | python3 -m json.tool
```

`/admin/status` shows the kill switches, each provider's circuit breaker, each tenant's spend against its
budget, and the size of the answer cache.

Where to look:

| Tool | Address | Use it for |
|---|---|---|
| Prometheus | http://localhost:9090 | the queries in each runbook; `/alerts` for what is firing |
| Jaeger | http://localhost:16686 | one request end to end: retries, failover, cache lookup, provider calls |
| Grafana | http://localhost:3000 | dashboards *Agent gateway* and *GenAI inference*: what changed and when |
| Gateway log | the `make serve` terminal | kill switch changes, cache clears, provider errors |

## Kill switches

Switches take effect on the next request without a restart. They are stored in SQLite (`state_path`), so
they survive restarts too, which is why `GatewayKillSwitchLeftOn` exists. Only the fields you send change.

```
curl -s -X PATCH localhost:8000/admin/switches -H "Authorization: Bearer $GW_ADMIN_TOKEN" -H 'content-type: application/json' -d '{"disabled_providers": ["deepseek"]}'
```

| Switch | What it does | Off |
|---|---|---|
| `stop_all` | refuses every request with 503 | `{"stop_all": false}` |
| `force_tier` | sends every `routed` request to one tier; fixed routes are untouched | `{"force_tier": null}` |
| `disabled_providers` | never calls these providers; `routed` requests fail over, fixed routes fail | `{"disabled_providers": []}` |
| `blocked_tenants` | refuses these tenants with 403 | `{"blocked_tenants": []}` |
| `cache_off` | serves nothing from the answer cache and stores nothing in it | `{"cache_off": false}` |

`disabled_providers` and `blocked_tenants` replace the whole list: send every name you want on it.

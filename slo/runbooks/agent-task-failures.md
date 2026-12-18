# Agent task failures

**Alert:** `AgentTaskFailures` (page, ticket), SLO `genai-agents` / `task-success`: 95% of agent tasks
finish without an error. Only outermost invocations count (`gen_ai_agent_invocation_root="true"`).

## What it means

Agents are giving up on tasks, or ending them in an error. The page fires when failures run at 14.4 times
the budget over an hour (72% of tasks failing), or 6 times over 6 hours (30%); the ticket at 3 times over a
day (15%). A loop that ends at a step limit counts here too, and usually fires
[agent-runaway.md](agent-runaway.md) first.

## Check (any agent)

1. Failures by agent and type:

   ```
   sum by (gen_ai_agent_name, error_type) (rate(gen_ai_invoke_agent_duration_seconds_count{gen_ai_agent_invocation_root="true",error_type!=""}[5m]))
   ```

2. Read `error_type`. Each framework documents its own values. The reference agent reports:

   | `error_type` | Meaning | Where to look |
   |---|---|---|
   | `max_tool_calls` | stopped by its loop guard (10 tool calls) | [agent-runaway.md](agent-runaway.md) |
   | `invalid_reply` | the model's reply didn't follow the agent's protocol | model or prompt change |
   | `wrong_answer` | finished, but the answer failed the agent's own check | model quality, or tool results |
   | `server_error`, `timeout`, `connection_error`, `circuit_open`... | a model call failed after the gateway's retries and failover | [request-errors.md](request-errors.md), [provider-call-errors.md](provider-call-errors.md) |
   | `budget_exceeded`, `tenant_blocked`, `stopped` | the gateway refused: budget or kill switch | [tenant-budget.md](tenant-budget.md), [kill-switch-left-on.md](kill-switch-left-on.md) |

3. One failed task end to end: Jaeger, service of the agent (`reference-agent`), tag `error=true`. The task's
   tool calls and its gateway requests are in the same trace.

## Causes and fixes

| You see | Do |
|---|---|
| gateway or provider error types | Follow the linked runbook; the agent is the messenger |
| `budget_exceeded` | Policy, not an outage: the tenant spent its daily budget. Raise it or wait for 00:00 UTC (see [tenant-budget.md](tenant-budget.md)) |
| `max_tool_calls` | [agent-runaway.md](agent-runaway.md) |
| `invalid_reply` or `wrong_answer` after a model, prompt or tier change | Roll the change back (for this gateway, `force_tier` back to the tier that worked), then compare a failing trace's model replies with a good one |
| one agent only | Its own release, prompt or tools. Check its deploy history |

## When it's over

The 5-minute failure rate from step 1 is back near 0. The page then clears once the slower of its two
windows (up to 30 minutes) is back under the threshold; the ticket stays for hours.

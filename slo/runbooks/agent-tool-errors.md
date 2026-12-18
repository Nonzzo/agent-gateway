# Agent tool errors

**Alert:** `AgentToolErrors` (ticket), SLO `genai-agents` / `tool-call-success`: 98% of agent tool calls
succeed.

## What it means

The tools agents call (APIs, databases, search) are failing. Agents usually retry, so users see slower and
costlier tasks rather than failures, which is why it's a ticket. If tasks start failing,
[agent-task-failures.md](agent-task-failures.md) pages; if agents keep retrying, [agent-runaway.md](agent-runaway.md) does.

## Check (any agent)

1. Errors by tool and type:

   ```
   sum by (gen_ai_tool_name, error_type) (rate(gen_ai_execute_tool_duration_seconds_count{error_type!=""}[5m]))
   ```

   `error_type` is the tool's error code: an HTTP status (`500`, `404`), `timeout` or `connection_error` for
   the reference agent; each framework documents its own.

2. Is it hurting tasks? Compare the task failure rate ([agent-task-failures.md](agent-task-failures.md)
   step 1) and tool calls per task (`histogram_quantile(0.5, sum by (le) (rate(gen_ai_invoke_agent_tool_calls_bucket[5m])))`,
   normally 2 for the reference agent) with an hour ago.

3. Slow tools: `histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate(gen_ai_execute_tool_duration_seconds_bucket[5m])))`.

## Causes and fixes

| You see | Do |
|---|---|
| one tool, `5xx`, `timeout` or `connection_error` | That tool's service is down or slow: its owners and status page |
| one tool, `4xx` | The agent is calling it wrongly: a tool schema, prompt or model change. Compare a failing call's arguments in Jaeger with a good one |
| every tool | The agent's network, credentials or proxy |
| for the reference agent | Tools come from the fake upstream: `curl localhost:8101/chaos/tools` shows the injected fault; `PUT /chaos/tools {"mode": "ok"}` ends it |

## When it's over

The rate from step 1 is back near 0. The ticket stays open for hours: its windows are 2 hours and longer.

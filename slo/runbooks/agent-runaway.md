# Agent runaway

**Alert:** `AgentRunaway` (page, ticket), SLO `genai-agents` / `runaway`: 99% of agent invocations make
at most 8 tool calls.

## What it means

Agents are taking far more steps than normal, which almost always means loops: calling the same tool
again and again, or never deciding they're done. Every step is a model call, so runaways cost money
before they fail, and they hold up the tasks behind them. It pages because the spend doesn't wait.

## Check (any agent)

1. Which agents, and how bad:

   ```
   sum by (gen_ai_agent_name) (rate(gen_ai_invoke_agent_tool_calls_count[5m])) - sum by (gen_ai_agent_name) (rate(gen_ai_invoke_agent_tool_calls_bucket{le=~"8|8[.]0"}[5m]))
   ```

   Compare with the median and worst case of model calls per task:

   ```
   histogram_quantile(0.5, sum by (le) (rate(gen_ai_invoke_agent_inference_calls_bucket[5m])))
   histogram_quantile(0.99, sum by (le) (rate(gen_ai_invoke_agent_inference_calls_bucket[5m])))
   ```

2. Which tool is being repeated:

   ```
   sum by (gen_ai_tool_name) (rate(gen_ai_execute_tool_duration_seconds_count[5m]))
   ```

   One tool far above the others is the loop. Many errors on it as well (`error_type!=""`) means the agent
   is retrying a broken tool: see [agent-tool-errors.md](agent-tool-errors.md).

3. One runaway task: Jaeger, service of the agent, the traces with the most spans. Read the model's replies
   between the repeated tool calls: does it ignore the result, or does the result never change?

## Check (agent-gateway)

4. Spend: `sum by (gw_tenant) (rate(gw_cost_usd_total[5m]))`. A runaway agent's tenant spends faster than
   usual and may trip `GatewayTenantSpendingTooFast` ([tenant-budget.md](tenant-budget.md)).

## Causes and fixes

| You see | Do |
|---|---|
| a tool failing and being called again and again | Fix or switch off the tool, see [agent-tool-errors.md](agent-tool-errors.md). The agent should give up on a tool after a few failures |
| a tool succeeding, and the model calling it again anyway | Model or prompt change: roll it back. This is what `make agent LOOP=0.2` simulates |
| the spend matters more than the tasks | Contain it first: block the agent's tenant (`{"blocked_tenants": ["<tenant>"]}`, see the [kill switches](README.md#kill-switches)) or lower its budget. Its tasks then fail fast instead of looping |
| no step limit in the agent | Add one. The reference agent stops at 10 tool calls (`max_tool_calls`) |

## When it's over

The share from step 1 is back near 0. Unblock the tenant if you blocked it: `{"blocked_tenants": []}`.

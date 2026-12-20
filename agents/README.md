# Reference agent

A small tool-using agent that calls its model through the gateway. It isn't part of the product: the gateway
is not an agent. It exists to produce realistic agent traffic and agent-level telemetry for the SLO pack:
task success, loop rate and tool error rate.

```
make up
make agent
make agent LOOP=0.2 TOOL_ERRORS=0.3
```

`make agent` starts its own fake upstream (port 8101) and gateway (port 8100, `config/gateway.chaos.yaml`),
sends tasks for 2 minutes (4 workers, one task a second each), prints a summary and stops them. Every model
and tool is fake, so a run is free. `python -m agents.reference --demo --tasks 20` is a quick run, but too
short for `rate()` queries: see [what-broke](../teardown/what-broke.md). To run it against a gateway you
started yourself, use `python -m agents.reference --gateway <url>`; the tools still come from the fake
upstream (`--tools`).

## What it does

Each task is "How much do 3 widgets cost?". The agent asks the model for one step at a time in a small JSON
protocol (`{"tool": ..., "args": {...}}` or `{"answer": ...}`), runs the tool, and sends the result back. A
healthy task takes two tool calls (`lookup_price`, then `calculate`) and three model calls. The answer is
checked against the known total.

The model is scripted, in [chaos/upstream.py](../chaos/upstream.py): it reads the conversation and gives the
next step. Two faults are switched at runtime on the upstream:

- **loop** (`PUT /chaos {"mode": "loop", "rate": 0.2}`): that share of tasks keeps looking up the price and
  never answers. The agent stops a task at 10 tool calls (`max_tool_calls`).
- **tool errors** (`PUT /chaos/tools {"mode": "error", "rate": 0.3}`): that share of tool calls returns HTTP
  500. The model calls the tool again, as a real one would, so tasks still succeed, with more calls.

Rates are exact, not random: 0.2 of 40 tasks is 8 tasks.

## Telemetry

It follows the OTel GenAI agent conventions (development status, checked 2026-12-18 at be91a29 in
open-telemetry/semantic-conventions-genai). Because the SLIs use only these names, the same SLO rules work for
any agent framework that emits them.

| Signal | What it gives |
|---|---|
| span `invoke_agent reference-agent`, with `execute_tool <name>` spans under it | one trace per task; the gateway's spans join it through the `traceparent` header |
| `gen_ai.invoke_agent.duration`, with `error.type` on failed tasks | task success rate |
| `gen_ai.invoke_agent.tool_calls` (buckets 1, 2, 4, 8, ...) | loop rate: the share of tasks with more than 8 tool calls |
| `gen_ai.execute_tool.duration`, with `error.type` on failed calls | tool error rate |
| `gen_ai.invoke_agent.inference_calls` | model calls per task |

`error.type` on a failed task is `max_tool_calls`, `invalid_reply`, `wrong_answer`, or the gateway's
`error_type` when the gateway failed or refused a call (`server_error`, `budget_exceeded`, ...). On a failed
tool call it is the HTTP status, `timeout` or `connection_error`.

The SLOs, alerts and runbooks on these are in [slo/specs/genai-agents.yml](../slo/specs/genai-agents.yml),
and Grafana's *GenAI agents* dashboard shows them. In Prometheus directly:

```
sum(rate(gen_ai_invoke_agent_duration_seconds_count{error_type=""}[5m])) / sum(rate(gen_ai_invoke_agent_duration_seconds_count[5m]))
1 - sum(rate(gen_ai_invoke_agent_tool_calls_bucket{le=~"8|8[.]0"}[5m])) / sum(rate(gen_ai_invoke_agent_tool_calls_count[5m]))
sum(rate(gen_ai_execute_tool_duration_seconds_count{error_type!=""}[5m])) / sum(rate(gen_ai_execute_tool_duration_seconds_count[5m]))
```

Cost per task is on the `invoke_agent` span (`gw.cost.usd`, summed from the gateway's answers) and in the
run summary. It isn't a metric yet.

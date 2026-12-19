# Chaos experiments

Inject a fault, see which alert fires and how long detection took, run the runbook's first checks, remove
the fault and see the alert clear. Each run writes an annotated timeline.

```
make up                          # Prometheus with the SLO rules, the OTel Collector, Grafana
make chaos EXP=provider-errors   # or: provider-errors-try, failover, slow-first-token
make breaker-compare             # both breaker settings side by side, 2 minutes, no stack needed
python -m chaos.run --list       # what each experiment does and expects
```

A run takes 10 to 45 minutes, most of it waiting for the page to clear, and costs nothing: every model is fake. It starts its own fake upstream (port
8101) and gateway (port 8100, [config/gateway.chaos.yaml](../config/gateway.chaos.yaml)), so it never touches
the gateway on port 8000. Its errors do land in the local Prometheus, and so in the SLO numbers and the
dashboards, like a real incident would.

## How it works

- **[upstream.py](upstream.py)**: a fake OpenAI-compatible API with faults you switch at runtime: HTTP errors
  (500, 503, 429...) or a wait before the first byte, for a set share of calls. It sits *outside* the gateway,
  so the same faults can be pointed at any gateway or SDK, LiteLLM included. It also plays the model and the
  tools for the [reference agent](../agents/README.md), with two more faults: `loop` (a share of agent tasks
  never finish) and tool errors (`PUT /chaos/tools`).

  ```
  curl -X PUT localhost:8101/chaos -H 'content-type: application/json' -d '{"mode": "error", "rate": 0.6, "status": 500}'
  ```

- **[run.py](run.py)**: starts the upstream and a gateway, sends traffic from a few clients (every prompt
  different, so the answer cache never hides the fault), then:
  1. 90 s of healthy traffic;
  2. injects the fault;
  3. polls Prometheus alerts every 10 s and records when each goes pending and firing;
  4. when the expected alert fires, runs the first checks from its runbook and records what they showed;
  5. removes the fault and waits for the page to clear: up to 30 minutes after even a short incident, because
     the 6x page also looks at the last 30 minutes;
  6. writes `chaos/results/<time>-<experiment>/timeline.md` and `timeline.json`.

  Each event is also posted to Grafana as an annotation tagged `chaos`, so it shows as a marker on both
  dashboards. The run fails (exit code 1) if an expected alert doesn't fire, or one that must stay silent fires.

## Experiments

| Experiment | Fault | Route | Must fire | Must stay silent |
|---|---|---|---|---|
| `provider-errors` | 60% of calls return 500 | `small_only`: no failover | `GatewayRequestErrors` (page) | |
| `provider-errors-try` | 60% of calls return 500, at random | `small_only`, `without_fallback: try` | `GatewayRequestErrors` (page) | |
| `failover` | every call returns 500 | `routed`: fails over to frontier | `GenAIProviderCallErrors` (ticket) | `GatewayRequestErrors` |
| `slow-first-token` | half of the streams wait 6 s | `small_only`, streamed | `GatewaySlowFirstToken` (page), `GenAISlowFirstChunk` (ticket) | |

A run refuses to start if an alert it expects is already firing, since the timeline would mean nothing.
Alerts already firing for other reasons are recorded and left out of the timeline. If the laptop sleeps
during a run (lid closed, battery), the runner notices the gap and marks the run failed: rerun it.
Ticket alerts have 2-hour and longer windows: after a run they stay open for hours, so wait before running
an experiment that expects the same ticket.

## Results

Runs on 2026-12-17/18 against the compose stack, mock models, 4 to 8 clients at about 1 request per second
each. Detection is measured from the fault to the alert firing; Prometheus evaluates rules every 30 s and
the runner polls every 10 s.

| Experiment | Clients saw | Alert: fired after the fault | Cleared after the fix |
|---|---|---|---|
| `provider-errors` | 72% errors during the fault; the last 4 s after the fix | ticket 1m 10s, **page 2m 10s** | page 30m 23s |
| `provider-errors-try` (2026-12-19) | 20% errors during the fault | ticket and **page 1m 30s** | not measured: the run stopped 90 s after the fix |
| `slow-first-token` | no errors; p95 first token 7.7 s | ticket 1m 40s, **page 12m 51s** | page 1m 00s |
| `failover` | **no errors** through a full upstream outage | ticket 1m 20s; no page, as intended | |

What they showed:

- **Runbook checks found the cause at once.** In `provider-errors`, step 1 showed errors only on
  `small_only`/`small`, step 2 `server_error` from `chaos-upstream`, and the breaker for it was open.
- **The breaker, not the fault rate, set what users saw.** With 60% of calls failing, three tries would leave
  about 22% of requests failed (0.6³). Clients saw 72%: at that failure rate the breaker opened and refused
  every call for 30 s at a time, which is its job (stop hammering a failing provider), but on a route with no
  fallback it turns a partial outage into a near-total one. After the fix, clients got errors until the
  breaker's next probe. 72% covers only the first two minutes: in `make breaker-compare`, refusing failed 98% of
  requests over 100 s, and `breaker.without_fallback: try` failed 21%, at 1.94 provider calls per request
  instead of 0.05. When to use it: [request-errors.md](../slo/runbooks/request-errors.md).
- **A page outlives a short incident by about 30 minutes.** The 6x page needs its 30-minute window below the
  threshold too, so it stays open until the incident's errors age out of it, long after users are fine.
  That's how multi-window burn-rate alerts work; the runbook says so, so nobody hunts for a second fault.
- **Detection time depends on traffic history, not only on the fault.** Half of all streams slow is a 10x
  burn: below the 14.4x fast page, so only the 6x page can fire, and it also needs its 6-hour window above 30%.
  That window still held hours of fast traffic, so the page took 12m 51s while the ticket took 1m 40s.
- **Failover works and the alerts agree.** With every upstream call failing, clients saw no errors, the
  provider SLO opened a ticket, and the user-facing page stayed silent. Failovers started as `server_error`
  and, once the breaker opened, became `circuit_open`: the dead provider was skipped without waiting.
- **The ticket needed a fix to be reliable.** A later `failover` run, after hours of mostly successful traffic, opened no
  ticket in 15 minutes: calls refused by the open breaker weren't counted as failures. They are now, and the
  rerun passed. See [what-broke](../teardown/what-broke.md).

Timelines and runbook-check results are in each run's `timeline.md`.

## Still to come

Quota exhaustion (a tenant's budget), a poisoned answer-cache entry, and a looping agent (with the
reference agent).

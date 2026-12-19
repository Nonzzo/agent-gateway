# What I learned running an LLM gateway like a production service

I built a gateway that sits between applications and LLM providers: it picks a model for each request, caches
answers, retries, fails over, and reports everything through OpenTelemetry. Then I measured it, broke it on
purpose, and put SLOs and alerts on it. This is what turned out to matter for anyone running LLM features in
production, whichever gateway they use.

| What I found | Evidence | Check in your own system |
|---|---|---|
| The cheap model is only cheaper if wrong answers cost almost nothing | 61% cheaper per correct answer, but 27 points less accurate | What does one wrong answer cost you? |
| Routing easy requests to a cheaper model saved about nothing | 3% cheaper, with slightly more wrong answers | How much of the bill comes from easy requests? |
| No similarity threshold makes an answer cache safe | 45% wrong reuse on hard cases, 2.5% with extra rules | Do cache hits get checked against fresh answers? |
| A circuit breaker turned a partial outage into a near-total one | 60% of calls failing became 98% of requests failing; 21% after a fix | Which routes have a breaker but no fallback? |
| A provider could be down with its SLO looking fine | 15 minutes of total outage, no ticket | Are calls the breaker refuses counted as failures? |
| "Vendor-neutral" metrics weren't | The model-call SLOs saw nothing from LiteLLM | Does every gateway you run appear in every SLO? |

**What is real here.** The cost, accuracy and cache results come from real models: Claude Haiku 5.5 as the strong
model, `deepseek-flash` with thinking off as the cheap one, and a local embedding model. The tasks are
synthetic. The outage, alerting and agent results used fake models and injected faults on one laptop: they test
the machinery, not any provider's reliability. No customer traffic was involved.

## 1. The cheap model is only cheaper if wrong answers are nearly free

72 held-out tasks, five runs each, with answers checked by code:

| | Correct | Cost per 1M requests | Cost per 1M correct answers |
|---|---|---|---|
| Claude Haiku 5.5 | 99.4% (95% interval 98.6–100%) | $117 | $118 |
| deepseek-flash, thinking off | 72.8% (62.8–82.2%) | $34 | $46 |

Per correct answer, the cheap model wins by 61%. But over a million requests it saves $84 and gives about
267,000 more wrong answers. The two break even when a wrong answer costs about **$0.0003**. If yours costs more
than that, in a retry, a support ticket or a lost customer, the stronger model is the cheaper one.

The average also hides where the cheap model is good enough:

| Task type | deepseek-flash correct | Haiku correct |
|---|---|---|
| Sentiment, invoice extraction | 100% | 100% |
| Ledger reconciliation | 90% | 100% |
| Arithmetic | 82% | 98% |
| Log triage | 42% | 100% |
| SLA credit calculation | 23% | 98% |

Turning on thinking fixed the cheap model's accuracy and removed its price advantage. On the development tasks
it got 72 of 72 right (one run each) and cost 45% more per request than Haiku.

**Check in yours:** replay a sample of real requests through each candidate model, score the answers, and add
the cost of a failure. A price page can't give you this number.

## 2. Routing easy requests to the cheap model saved about nothing

I tuned the router on development tasks, where it kept every answer correct. Then I ran it on the 72 held-out
tasks, five runs each:

| | Correct | Cost per 1M requests | Cost per 1M correct answers |
|---|---|---|---|
| Always Haiku | 99.4% (95% interval 98.6–100%) | $117 | $118 |
| Router: 39% to the cheap model, the rest to Haiku | 98.1% (95.8–99.7%) | $114 | $116 |

It saved 3.1% (95% interval 0.9–5.7%) and got 7 of 360 answers wrong, against 2. Four of the seven were Haiku's own
mistakes. The other three were log questions that looked simple, went to the cheap model and came back wrong.
That many extra mistakes would cancel the saving if each cost you more than about $0.0004.

The easy requests were never where the money went. Haiku thinks less on simple questions, so a sentiment request
cost $0.000012 on Haiku and $0.000009 on the cheap model. Three reasoning-heavy task types made up 89% of
Haiku's cost, and the cheap model often got those wrong. Even choosing the cheapest adequate model for each
task with hindsight would have saved only 23%.

A wider price gap changes this: Claude Opus 5.5 costs 40 times as much per token as Haiku 5.5. The order of work
doesn't change: measure the gap on your traffic before building the router.

**Check in yours:** group spend by feature and difficulty. If the easy requests are a small share of the bill,
routing them elsewhere can't save much.

## 3. No similarity threshold makes an answer cache safe

A semantic cache reuses an old answer when a new question looks similar enough. Embeddings capture what a question
is about, not its details: "How much does Ada owe Chidi?" and "How much does Chidi owe Ada?" score about 0.99 out
of 1.

I tested 40 near-identical questions that need different answers, and 24 genuine rewordings:

| Similarity threshold | Wrong answers reused | Rewordings caught | Wrong reused, with rules | Rewordings caught, with rules |
|---|---|---|---|---|
| 0.85 | 77.5% | 83.3% | 2.5% | 66.7% |
| 0.92 | 45.0% | 66.7% | 2.5% | 58.3% |
| 0.95 | 25.0% | 62.5% | 2.5% | 54.2% |
| 0.99 | 5.0% | 16.7% | 2.5% | 12.5% |

Raising the threshold throws away the useful hits before it removes the dangerous ones. What worked was letting
similarity propose a match and having [plain rules](../gateway/cache/guard.py) veto it when numbers, names, their
order, negation or a key word differ. I wrote both the rules and the test questions, and the questions are
deliberately hard, so these rates compare the designs and don't predict yours.

Raising the threshold doesn't improve on that 2.5%. It is one question, "API gateway depends on auth service"
against its reverse, and it shows where rules like these stop: they compare words, and here the words are the same.
Only who depends on whom has changed. My next step would be to ask a small model "do these two questions have the
same answer?" before reusing a risky match, or to turn off reuse for such questions. I haven't tested either.

The rules will miss other cases too, so the gateway also answers a sample of cache hits again and compares. One such
check catches only about 4 in 10 wrong hits, so alert on the rate over many checks.

**Check in yours:** swap two names or change a date in a cached question. If you get the old answer, look at what
else is being reused.

## 4. The circuit breaker made the outage worse

I made 60% of a provider's calls fail on a route with no fallback. With three tries per request, about 22% of
requests should have failed. Over the first two minutes, clients saw 72%. Once the breaker had settled, 98%.

The breaker was doing its job: after enough failures it stops calling the provider for 30 seconds, then tests it
with one call. That suits a dead provider. On a half-working one with no fallback, it refuses calls that might
have succeeded.

So I added a setting for routes with no fallback: refuse the request, or try the provider anyway. Side by side:

| Provider calls failing | Requests failed, refusing | Requests failed, trying anyway | Provider calls per request, refusing / trying |
|---|---|---|---|
| 60% | 98% | 21% | 0.05 / 1.94 |
| 100% | 100% | 100% | 0.02 / 3.00 |

Trying anyway isn't free. It sends far more calls to a provider that is already struggling, and when the provider
is completely down it only makes clients wait longer for the same error. Refusing is still the default, and the
[runbook](../slo/runbooks/request-errors.md#an-open-breaker-on-a-route-with-no-fallback) says when to switch.

On-call was still paged with the new setting, after 1m 30s.

This is how the original fault, with the breaker refusing, looked from the on-call side:

| Time from fault | What happened |
|---|---|
| 0m 00s | 60% of provider calls start returning errors |
| 0m 01s | First client sees an error |
| 1m 10s | Ticket opens |
| 2m 10s | On-call is paged. The runbook's checks show the failing route, the provider and the open breaker. Fault removed |
| 2m 14s | Last client error |
| 32m 33s | Page clears |

The page stayed open for 30 minutes after users were fine. That is how this kind of alert works, because one of
its windows covers the last 30 minutes. The [runbook](../slo/runbooks/request-errors.md) says so, to save someone
hunting for a second fault. Two other runs of the same fault paged after 1m 10s and 2m 20s, with 51% and 75% of
requests failing.

With failover on, the same gateway served every request through a complete provider outage: 3,572 requests in 15
minutes, no client errors. One of those requests in a trace (timings are from fake models):

```
gateway.request                    6.6 ms   OK for the client
├─ route.decide                    0.1 ms   simple request: cheap model
├─ chat chaos-model (small)        5.6 ms   server_error
└─ chat mock-frontier (frontier)   0.1 ms   answered
```

**Check in yours:** list the routes with a breaker and no fallback, and decide whether each should keep trying a
half-working provider.

## 5. A dead provider looked healthy

That same 15-minute outage should have opened a ticket about the provider. None came. With the breaker open, the
gateway refused nearly every call to the provider without making it, and refused calls weren't recorded. Only 87
failed calls were: 0.7% of the calls in the last two hours and 0.5% of the last six, where the alert needs 3% or 1%.

An earlier run had passed, mostly because little other traffic was in the window. The second run
came after hours of mostly successful traffic, and exposed the gap.

Refused calls now count as failures, and the ticket opened in the rerun. Errors left over from the failed run
helped it open quickly, so I don't quote that time as a detection time.

**Check in yours:** block a provider in staging for 15 minutes, with normal traffic before it. Failover should
keep users happy, and something should still tell you the provider is down.

## 6. "Vendor-neutral" needed a translator

I wrote part of the SLO pack against OpenTelemetry's GenAI conventions so that it would work with any gateway,
then tried it on [LiteLLM](https://github.com/BerriAI/litellm) 1.114.1:

- **The agent SLOs worked unchanged** (task success, runaway loops, tool errors), because the agent reports those
  itself.
- **The model-call SLOs saw nothing.** The conventions are still changing, and LiteLLM uses older metric names and
  its own error names. A [small translation step](../deploy/litellm/README.md) in the OpenTelemetry Collector
  fixed it.
- **LiteLLM's metrics are off by default**, and its default histogram buckets put every call under 5 seconds
  together, so its median and 95th-percentile latencies mean little below that.

Agents need their own SLOs because a looping agent causes no outage. With loops injected into 20% of tasks and
errors into 30% of tool calls, every model call still succeeded, while success fell to 80% and the average task
cost 2.3 times as much (at made-up prices).

**Check in yours:** for each SLO, list which services actually send it data. A missing service looks the same as a
healthy one.

## What this doesn't show

- **Your numbers.** The 144 tasks are synthetic and short. Expect different accuracy, costs and break-even points
  on real traffic.
- **The most expensive models.** "Strong" here means Haiku 5.5. I have not run Claude Opus 5.5 through the gateway.
- **Caching on held-out questions.** The cache results come from the development set I tuned on.
- **More than one gateway instance.** Each instance keeps its own breaker state and answer cache in memory, and
  instances on different hosts would each count their own spending. Several instances need shared state.
- **Combined savings.** I haven't measured routing and caching together, or the cache's hit rate on real traffic.
- **Exact alert times.** They depend on how much traffic came before the fault. The timeline above is one run.
- **Agent targets.** The agent's model was scripted, so the agent SLO targets are placeholders.

Model costs use list prices at DeepSeek's off-peak rate, which is half its peak rate. Model comparisons ran on
2026-12-16 and the held-out router run on 2026-12-19; prices were checked again on 2026-12-18.

## Go deeper

- [What broke](what-broke.md): every failure, with its cause, fix and how to detect it in production.
- [SLO pack](../slo/README.md) and [runbooks](../slo/runbooks/README.md).
- [Outage experiments](../chaos/README.md), [agent](../agents/README.md) and
  [LiteLLM demo](../deploy/litellm/README.md), which run locally for free with `make chaos`, `make agent` and
  `make litellm-demo` after `make up`.
- [Model comparison commands](../README.md#real-baselines), which need API keys.

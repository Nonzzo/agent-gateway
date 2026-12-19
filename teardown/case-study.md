# Case study: what an LLM cost and reliability audit finds

**The system:** a gateway that sends each request to one of two models, caches answers, and handles provider
failures. I built it as a test bed, so I could measure it and break it on purpose. The model costs and accuracy
below come from real models on synthetic tasks; the outages were injected into fake providers. This is not
customer data.

## Before and after

| Problem | Before | After |
|---|---|---|
| A provider fails 60% of its calls, on a route with no backup | 98% of requests failed | 21% failed, after changing how the circuit breaker treats those routes |
| A provider goes down completely and backup models take over | No alert in 15 minutes | Ticket opens, after counting the calls the breaker refuses |
| The cache reuses an answer for a question that only looks the same | 45% of 40 deliberately hard cases | 2.5%, while still catching 58% of genuine rewordings (67% before) |
| Another gateway (LiteLLM) sends its metrics to the same model-call alerts | The alerts saw nothing | Its calls and errors show up, after a small translation step |

The breaker change has a price: about two provider calls per request, where the old setting made almost none. I
wrote both the cache rules and the hard cases, so expect a different rate on real questions.

## Two savings that didn't hold up

- **The cheaper model.** It cost 61% less per correct answer, but got 27% of answers wrong, against less than 1%
  for the stronger model (Claude Haiku 5.5). Once a wrong answer costs you more than about $0.0003, the stronger
  model is the cheaper choice.
- **Sending easy requests to the cheaper model.** This saved 3% and gave 7 wrong answers in 360, against 2. Nearly
  90% of the spending was on hard requests, which the cheaper model often got wrong.

On these tasks, the best cost decision was not to build the router. Finding that out took 720 test requests and
about five cents.

## The same checks on your system

1. **Cost:** replay a sample of your requests through the models you're considering, score the answers, and
   compare the cost per correct answer, including what a wrong one costs you.
2. **Failure:** take a provider away in staging. See what users get, and whether anyone is alerted.
3. **Cache:** ask cached questions again with a name, number or date changed, and count the wrong answers.
4. **Alerts:** list which services really send data to each one.

Your numbers will differ. The method carries over, whichever gateway you use.

**Evidence:** [full write-up, with its limits](README.md) · [every failure, cause and fix](what-broke.md) ·
[alert runbooks](../slo/runbooks/README.md)

"""Grafana dashboards as code. Writes the JSON files next to this script.

    python slo/dashboards/build.py                 # regenerate the JSON
    python slo/dashboards/build.py --check URL     # run every panel query against Prometheus at URL

Panels are plain dicts in the Grafana 11 dashboard schema; the only dependency is PyYAML, to read the SLO
specs. Edit this file, not the JSON.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
SPECS = HERE.parent / "specs"
DS = {"type": "prometheus", "uid": "prometheus"}
WIDTH = 24

# Provider faults only, as in the provider-call-availability SLO: not the caller's mistakes.
PROVIDER_FAULT = 'error_type!~"|client_error|unsupported_parameter|client_cancelled"'
NOT_CALLER = 'error_type!~"client_error|unsupported_parameter|client_cancelled"'


def target(expr: str, legend: str = "", ref: str = "A", instant: bool = False) -> dict:
    t = {"datasource": DS, "expr": expr, "legendFormat": legend or "__auto", "refId": ref}
    if instant:
        t |= {"instant": True, "range": False}
    return t


def targets(*pairs: tuple[str, str], instant: bool = False) -> list[dict]:
    return [target(expr, legend, chr(ord("A") + i), instant) for i, (expr, legend) in enumerate(pairs)]


def timeseries(title: str, tgts: list[dict], unit: str = "short", *, w: int = 12, h: int = 8,
               desc: str = "", stack: bool = False, min0: bool = True) -> dict:
    custom = {"lineWidth": 1, "fillOpacity": 10, "showPoints": "never", "spanNulls": False}
    if stack:
        custom |= {"stacking": {"mode": "normal", "group": "A"}, "fillOpacity": 40}
    defaults = {"unit": unit, "custom": custom}
    if min0:
        defaults["min"] = 0
    return {"type": "timeseries", "title": title, "description": desc, "datasource": DS, "targets": tgts,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}},
            "_w": w, "_h": h}


def stat(title: str, tgts: list[dict], unit: str = "short", *, w: int = 6, h: int = 5, desc: str = "",
         steps: list[tuple[float | None, str]] | None = None, mappings: list[dict] | None = None,
         decimals: int | None = None) -> dict:
    steps = steps or [(None, "green")]
    defaults = {"unit": unit, "mappings": mappings or [], "noValue": "nothing reporting",
                "thresholds": {"mode": "absolute", "steps": [{"value": v, "color": c} for v, c in steps]}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {"type": "stat", "title": title, "description": desc, "datasource": DS, "targets": tgts,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": "background", "graphMode": "none", "textMode": "value_and_name",
                        "justifyMode": "auto", "orientation": "auto"},
            "_w": w, "_h": h}


def state_timeline(title: str, tgts: list[dict], mappings: list[dict], *, w: int = 12, h: int = 6,
                   desc: str = "") -> dict:
    """One coloured band per series over the time range: when a state started and ended."""
    return {"type": "state-timeline", "title": title, "description": desc, "datasource": DS, "targets": tgts,
            "fieldConfig": {"defaults": {"mappings": mappings, "color": {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute", "steps": [{"value": None, "color": "text"}]},
                                         "custom": {"fillOpacity": 80, "lineWidth": 0}},
                            "overrides": []},
            "options": {"showValue": "auto", "mergeValues": True, "rowHeight": 0.8, "alignValue": "left",
                        "legend": {"showLegend": False}, "tooltip": {"mode": "single"}},
            "_w": w, "_h": h}


def table(title: str, tgts: list[dict], *, w: int = 12, h: int = 8, desc: str = "",
          hide: tuple[str, ...] = ()) -> dict:
    """One row per series: the targets return a table, not a frame per series."""
    for t in tgts:
        t["format"] = "table"
    return {"type": "table", "title": title, "description": desc, "datasource": DS, "targets": tgts,
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {"showHeader": True, "cellHeight": "sm"},
            "transformations": [{"id": "organize", "options": {
                "excludeByName": {name: True for name in ("Time", "Value", "__name__", *hide)}}}],
            "_w": w, "_h": h}


def row(title: str) -> dict:
    return {"type": "row", "title": title, "collapsed": False, "panels": [], "_w": WIDTH, "_h": 1}


def text(content: str, *, w: int = WIDTH, h: int = 3) -> dict:
    return {"type": "text", "title": "", "options": {"mode": "markdown", "content": content}, "_w": w, "_h": h}


def layout(panels: list[dict]) -> list[dict]:
    """Left to right, wrapping at the dashboard width; a row always starts a new line."""
    x = y = line_h = 0
    out = []
    for i, p in enumerate(panels, start=1):
        w, h = p.pop("_w"), p.pop("_h")
        if p["type"] == "row" or x + w > WIDTH:
            x, y, line_h = 0, y + line_h, 0
        p["gridPos"] = {"x": x, "y": y, "w": w, "h": h}
        p["id"] = i
        x, line_h = x + w, max(line_h, h)
        out.append(p)
    return out


def variable(name: str, label: str, query: str) -> dict:
    return {"name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": query, "refId": "var"}, "definition": query, "refresh": 2, "sort": 1,
            "multi": True, "includeAll": True, "allValue": ".*",
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}}


def dashboard(uid: str, title: str, description: str, panels: list[dict], variables: list[dict]) -> dict:
    return {"uid": uid, "title": title, "description": description, "tags": ["agent-slo-pack"],
            "timezone": "utc", "schemaVersion": 39, "version": 1, "editable": True,
            "time": {"from": "now-6h", "to": "now"}, "refresh": "30s",
            "templating": {"list": variables}, "annotations": {"list": [CHAOS_ANNOTATIONS]},
            "panels": layout(panels)}


# Events that chaos/run.py posts to Grafana: fault injected, alert pending and firing, fault removed.
CHAOS_ANNOTATIONS = {"name": "Chaos experiments", "enable": True, "iconColor": "red",
                     "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                     "target": {"type": "tags", "tags": ["chaos"], "limit": 100, "matchAny": False}}

BREAKER_MAPPINGS = [{"type": "value", "options": {
    "0": {"text": "closed", "color": "green"}, "1": {"text": "half-open", "color": "yellow"},
    "2": {"text": "open", "color": "red"}}}]


def slo_specs() -> dict[str, dict]:
    """Sloth specs by service name."""
    specs = (yaml.safe_load(p.read_text()) for p in sorted(SPECS.glob("*.yml")))
    return {spec["service"]: spec for spec in specs}


def budget_left(slo: dict) -> str:
    """1 - (errors / events over 30 days) / allowed error ratio, from the spec's own SLI queries.

    Not Sloth's slo:period_error_budget_remaining:ratio: that averages 5-minute error ratios, and a
    5 minutes without traffic is 0/0 = NaN, which makes the 30-day average NaN for the next 30 days.
    """
    events = slo["sli"]["events"]
    errors, total = (" ".join(events[k].replace("{{.window}}", "30d").split()) for k in ("error_query", "total_query"))
    allowed = 1 - slo["objective"] / 100
    # A NaN (no events in 30 days) compares false, so it's dropped and the panel says "No data".
    return f"(1 - (({errors}) / ({total})) / {allowed:.6g}) > -Inf"


def slo_panels(service: str) -> list[dict]:
    """Error budget from each spec's SLI queries; burn rate from Sloth's 5-minute recording rule."""
    sel = f'sloth_service="{service}"'
    slos = slo_specs()[service]["slos"]
    return [
        stat("Error budget left (30 days)", targets(*((budget_left(s), s["name"]) for s in slos), instant=True),
             "percentunit", w=12, decimals=1, steps=[(None, "red"), (0.25, "yellow"), (0.5, "green")],
             desc="Share of each SLO's 30-day error budget still unspent, from all errors and events in the last "
                  "30 days. Below 0: the SLO is broken. No data: no events in 30 days."),
        timeseries("Burn rate (5m)", targets((f"slo:sli_error:ratio_rate5m{{{sel}}} / ignoring (sloth_window) "
                                              f"slo:error_budget:ratio{{{sel}}}", "{{sloth_slo}}")),
                   w=12, h=5, desc="1 spends the budget exactly in 30 days. Pages start at 6x and 14.4x."),
    ]


def genai_inference() -> dict:
    prov = 'gen_ai_provider_name=~"$provider"'
    calls = "gen_ai_client_inference_duration_seconds"
    panels = [
        text("Built only on OpenTelemetry GenAI client metrics, so it works for any gateway or SDK that emits "
             "them. Errors here are provider faults: the caller's mistakes are left out. "
             "Runbooks: `slo/runbooks/` in the repo."),
        row("SLOs"), *slo_panels("genai-inference"),
        row("Calls"),
        timeseries("Calls per second by model", targets(
            (f"sum by (gen_ai_provider_name, gen_ai_request_model) (rate({calls}_count{{{prov}}}[$__rate_interval]))",
             "{{gen_ai_provider_name}} {{gen_ai_request_model}}")), "reqps"),
        timeseries("Provider fault ratio", targets(
            (f"sum by (gen_ai_provider_name) (rate({calls}_count{{{prov},{PROVIDER_FAULT}}}[$__rate_interval])) / "
             f"sum by (gen_ai_provider_name) (rate({calls}_count{{{prov},{NOT_CALLER}}}[$__rate_interval]))",
             "{{gen_ai_provider_name}}")), "percentunit",
            desc="Share of calls that failed for the provider's reasons. The SLO allows 1%."),
        timeseries("Errors per second by type", targets(
            (f'sum by (gen_ai_provider_name, error_type) (rate({calls}_count{{{prov},error_type!=""}}[$__rate_interval]))',
             "{{gen_ai_provider_name}} {{error_type}}")), "reqps", stack=True),
        timeseries("Call duration p50 / p95", targets(
            (f"histogram_quantile(0.5, sum by (le, gen_ai_request_model) (rate({calls}_bucket{{{prov}}}[$__rate_interval])))",
             "p50 {{gen_ai_request_model}}"),
            (f"histogram_quantile(0.95, sum by (le, gen_ai_request_model) (rate({calls}_bucket{{{prov}}}[$__rate_interval])))",
             "p95 {{gen_ai_request_model}}")), "s"),
        timeseries("Time to first chunk p50 / p95 (streamed)", targets(
            ("histogram_quantile(0.5, sum by (le, gen_ai_request_model) (rate("
             f"gen_ai_client_inference_time_to_first_chunk_seconds_bucket{{{prov}}}[$__rate_interval])))",
             "p50 {{gen_ai_request_model}}"),
            ("histogram_quantile(0.95, sum by (le, gen_ai_request_model) (rate("
             f"gen_ai_client_inference_time_to_first_chunk_seconds_bucket{{{prov}}}[$__rate_interval])))",
             "p95 {{gen_ai_request_model}}")), "s", desc="The SLO: 95% under 5 s."),
        row("Tokens"),
        timeseries("Tokens per second", targets(
            (f"sum by (gen_ai_request_model) (rate(gen_ai_client_inference_usage_input_tokens_total{{{prov}}}[$__rate_interval]))",
             "in {{gen_ai_request_model}}"),
            (f"sum by (gen_ai_request_model) (rate(gen_ai_client_inference_usage_output_tokens_total{{{prov}}}[$__rate_interval]))",
             "out {{gen_ai_request_model}}")), "short"),
        timeseries("Provider prompt cache: share of input tokens read from cache", targets(
            (f"sum by (gen_ai_request_model) (rate(gen_ai_client_inference_usage_cache_read_input_tokens_total{{{prov}}}[$__rate_interval])) / "
             f"sum by (gen_ai_request_model) (rate(gen_ai_client_inference_usage_input_tokens_total{{{prov}}}[$__rate_interval]))",
             "{{gen_ai_request_model}}")), "percentunit",
            desc="The provider's own prompt cache, billed at a discount. Not the gateway's answer cache."),
    ]
    return dashboard("genai-inference", "GenAI inference (vendor-neutral)",
                     "Model calls from OpenTelemetry GenAI client metrics: errors, latency, tokens.", panels,
                     [variable("provider", "Provider", "label_values(gen_ai_client_inference_duration_seconds_count, gen_ai_provider_name)")])


def agent_gateway() -> dict:
    ten = 'gw_tenant=~"$tenant"'
    req = "gw_requests_total"
    panels = [
        text("What the gateway's clients see. Every alert links to its runbook in `slo/runbooks/`; "
             "the admin commands they use are in `slo/runbooks/README.md`.", h=2),
        row("SLOs and alerts"), *slo_panels("agent-gateway"),
        table("Firing alerts", targets(('ALERTS{alertstate="firing", pack="agent-slo-pack"}', ""), instant=True),
              w=24, h=6, hide=("alertstate", "pack", "sloth_id", "sloth_service", "sloth_severity", "instance", "job"),
              desc="Each alert's runbook link is in its annotations, on the Prometheus /alerts page."),
        row("Requests"),
        timeseries("Requests per second by outcome", targets(
            (f"sum by (gw_outcome) (rate({req}{{{ten}}}[$__rate_interval]))", "{{gw_outcome}}")), "reqps", stack=True,
            desc="refused: budget or kill switch. client_error: the caller's mistake. Neither counts against availability."),
        timeseries("Availability", targets(
            (f'1 - sum(rate({req}{{{ten},gw_outcome="error"}}[$__rate_interval])) / '
             f'sum(rate({req}{{{ten},gw_outcome=~"ok|ok_usage_unreported|error"}}[$__rate_interval]))', "available")),
            "percentunit", min0=False, desc="Requests that got an answer. The SLO is 99.5%."),
        timeseries("Requests per second by tier", targets(
            (f'sum by (gw_tier) (rate({req}{{{ten},gw_outcome=~"ok|ok_usage_unreported"}}[$__rate_interval]))',
             "{{gw_tier}}")), "reqps", stack=True, desc="Answered requests. cache: served from the answer cache."),
        timeseries("Time to first token p95 by tier (streamed)", targets(
            ("histogram_quantile(0.95, sum by (le, gw_tier) (rate("
             f"gw_request_time_to_first_token_seconds_bucket{{{ten}}}[$__rate_interval])))", "{{gw_tier}}")), "s",
            desc="From request arrival to the first answer text sent. The SLO: 95% under 5 s."),
        row("Cost and budgets"),
        timeseries("Spend per hour by tenant", targets(
            (f"sum by (gw_tenant) (increase(gw_cost_usd_total{{{ten}}}[1h]))", "{{gw_tenant}}")), "currencyUSD",
            w=8, desc="Last hour's spend. Times 24 above the daily budget fires GatewayTenantSpendingTooFast."),
        timeseries("Spend per hour by tier", targets(
            (f"sum by (gw_tier) (increase(gw_cost_usd_total{{{ten}}}[1h]))", "{{gw_tier}}")), "currencyUSD",
            w=8, stack=True),
        timeseries("Saved by the answer cache per hour", targets(
            (f"sum by (gw_tenant) (increase(gw_cache_saved_usd_total{{{ten}}}[1h]))", "{{gw_tenant}}")),
            "currencyUSD", w=8, desc="What the cached answers would have cost from the model."),
        {**stat("Daily budget used", targets(
            (f"max by (gw_tenant) (gw_budget_spent_usd{{{ten}}}) / max by (gw_tenant) (gw_budget_limit_usd{{{ten}}})",
             "{{gw_tenant}}"), instant=True), "percentunit", w=24, decimals=1,
            steps=[(None, "green"), (0.8, "yellow"), (1, "red")],
            desc="Resets at 00:00 UTC. Over 80% fires GatewayTenantBudgetNearlySpent; at 100% requests are refused. "
                 "Only tenants with a daily budget, and only while a gateway is reporting."),
         "type": "bargauge",
         "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                     "orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True}},
        row("Answer cache"),
        timeseries("Cache lookups by result", targets(
            (f"sum by (gw_cache_result, gw_cache_reason) (rate(gw_cache_lookups_total{{{ten}}}[$__rate_interval]))",
             "{{gw_cache_result}} {{gw_cache_reason}}")), "reqps", stack=True,
            desc="hit exact / semantic, miss, bypass with the reason (mutation, time_sensitive, guard: ...), off."),
        timeseries("Shadow checks: semantic hits that disagree", targets(
            (f'sum(increase(gw_cache_shadow_checks_total{{{ten},gw_cache_reason="semantic",gw_shadow_result="disagree"}}[6h])) / '
             f'sum(increase(gw_cache_shadow_checks_total{{{ten},gw_cache_reason="semantic",gw_shadow_result=~"agree|disagree"}}[6h]))',
             "semantic, last 6h")), "percentunit",
            desc="About 12.5% is normal answer noise. The SLO allows 20%. Disagreements: GET /admin/cache/shadow."),
        row("Reliability"),
        state_timeline("Circuit breakers", targets(("max by (gen_ai_provider_name) (gw_breaker_state)",
                                                    "{{gen_ai_provider_name}}")), BREAKER_MAPPINGS,
                       desc="Open: the gateway stops calling the provider and sends one probe every 30 s. "
                            "Blank: no gateway reporting."),
        state_timeline("Kill switches", targets(("max by (gw_switch) (gw_switch_active)", "{{gw_switch}}")),
                       [{"type": "value", "options": {"0": {"text": "off", "color": "green"},
                                                      "1": {"text": "ON", "color": "red"}}}],
                       desc="On for 2 hours fires GatewayKillSwitchLeftOn. Blank: no gateway reporting."),
        timeseries("Retries per second", targets(
            ("sum by (gen_ai_provider_name, error_type) (rate(gw_retries_total[$__rate_interval]))",
             "{{gen_ai_provider_name}} {{error_type}}")), "reqps", w=8),
        timeseries("Failovers per second", targets(
            ("sum by (gw_failover_from, gw_failover_to, error_type) (rate(gw_failovers_total[$__rate_interval]))",
             "{{gw_failover_from}} → {{gw_failover_to}} {{error_type}}")), "reqps", w=8),
        timeseries("Escalations per second", targets(
            (f"sum by (gw_verify_result) (rate(gw_escalations_total{{{ten}}}[$__rate_interval]))",
             "{{gw_verify_result}}")), "reqps", w=8, desc="Cheap-tier answers that failed the check and went to frontier."),
    ]
    return dashboard("agent-gateway", "Agent gateway",
                     "What the gateway's clients see: SLOs, requests, cost and budgets, answer cache, reliability.",
                     panels, [variable("tenant", "Tenant", "label_values(gw_requests_total, gw_tenant)")])


def genai_agents() -> dict:
    ag = 'gen_ai_agent_name=~"$agent"'
    runs = "gen_ai_invoke_agent_duration_seconds"
    root = f'{ag},gen_ai_agent_invocation_root="true"'
    tools = "gen_ai_execute_tool_duration_seconds"

    def quantiles(metric: str, by: str = "") -> list[dict]:
        return targets(*((f"histogram_quantile({q}, sum by (le{by}) (rate({metric}_bucket{{{ag}}}[$__rate_interval])))",
                          f"p{round(q * 100)}" + (" {{" + by.strip(", ") + "}}" if by else "")) for q in (0.5, 0.99)))

    panels = [
        text("Built only on the OpenTelemetry GenAI agent metrics, so it works for any agent or framework that "
             "emits them. A task is an outermost agent invocation; failures are invocations that ended with an "
             "error.type. Runbooks: `slo/runbooks/agent-*.md` in the repo."),
        row("SLOs"), *slo_panels("genai-agents"),
        row("Tasks"),
        timeseries("Tasks per second by outcome", targets(
            (f'sum(rate({runs}_count{{{root},error_type=""}}[$__rate_interval]))', "ok"),
            (f'sum by (error_type) (rate({runs}_count{{{root},error_type!=""}}[$__rate_interval]))', "{{error_type}}")),
            "reqps", w=8, stack=True),
        timeseries("Task failure ratio", targets(
            (f'sum by (gen_ai_agent_name) (rate({runs}_count{{{root},error_type!=""}}[$__rate_interval])) / '
             f"sum by (gen_ai_agent_name) (rate({runs}_count{{{root}}}[$__rate_interval]))", "{{gen_ai_agent_name}}")),
            "percentunit", w=8, desc="The SLO allows 5%."),
        timeseries("Task duration p50 / p99", quantiles(runs), "s", w=8),
        row("Steps per task"),
        timeseries("Runaway ratio: more than 8 tool calls", targets(
            (f"1 - sum by (gen_ai_agent_name) (rate(gen_ai_invoke_agent_tool_calls_bucket{{{ag},le=~\"8|8[.]0\"}}[$__rate_interval])) / "
             f"sum by (gen_ai_agent_name) (rate(gen_ai_invoke_agent_tool_calls_count{{{ag}}}[$__rate_interval]))",
             "{{gen_ai_agent_name}}")), "percentunit", w=8, desc="The SLO allows 1%. Usually loops."),
        timeseries("Tool calls per invocation p50 / p99", quantiles("gen_ai_invoke_agent_tool_calls"), w=8,
                   desc="Read from histogram buckets 1, 2, 4, 8, 16...: values between them are estimates."),
        timeseries("Model calls per invocation p50 / p99", quantiles("gen_ai_invoke_agent_inference_calls"), w=8,
                   desc="Each is a paid model call. Rising with tool calls flat: the model is re-asking."),
        row("Tools"),
        timeseries("Tool calls per second by tool", targets(
            (f"sum by (gen_ai_tool_name) (rate({tools}_count{{{ag}}}[$__rate_interval]))", "{{gen_ai_tool_name}}")),
            "reqps", w=8),
        timeseries("Tool errors per second by tool and type", targets(
            (f'sum by (gen_ai_tool_name, error_type) (rate({tools}_count{{{ag},error_type!=""}}[$__rate_interval]))',
             "{{gen_ai_tool_name}} {{error_type}}")), "reqps", w=8, stack=True,
            desc="The SLO allows 2% of calls to fail."),
        timeseries("Tool duration p95 by tool", targets(
            (f"histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate({tools}_bucket{{{ag}}}[$__rate_interval])))",
             "{{gen_ai_tool_name}}")), "s", w=8),
    ]
    return dashboard("genai-agents", "GenAI agents (vendor-neutral)",
                     "Agent tasks from OpenTelemetry GenAI agent metrics: success, runaways, tools.", panels,
                     [variable("agent", "Agent", "label_values(gen_ai_invoke_agent_duration_seconds_count, gen_ai_agent_name)")])


DASHBOARDS = {"genai-inference.json": genai_inference, "agent-gateway.json": agent_gateway,
              "genai-agents.json": genai_agents}


def render() -> dict[str, str]:
    return {name: json.dumps(build(), indent=2, ensure_ascii=False) + "\n" for name, build in DASHBOARDS.items()}


def queries(board: dict) -> list[tuple[str, str]]:
    return [(p["title"], t["expr"]) for p in board["panels"] for t in p.get("targets", [])]


def check(url: str) -> int:
    """Run each panel query over the last hour, with the variables set to match everything."""
    failed = 0
    for name, content in render().items():
        for title, expr in queries(json.loads(content)):
            q = (expr.replace("$__rate_interval", "2m").replace('"$tenant"', '".*"')
                 .replace('"$provider"', '".*"').replace('"$agent"', '".*"'))
            try:
                with urllib.request.urlopen(f"{url}/api/v1/query?" + urllib.parse.urlencode({"query": q})) as r:
                    n = len(json.load(r)["data"]["result"])
                print(f"ok    {n:3d} series  {name}: {title}")
            except urllib.error.HTTPError as exc:
                failed += 1
                print(f"FAIL  {name}: {title}: {json.load(exc).get('error')}")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", metavar="PROMETHEUS_URL", help="run every panel query instead of writing JSON")
    args = ap.parse_args()
    if args.check:
        return check(args.check.rstrip("/"))
    for name, content in render().items():
        (HERE / name).write_text(content)
        print(f"wrote {HERE.relative_to(Path.cwd()) / name if HERE.is_relative_to(Path.cwd()) else HERE / name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Run a chaos experiment against the local stack and record a timeline.

    python -m chaos.run provider-errors        # or: provider-errors-try, failover, slow-first-token; --list for all

Needs the compose stack (make up): Prometheus with the SLO rules, and the OTel Collector. The run starts its own
fake upstream (chaos/upstream.py, port 8101) and gateway (config/gateway.chaos.yaml, port 8100), sends varied
traffic, injects the fault, waits for the expected alerts, runs the runbook's first checks, removes the fault
and waits for the page to clear. The timeline goes to chaos/results/<time>-<experiment>/ and, as annotations
tagged `chaos`, onto the Grafana dashboards.

It costs nothing: every model is fake. Its errors do land in the local Prometheus, and so in the SLO numbers.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
GATEWAY, UPSTREAM = "http://127.0.0.1:8100", "http://127.0.0.1:8101"


@dataclass
class Experiment:
    about: str
    fault: dict
    route: str
    stream: bool
    expect: list[tuple[str, str]]  # (alertname, severity) that must fire
    silent: list[str] = field(default_factory=list)  # alertnames that must not fire
    checks: list[tuple[str, str]] = field(default_factory=list)  # (runbook step, PromQL) run once it fires
    workers: int = 4
    breaker: dict = field(default_factory=dict)  # changes to reliability.breaker in config/gateway.chaos.yaml


REQUEST_CHECKS = [
    ("request-errors.md step 1: failing routes and tiers",
     'sum by (gw_route_mode, gw_tier) (rate(gw_requests_total{gw_outcome="error"}[5m]))'),
    ("request-errors.md step 2: provider error types",
     'sum by (gen_ai_provider_name, error_type) (rate(gen_ai_client_inference_duration_seconds_count{error_type!=""}[5m]))'),
    ("provider-call-errors.md step 4: breaker state (2 = open)", "max by (gen_ai_provider_name) (gw_breaker_state)"),
]

EXPERIMENTS = {
    "provider-errors": Experiment(
        about="60% of upstream calls return HTTP 500, on a fixed route (small_only) that can't fail over. "
              "Retries recover some calls; the rest reach clients as errors.",
        fault={"mode": "error", "rate": 0.6, "status": 500}, route="small_only", stream=False,
        expect=[("GatewayRequestErrors", "page")], checks=REQUEST_CHECKS),
    "provider-errors-try": Experiment(
        about="The provider-errors fault with breaker.without_fallback: try, so an open breaker doesn't refuse "
              "requests that have nowhere else to go. Fewer should reach clients as errors, still enough to page.",
        fault={"mode": "error", "rate": 0.6, "status": 500, "random": True}, route="small_only", stream=False,
        expect=[("GatewayRequestErrors", "page")], checks=REQUEST_CHECKS, breaker={"without_fallback": "try"}),
    "failover": Experiment(
        about="Every upstream call returns HTTP 500, on the routed path, which fails over to another tier. "
              "Clients should keep getting answers: the provider SLO opens a ticket, nothing pages.",
        fault={"mode": "error", "rate": 1.0, "status": 500}, route="routed", stream=False,
        expect=[("GenAIProviderCallErrors", "ticket")], silent=["GatewayRequestErrors"],
        checks=REQUEST_CHECKS + [
            ("provider-call-errors.md step 5: failovers per second",
             "sum by (gw_failover_from, gw_failover_to, error_type) (rate(gw_failovers_total[5m]))")]),
    "slow-first-token": Experiment(
        about="Half of upstream streams wait 6 s before their first chunk, on a fixed route (small_only).",
        fault={"mode": "latency", "rate": 0.5, "delay_s": 6}, route="small_only", stream=True, workers=8,
        expect=[("GatewaySlowFirstToken", "page"), ("GenAISlowFirstChunk", "ticket")],
        checks=[
            ("slow-first-token.md step 1: p95 first chunk per provider and model",
             "histogram_quantile(0.95, sum by (le, gen_ai_provider_name, gen_ai_request_model) "
             "(rate(gen_ai_client_inference_time_to_first_chunk_seconds_bucket[10m])))"),
            ("slow-first-token.md step 3: p95 first token per tier and cache result",
             "histogram_quantile(0.95, sum by (le, gw_tier, gw_cache_result) "
             "(rate(gw_request_time_to_first_token_seconds_bucket[10m])))")]),
}


class Run:
    def __init__(self, name: str, exp: Experiment, prometheus: str, grafana: str):
        self.name, self.exp, self.prom, self.grafana = name, exp, prometheus.rstrip("/"), grafana.rstrip("/")
        self.t0 = time.time()
        self.injected_at: float | None = None
        self.events: list[dict] = []
        self.phase = "baseline"
        self.requests: dict[str, dict[str, int]] = {}
        self.first_client_error: float | None = None
        self.last_client_error: float | None = None
        self.preexisting: set[tuple[str, str]] = set()  # firing before the fault: not detections
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.alerts: dict[tuple[str, str], dict] = {}  # (name, severity) -> {pending, firing, resolved}
        self.check_results: list[dict] = []
        self.paused_s = 0.0  # time the host slept during the run: timings that span it are wrong
        self._last_tick = time.time()

    # --- timeline ---

    def event(self, text: str, at: float | None = None, annotate: bool = True) -> None:
        at = at or time.time()
        self.events.append({"at": at, "text": text})
        print(f"[{self.offset(at)}] {text}", flush=True)
        if annotate:
            try:
                httpx.post(f"{self.grafana}/api/annotations", timeout=3, json={
                    "time": int(at * 1000), "tags": ["chaos", self.name], "text": f"{self.name}: {text}"})
            except httpx.HTTPError:
                pass  # Grafana is optional

    def offset(self, at: float) -> str:
        ref = self.injected_at or self.t0
        sign = "-" if at < ref else "+"
        s = int(abs(at - ref))
        return f"T{sign}{s // 60:02d}:{s % 60:02d}"

    # --- traffic ---

    def _worker(self, i: int) -> None:
        with httpx.Client(base_url=GATEWAY, timeout=60) as client:
            while not self.stop.is_set():
                prompt = f"Give me one fact about the number {uuid.uuid4().int % 100000}."  # never a cache hit
                body = {"messages": [{"role": "user", "content": prompt}], "stream": self.exp.stream}
                headers = {"x-gw-route": self.exp.route, "x-gw-tenant": "chaos"}
                try:
                    if self.exp.stream:
                        with client.stream("POST", "/v1/chat/completions", json=body, headers=headers) as r:
                            text = "".join(r.iter_lines())
                            ok = r.status_code == 200 and '"error"' not in text
                    else:
                        r = client.post("/v1/chat/completions", json=body, headers=headers)
                        ok = r.status_code == 200
                except httpx.HTTPError:
                    ok = False
                with self.lock:
                    counts = self.requests.setdefault(self.phase, {"ok": 0, "error": 0})
                    counts["ok" if ok else "error"] += 1
                    if not ok and self.phase != "baseline":
                        self.first_client_error = self.first_client_error or time.time()
                        self.last_client_error = time.time()
                time.sleep(1)

    # --- Prometheus ---

    def query(self, expr: str) -> list[dict]:
        r = httpx.get(f"{self.prom}/api/v1/query", params={"query": expr}, timeout=10)
        r.raise_for_status()
        return r.json()["data"]["result"]

    def tick(self) -> None:
        """Notice a sleep: a 10 s wait that took minutes means the laptop (and the stack in it) was paused."""
        now = time.time()
        gap = now - self._last_tick
        if gap > 60:
            self.paused_s += gap
            self.event(f"the host was asleep or paused for {gap / 60:.0f} min: timings across this are not "
                       "reliable", annotate=False)
        self._last_tick = now

    def poll_alerts(self) -> None:
        r = httpx.get(f"{self.prom}/api/v1/alerts", timeout=10)
        r.raise_for_status()
        now, seen = time.time(), set()
        for a in r.json()["data"]["alerts"]:
            key = (a["labels"]["alertname"], a["labels"].get("severity", ""))
            seen.add(key)
            if key in self.preexisting:
                continue
            state = self.alerts.setdefault(key, {})
            if a["state"] == "pending" and "pending" not in state:
                state["pending"] = now
                self.event(f"{key[0]} ({key[1]}) pending", now)
            if a["state"] == "firing" and "firing" not in state:
                state["firing"] = now
                state.setdefault("pending", now)
                self.event(f"{key[0]} ({key[1]}) FIRING", now)
        for key, state in self.alerts.items():
            if key not in seen and "firing" in state and "resolved" not in state:
                state["resolved"] = now
                self.event(f"{key[0]} ({key[1]}) resolved", now)

    def run_checks(self) -> None:
        for step, expr in self.exp.checks:
            # Zero rows are the counters the gateway reports at startup: noise in a timeline.
            rows = [({k: v for k, v in r["metric"].items() if k not in ("instance", "job")}, r["value"][1])
                    for r in self.query(expr) if r["value"][1] not in ("0", "NaN")]
            self.check_results.append({"step": step, "query": expr, "at": time.time(), "rows": rows})
            print(f"    {step}: " + "; ".join(f"{lbl} = {_fmt(v)}" for lbl, v in rows), flush=True)

    def firing(self, key) -> bool:
        return "firing" in self.alerts.get(key, {})

    def active(self, key) -> bool:
        s = self.alerts.get(key, {})
        return "firing" in s and "resolved" not in s

    # --- the experiment ---

    def execute(self, baseline_s: float, detect_timeout_s: float, recover_timeout_s: float) -> bool:
        self.preexisting = self._firing_now()
        already = [k for k in self.exp.expect if k in self.preexisting]
        if already:
            sys.exit(f"{already} already firing: a timeline would mean nothing. Wait for it to clear.")
        if self.preexisting:
            self.event("already firing before the run, left out of the timeline: "
                       + ", ".join(f"{n} ({s})" for n, s in sorted(self.preexisting)), annotate=False)
        pool = ThreadPoolExecutor(self.exp.workers)
        for i in range(self.exp.workers):
            pool.submit(self._worker, i)
        self.event(f"traffic started: {self.exp.workers} clients, route {self.exp.route}, "
                   f"{'streamed' if self.exp.stream else 'not streamed'}")
        time.sleep(baseline_s)

        self.phase = "fault"
        httpx.put(f"{UPSTREAM}/chaos", json=self.exp.fault, timeout=5).raise_for_status()
        self.injected_at = time.time()
        self.event(f"fault injected: {json.dumps(self.exp.fault)}", self.injected_at)

        deadline = time.time() + detect_timeout_s
        checked = False
        self._last_tick = time.time()
        while time.time() < deadline and not all(self.firing(k) for k in self.exp.expect):
            time.sleep(10)
            self.tick()
            self.poll_alerts()
            if not checked and any(self.firing(k) for k in self.exp.expect):
                print("  runbook checks:", flush=True)
                self.run_checks()
                checked = True
                self.event("runbook checks run", annotate=False)
        if not checked:
            self.run_checks()

        self.phase = "recovery"
        httpx.put(f"{UPSTREAM}/chaos", json={"mode": "ok"}, timeout=5).raise_for_status()
        recovered_at = time.time()
        self.event("fault removed", recovered_at)

        pages = [k for k in self.exp.expect if k[1] == "page" and self.firing(k)]
        deadline = time.time() + recover_timeout_s
        self._last_tick = time.time()
        while time.time() < deadline and any(self.active(k) for k in pages):
            time.sleep(10)
            self.tick()
            self.poll_alerts()
        time.sleep(30)  # a little clean traffic after the page clears
        self.poll_alerts()
        if self.first_client_error:
            self.event("first error seen by a client", self.first_client_error, annotate=False)
            self.event("last error seen by a client", self.last_client_error, annotate=False)
        self.stop.set()
        pool.shutdown(wait=True)
        self.event("traffic stopped")
        return self.report(recovered_at)

    def _firing_now(self) -> set[tuple[str, str]]:
        r = httpx.get(f"{self.prom}/api/v1/alerts", timeout=10)
        r.raise_for_status()
        return {(a["labels"]["alertname"], a["labels"].get("severity", ""))
                for a in r.json()["data"]["alerts"] if a["state"] == "firing"}

    # --- results ---

    def report(self, recovered_at: float) -> bool:
        detected = {f"{n} ({s})": self.alerts[(n, s)]["firing"] - self.injected_at
                    for n, s in self.exp.expect if self.firing((n, s))}
        missed = [f"{n} ({s})" for n, s in self.exp.expect if not self.firing((n, s))]
        noisy = sorted({n for n, s in self.alerts if n in self.exp.silent and self.firing((n, s))})
        cleared = {f"{n} ({s})": self.alerts[(n, s)]["resolved"] - recovered_at
                   for (n, s), st in self.alerts.items() if "resolved" in st and "firing" in st}
        passed = not missed and not noisy and not self.paused_s

        stamp = datetime.fromtimestamp(self.t0, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = ROOT / "chaos" / "results" / f"{stamp}-{self.name}"
        out.mkdir(parents=True, exist_ok=True)
        data = {"experiment": self.name, "about": self.exp.about, "fault": self.exp.fault, "route": self.exp.route,
                "stream": self.exp.stream, "passed": passed, "detected_after_s": detected, "missed": missed,
                "should_have_stayed_silent": noisy, "cleared_after_fix_s": cleared,
                "paused_s": self.paused_s, "requests_by_phase": self.requests, "events": self.events, "checks": self.check_results}
        (out / "timeline.json").write_text(json.dumps(data, indent=2, default=str) + "\n")
        (out / "timeline.md").write_text(self.markdown(data))
        print(f"\n{'PASSED' if passed else 'FAILED'}: results in {out.relative_to(ROOT)}/timeline.md")
        return passed

    def markdown(self, d: dict) -> str:
        when = datetime.fromtimestamp(self.t0, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines = [f"# Chaos run: {self.name}", "", f"{when}. {self.exp.about}", "",
                 f"- **Fault:** `{json.dumps(self.exp.fault)}` on the upstream behind the `small` tier",
                 f"- **Traffic:** {self.exp.workers} clients, about 1 request per second each, route "
                 f"`{self.exp.route}`, {'streamed' if self.exp.stream else 'not streamed'}, every prompt different",
                 f"- **Result:** {'passed' if d['passed'] else 'FAILED'}"
                 + (f" (the host slept for {d['paused_s'] / 60:.0f} min during the run: rerun it)" if d["paused_s"] else ""),
                 ""]
        lines += ["| Alert | Fired after the fault | Cleared after the fix |", "|---|---|---|"]
        for n, s in self.exp.expect:
            key = f"{n} ({s})"
            fired = _dur(d["detected_after_s"].get(key)) if key in d["detected_after_s"] else "**did not fire**"
            lines.append(f"| {key} | {fired} | {_dur(d['cleared_after_fix_s'].get(key))} |")
        for n in self.exp.silent:
            lines.append(f"| {n} (must stay silent) | {'**fired**' if n in d['should_have_stayed_silent'] else 'silent'} | |")
        lines += ["", "| Phase | Requests | Errors seen by clients |", "|---|---|---|"]
        for phase, c in d["requests_by_phase"].items():
            total = c["ok"] + c["error"]
            lines.append(f"| {phase} | {total} | {c['error']} ({c['error'] / total:.0%}) |" if total else f"| {phase} | 0 | |")
        lines += ["", "## Timeline", "", "T is the moment the fault was injected.", ""]
        for e in sorted(self.events, key=lambda e: e["at"]):
            lines.append(f"- `{self.offset(e['at'])}` {e['text']}")
        lines += ["", "## Runbook checks when the alert fired", ""]
        for c in self.check_results:
            lines.append(f"**{c['step']}** (`{self.offset(c['at'])}`)")
            lines.append("")
            lines += [f"- `{_labels(lbl)}`: {_fmt(v)}" for lbl, v in c["rows"]] or ["- no series"]
            lines.append("")
        lines += ["A page clears once both of its windows are back under the threshold: up to 30 minutes after a",
                  "short incident, for the 6x page's 30-minute window. Tickets use 2-hour and longer windows, so they",
                  "stay open for hours after the fix by design.", ""]
        return "\n".join(lines)


def _fmt(v: str) -> str:
    try:
        return f"{float(v):.3g}"
    except ValueError:
        return v


def _dur(s: float | None) -> str:
    return "" if s is None else f"{int(s) // 60}m {int(s) % 60:02d}s"


def _labels(lbl: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(lbl.items())) or "(all)"


def _wait_up(url: str, what: str, proc: subprocess.Popen, timeout_s: float = 20) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if proc.poll() is not None:
            sys.exit(f"{what} exited early; see its log in the results folder")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    sys.exit(f"{what} did not start at {url}")


def ensure_free(*ports: int) -> None:
    """Exit if a port is taken: whatever holds it would answer the health checks and get the run's traffic."""
    for port in ports:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                sys.exit(f"port {port} is already in use: is another `make agent`, `make chaos` or "
                         "`make litellm-demo` still running?")


UVICORN = [sys.executable, "-m", "uvicorn", "--log-level", "warning"]


def start_upstream(logs: Path) -> subprocess.Popen:
    """The fake upstream on 8101, already answering."""
    logs.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(UVICORN + ["chaos.upstream:app", "--port", "8101"], cwd=ROOT,
                            stdout=open(logs / "upstream.log", "w"), stderr=subprocess.STDOUT)
    _wait_up(f"{UPSTREAM}/chaos", "chaos upstream", proc)
    return proc


@contextlib.contextmanager
def stack(logs: Path, breaker: dict | None = None):
    """The fake upstream on 8101 and a gateway on 8100 using config/gateway.chaos.yaml, stopped on exit.
    Telemetry goes to OTEL_EXPORTER_OTLP_ENDPOINT, by default the local collector."""
    ensure_free(8101, 8100)
    config = ROOT / "config/gateway.chaos.yaml"
    if breaker:
        cfg = yaml.safe_load(config.read_text())
        cfg["reliability"]["breaker"].update(breaker)
        logs.mkdir(parents=True, exist_ok=True)
        config = logs / "gateway.yaml"
        config.write_text(yaml.safe_dump(cfg))
    env = {**os.environ, "GW_CONFIG": str(config),
           "OTEL_EXPORTER_OTLP_ENDPOINT": os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")}
    env.pop("GW_ENV_FILE", None)
    procs = []
    try:
        procs.append(start_upstream(logs))
        procs.append(subprocess.Popen(UVICORN + ["gateway.main:app", "--port", "8100"], cwd=ROOT, env=env,
                                      stdout=open(logs / "gateway.log", "w"), stderr=subprocess.STDOUT))
        _wait_up(f"{GATEWAY}/healthz", "gateway", procs[-1])
        yield
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=10)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("experiment", nargs="?", choices=sorted(EXPERIMENTS))
    ap.add_argument("--list", action="store_true", help="describe the experiments and exit")
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--grafana", default="http://localhost:3000")
    ap.add_argument("--baseline-s", type=float, default=90, help="healthy traffic before the fault")
    ap.add_argument("--detect-timeout-s", type=float, default=900)
    ap.add_argument("--recover-timeout-s", type=float, default=2400,
                    help="how long to wait for the page to clear; its slower window is 30 minutes")
    args = ap.parse_args()
    if args.list or not args.experiment:
        for name, exp in EXPERIMENTS.items():
            print(f"{name}: {exp.about}\n  expects: {', '.join(f'{n} ({s})' for n, s in exp.expect)}"
                  + (f"; silent: {', '.join(exp.silent)}" if exp.silent else ""))
        return 0

    try:
        if not httpx.get(f"{args.prometheus}/api/v1/rules", timeout=3).json()["data"]["groups"]:
            sys.exit("Prometheus has no rules loaded: run `make up` (it mounts slo/rules)")
    except httpx.HTTPError:
        sys.exit(f"Prometheus is not reachable at {args.prometheus}: run `make up`")

    with stack(ROOT / "chaos" / "results" / "logs", EXPERIMENTS[args.experiment].breaker):
        run = Run(args.experiment, EXPERIMENTS[args.experiment], args.prometheus, args.grafana)
        return 0 if run.execute(args.baseline_s, args.detect_timeout_s, args.recover_timeout_s) else 1


if __name__ == "__main__":
    sys.exit(main())

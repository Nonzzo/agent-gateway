"""The vendor-neutral SLO pack against a different gateway: LiteLLM.

    make up
    make litellm-demo

Starts the fake upstream (8101) and LiteLLM in Docker (4000, deploy/litellm/config.yaml) on the stack's
network, then runs the reference agent through LiteLLM in three phases: healthy, agent faults (loops and
tool errors), and model errors. At the end it shows what reached Prometheus: LiteLLM's own metric names,
and the copies the Collector bridge (deploy/otel-collector.yaml, transform/litellm) makes for the SLO pack.
Everything is stopped afterwards. Free: the model and tools are fake.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import time

import httpx

from agents.reference import Agent, AgentTelemetry, run_tasks
from chaos.run import ROOT, UPSTREAM, ensure_free, start_upstream

IMAGE = "ghcr.io/berriai/litellm:v1.114.1"  # checked 2026-12-18: the newest release on PyPI
CONTAINER = "agent-gateway-litellm-demo"
NETWORK = "deploy_default"  # the compose stack's network, so LiteLLM reaches the collector by name
LITELLM = "http://127.0.0.1:4000"
PROMETHEUS = "http://localhost:9090"
MODEL = "chaos-model"

PHASES = [  # name, model fault, tool fault, seconds (scaled by --scale)
    ("healthy", {"mode": "ok"}, {"mode": "ok"}, 60),
    ("agent faults: 20% of tasks loop, 30% of tool calls fail", {"mode": "loop", "rate": 0.2},
     {"mode": "error", "rate": 0.3}, 90),
    ("model errors: every upstream call returns 500", {"mode": "error", "rate": 1.0, "status": 500},
     {"mode": "ok"}, 30),
]


def _litellm(key: str) -> None:
    if NETWORK not in subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"],
                                     capture_output=True, text=True, check=True).stdout.split():
        sys.exit(f"docker network {NETWORK} not found: run `make up` first")
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    subprocess.run([
        "docker", "run", "-d", "--name", CONTAINER, "--network", NETWORK, "-p", "127.0.0.1:4000:4000",
        "-v", f"{ROOT / 'deploy/litellm/config.yaml'}:/app/config.yaml:ro",
        "-e", f"LITELLM_MASTER_KEY={key}",  # made up for this run; LiteLLM refuses to start without one
        "-e", "LITELLM_OTEL_V2=true", "-e", "LITELLM_OTEL_INTEGRATION_ENABLE_METRICS=true",
        "-e", "OTEL_EXPORTER=otlp_http", "-e", "OTEL_ENDPOINT=http://otel-collector:4318",
        "-e", "OTEL_SERVICE_NAME=litellm", "-e", "OTEL_METRIC_EXPORT_INTERVAL=5000",  # SDK default: 60 s
        IMAGE, "--config", "/app/config.yaml", "--port", "4000"], capture_output=True, text=True, check=True)
    deadline = time.time() + 180  # the first start pulls the image
    while time.time() < deadline:
        try:
            if httpx.get(f"{LITELLM}/health/liveliness", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    logs = subprocess.run(["docker", "logs", "--tail", "20", CONTAINER], capture_output=True, text=True)
    sys.exit(f"LiteLLM did not start:\n{logs.stdout}{logs.stderr}")


def _query(expr: str) -> list[tuple[dict, float]]:
    r = httpx.get(f"{PROMETHEUS}/api/v1/query", params={"query": expr}, timeout=10).json()
    return [(row["metric"], float(row["value"][1])) for row in r["data"]["result"]]


def _report(minutes: int) -> str:
    window = f"[{minutes}m]"
    lines = ["", "What reached Prometheus (this run):"]
    for title, expr in [
        ("LiteLLM's own metric (older GenAI conventions), by error_type",
         f'sum by (error_type) (increase(gen_ai_client_operation_duration_seconds_count{{job="litellm"}}{window}))'),
        ("Copied by the Collector bridge to the name the SLO pack reads, error types mapped",
         f'sum by (error_type) (increase(gen_ai_client_inference_duration_seconds_count{{job="litellm"}}{window}))'),
        ("Agent tasks (emitted by the agent: no bridge needed), by error_type",
         f'sum by (error_type) (increase(gen_ai_invoke_agent_duration_seconds_count{{job="reference-agent"}}{window}))'),
    ]:
        lines.append(f"  {title}:")
        rows = [(m, v) for m, v in _query(expr) if v >= 0.5]
        lines += [f"    {m.get('error_type') or 'ok':<24} {v:8.0f}" for m, v in sorted(rows, key=lambda r: -r[1])]
        if not rows:
            lines.append("    (nothing)")
    rows = _query(f'sum(rate(gen_ai_client_inference_duration_seconds_count{{job="litellm"}}{window}))')
    lines.append("  Slightly under the agent's own counts: rate() can't see each new series' first export.")
    lines.append("  " + ("The SLO pack's queries see LiteLLM." if rows and rows[0][1] > 0 else
                         "The SLO pack's queries see nothing from LiteLLM: is the bridge in the collector config?"))
    return "\n".join(lines)


async def _run(key: str, scale: float) -> None:
    tel = AgentTelemetry()
    async with httpx.AsyncClient(base_url=LITELLM, timeout=60, headers={"authorization": f"Bearer {key}"}) as gw, \
            httpx.AsyncClient(base_url=f"{UPSTREAM}/tools", timeout=10) as tools:
        agent = Agent(gw, tools, tel, model=MODEL)
        try:
            for name, model_fault, tool_fault, seconds in PHASES:
                httpx.put(f"{UPSTREAM}/chaos", json=model_fault, timeout=5).raise_for_status()
                httpx.put(f"{UPSTREAM}/chaos/tools", json=tool_fault, timeout=5).raise_for_status()
                print(f"\n== {name} ({seconds * scale:.0f} s)", flush=True)
                summary = await run_tasks(agent, tasks=None, duration_s=seconds * scale, concurrency=4, rate=1)
                print(summary.text(), flush=True)
        finally:
            tel.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scale", type=float, default=1.0, help="multiply every phase's length")
    args = ap.parse_args()
    try:
        httpx.get(f"{PROMETHEUS}/-/ready", timeout=3).raise_for_status()
    except httpx.HTTPError:
        sys.exit(f"Prometheus is not reachable at {PROMETHEUS}: run `make up`")
    ensure_free(8101, 4000)
    os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    key = "sk-demo-" + secrets.token_hex(12)
    upstream = start_upstream(ROOT / "chaos" / "results" / "logs")
    started = time.time()
    try:
        print(f"starting LiteLLM ({IMAGE})...", flush=True)
        _litellm(key)
        asyncio.run(_run(key, args.scale))
        time.sleep(10)  # two of LiteLLM's 5 s metric exports, before it stops
    finally:
        subprocess.run(["docker", "stop", "-t", "10", CONTAINER], capture_output=True)
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
        upstream.terminate()
        upstream.wait(timeout=10)
    time.sleep(15)  # the collector's last metrics, scraped by Prometheus every 5 s
    print(_report(max(5, round((time.time() - started) / 60) + 1)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

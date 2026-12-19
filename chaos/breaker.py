"""Compare breaker.without_fallback refuse and try on a route with no fallback, side by side.

    make breaker-compare

For a half-working provider (60% of calls fail, at random) and a dead one (100%), it runs gateways with each
setting at the same time, with 4 clients at about 1 request per second each, and reports what clients saw and how
many calls reached the provider. Takes about 2 minutes: the breaker works in 30 s cycles, so a shorter run would
mostly measure the moment it opens. Free, and it sends no telemetry, so it doesn't touch the SLO numbers.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
import uuid

import httpx
import yaml

from .run import ROOT, UVICORN, _wait_up, ensure_free

FIRST_PORT = 8110
# fault rate -> gateways per setting: more for the partial fault, whose result depends on chance
REPEATS = {0.6: 3, 1.0: 1}


def _client(url: str, stop: threading.Event, seen: list) -> None:
    with httpx.Client(base_url=url, timeout=60) as client:
        while not stop.is_set():
            body = {"messages": [{"role": "user", "content": f"Give me one fact about {uuid.uuid4().hex}."}]}
            t0 = time.perf_counter()
            r = client.post("/v1/chat/completions", json=body,
                            headers={"x-gw-route": "small_only", "x-gw-tenant": "chaos"})
            seen.append((r.status_code == 200, time.perf_counter() - t0))
            time.sleep(1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=100)
    args = ap.parse_args()
    base = yaml.safe_load((ROOT / "config/gateway.chaos.yaml").read_text())
    logs = ROOT / "chaos" / "results" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    arms = [(rate, mode, n) for rate, reps in REPEATS.items() for mode in ("refuse", "try") for n in range(reps)]
    ports = range(FIRST_PORT, FIRST_PORT + 2 * len(arms))
    ensure_free(*ports)
    env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_") and k != "GW_ENV_FILE"}
    procs, stop, waits = [], threading.Event(), []

    def start(app: str, port: int, extra: dict) -> None:
        with open(logs / f"breaker-{port}.log", "w") as log:
            procs.append(subprocess.Popen(UVICORN + [app, "--port", str(port)], cwd=ROOT, env={**env, **extra},
                                          stdout=log, stderr=subprocess.STDOUT))

    try:
        for i, (_, mode, _) in enumerate(arms):
            up, gw = FIRST_PORT + 2 * i, FIRST_PORT + 2 * i + 1
            cfg = {**base, "reliability": {**base["reliability"], "breaker": {
                **base["reliability"]["breaker"], "without_fallback": mode}}}
            cfg["tiers"] = {**base["tiers"], "small": {**base["tiers"]["small"],
                                                      "base_url": f"http://127.0.0.1:{up}/v1"}}
            path = logs / f"breaker-{gw}.yaml"
            path.write_text(yaml.safe_dump(cfg))
            start("chaos.upstream:app", up, {})
            start("gateway.main:app", gw, {"GW_CONFIG": str(path)})
        for i, (rate, _, _) in enumerate(arms):
            up, gw = FIRST_PORT + 2 * i, FIRST_PORT + 2 * i + 1
            _wait_up(f"http://127.0.0.1:{up}/chaos", "upstream", procs[2 * i], 40)
            _wait_up(f"http://127.0.0.1:{gw}/healthz", "gateway", procs[2 * i + 1], 40)
            httpx.put(f"http://127.0.0.1:{up}/chaos",
                      json={"mode": "error", "rate": rate, "random": True}).raise_for_status()
        seen = [[] for _ in arms]
        for i in range(len(arms)):
            for _ in range(4):
                waits.append(threading.Thread(target=_client, daemon=True,
                                              args=(f"http://127.0.0.1:{FIRST_PORT + 2 * i + 1}", stop, seen[i])))
                waits[-1].start()
        time.sleep(args.seconds)
        stop.set()
        for t in waits:
            t.join(timeout=30)
        calls = [httpx.get(f"http://127.0.0.1:{FIRST_PORT + 2 * i}/chaos").json()["calls"] for i in range(len(arms))]
    finally:
        stop.set()
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=10)

    print("| Provider calls failing | without_fallback | Requests | Failed | Each run | Median time to an error "
          "| Provider calls per request |\n|---|---|---|---|---|---|---|")
    for rate in REPEATS:
        for mode in ("refuse", "try"):
            idx = [i for i, a in enumerate(arms) if a[:2] == (rate, mode)]
            rows = [r for i in idx for r in seen[i]]
            errors = sorted(t for ok, t in rows if not ok)
            each = ", ".join(f"{sum(not ok for ok, _ in seen[i]) / len(seen[i]):.0%}" for i in idx)
            wait = f"{errors[len(errors) // 2] * 1000:.0f} ms" if errors else "none"
            print(f"| {rate:.0%} | {mode} | {len(rows)} | {len(errors) / len(rows):.1%} | {each} | {wait} "
                  f"| {sum(calls[i] for i in idx) / len(rows):.2f} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())

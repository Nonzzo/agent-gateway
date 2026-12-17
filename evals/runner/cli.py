from __future__ import annotations

import argparse
import asyncio
import json

from gateway.router import available_modes

from .report import load_summaries, measure_difficulty, render_markdown, router_regret, write_points_csv
from .run import run_eval


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m evals.runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="replay tasks through the gateway and score them")
    r.add_argument("--tasks", default="evals/tasks/family_a.jsonl")
    r.add_argument("--split", choices=["dev", "holdout", "all"], default="holdout")
    r.add_argument("--route", choices=available_modes(), required=True)
    r.add_argument("--k", type=int, default=5, help="rollouts per task")
    r.add_argument("--label", required=True)
    r.add_argument("--base-url", default="http://localhost:8000")
    r.add_argument("--inprocess", action="store_true", help="run the app in-process (no server)")
    r.add_argument("--config", default="config/gateway.mock.yaml", help="gateway config (with --inprocess)")
    r.add_argument("--mock-oracle", action="store_true", help="pipeline check only; results are NOT real")
    r.add_argument("--concurrency", type=int, default=8)
    r.add_argument("--temperature", type=float, default=None,
                   help="omit for Anthropic tiers (API 2026-10-21 rejects it) and DeepSeek thinking mode (ignored)")
    r.add_argument("--max-tokens", type=int, default=None)
    r.add_argument("--stream", action="store_true", help="ask for streamed answers and record time to first token")
    r.add_argument("--cache", action="store_true",
                   help="let the gateway's answer cache serve rollouts (off by default: rollouts stay independent)")
    r.add_argument("--limit", type=int, default=0, help="debug: only the first N tasks")
    r.add_argument("--out", default="evals/results")

    rep = sub.add_parser("report", help="compare runs as a markdown table (+ optional CSV)")
    rep.add_argument("--results", default="evals/results")
    rep.add_argument("--csv", default=None)
    rep.add_argument("--failure-cost", type=float, default=None,
                     help="USD to put one failed task right (e.g. human rework); adds a total-cost table")

    reg = sub.add_parser("regret", help="compare a routed run with the best tier per task")
    reg.add_argument("--controls", nargs="+", required=True, help="rollouts files of the fixed-tier runs")
    reg.add_argument("--routed", required=True, help="rollouts file of the routed run")
    reg.add_argument("--failure-cost", type=float, required=True)

    d = sub.add_parser("measure-difficulty", help="derive measured difficulty from a small_only rollouts file")
    d.add_argument("--rollouts", required=True)
    d.add_argument("--out", default="evals/tasks/family_a.measured.json")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "run":
        s = asyncio.run(run_eval(args))
        sr = s["success_rate"]
        print(f"{s['label']}: success={sr['mean']:.3f} [{sr['ci95'][0]:.3f}, {sr['ci95'][1]:.3f}] "
              f"cost/rollout=${s['cost_usd']['per_rollout']:.6f} errors={s['error_rate']:.3f}"
              f"{'  (MOCK ORACLE: pipeline check only)' if s['synthetic_mock'] else ''}")
        if s.get("truncated_rate", 0) > 0:
            print(f"  WARNING: {s['truncated_rate']:.1%} of rollouts hit max_tokens; raise default_max_tokens "
                  "for that tier before trusting these numbers")
        if s["retries"] or s["failover_rate"]:
            print(f"  note: {s['retries']} retries, {s['failover_rate']:.1%} of rollouts failed over")
        if s["peak_rate"]:
            print(f"  WARNING: {s['peak_rate']:.1%} of rollouts were billed at peak prices; "
                  "don't compare this cost with off-peak runs")
        for e in s["error_samples"]:
            print(f"  {e['count']}x {e['error']}")
    elif args.cmd == "report":
        summaries = load_summaries(args.results)
        print(render_markdown(summaries, args.failure_cost))
        if args.csv:
            write_points_csv(summaries, args.csv)
    elif args.cmd == "regret":
        print(json.dumps(router_regret(args.controls, args.routed, args.failure_cost), indent=2))
    elif args.cmd == "measure-difficulty":
        out = measure_difficulty(args.rollouts, args.out)
        print(json.dumps({b: sum(1 for v in out.values() if v["bucket"] == b) for b in ("easy", "medium", "hard")}))
    return 0

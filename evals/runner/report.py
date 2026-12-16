from __future__ import annotations

import csv
import json
from pathlib import Path


def load_summaries(results_dir: str | Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(Path(results_dir).glob("*.summary.json"))]


def _usd(x) -> str:
    return "n/a" if x is None else f"${x:.6f}"


def render_markdown(summaries: list[dict]) -> str:
    lines = []
    if any(s.get("synthetic_mock") for s in summaries):
        lines.append("> WARNING: at least one run used the mock oracle. Those numbers validate the pipeline "
                     "only; they are not results.\n")
    lines.append("| config | tasks x k | success (95% CI) | cost/rollout | cost/success | p50 / p95 ms | "
                 "schema-valid | errors |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for s in summaries:
        sr = s["success_rate"]
        lat = s["latency_ms"]
        p50 = "n/a" if lat["p50"] is None else f"{lat['p50']:.0f}"
        p95 = "n/a" if lat["p95"] is None else f"{lat['p95']:.0f}"
        flag = " *" if s.get("synthetic_mock") else ""
        lines.append(
            f"| {s['label']}{flag} | {s['n_tasks']} x {s['k']} | {sr['mean']:.3f} "
            f"[{sr['ci95'][0]:.3f}, {sr['ci95'][1]:.3f}] | {_usd(s['cost_usd']['per_rollout'])} | "
            f"{_usd(s['cost_usd']['per_success'])} | {p50} / {p95} | {s['schema_valid_rate']:.3f} | "
            f"{s['error_rate']:.3f} |")
    if any(s.get("truncated_rate", 0) > 0 for s in summaries):
        lines.append("\n> Some rollouts hit max_tokens (truncated); those configs undercount success.")
    if any(s.get("usage_unreported_rate", 0) > 0 for s in summaries):
        lines.append("\n> Some responses did not report token usage; their cost is understated.")
    return "\n".join(lines)


def write_points_csv(summaries: list[dict], path: str | Path) -> None:
    """One row per config: the raw material for the cost-vs-success curve."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["label", "route", "success", "ci_lo", "ci_hi", "cost_per_rollout_usd",
                    "cost_per_success_usd", "synthetic_mock"])
        for s in summaries:
            sr = s["success_rate"]
            w.writerow([s["label"], s["route"], sr["mean"], sr["ci95"][0], sr["ci95"][1],
                        s["cost_usd"]["per_rollout"], s["cost_usd"]["per_success"], s.get("synthetic_mock", False)])


def measure_difficulty(rollouts_path: str | Path, out_path: str | Path) -> dict:
    """Measured difficulty = small-model pass rate per task. Feed it a small_only rollouts file."""
    per_task: dict[str, list[float]] = {}
    for line in Path(rollouts_path).read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            per_task.setdefault(r["task_id"], []).append(1.0 if r["correct"] else 0.0)
    out = {}
    for tid, v in per_task.items():
        rate = sum(v) / len(v)
        out[tid] = {"small_pass_rate": rate, "bucket": "easy" if rate >= 0.8 else "medium" if rate >= 0.4 else "hard"}
    Path(out_path).write_text(json.dumps(out, indent=2) + "\n")
    return out

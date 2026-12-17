from __future__ import annotations

import csv
import json
from pathlib import Path


def load_summaries(results_dir: str | Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(Path(results_dir).glob("*.summary.json"))]


def _usd(x) -> str:
    return "n/a" if x is None else f"${x:.6f}"


def cost_per_completed_task(summary: dict, failure_cost: float) -> float:
    """Model cost per task plus what its failures cost to put right (e.g. human rework).

    Cost per success treats a failure as nearly free, which flatters cheap, unreliable configs."""
    return summary["cost_usd"]["per_rollout"] + (1 - summary["success_rate"]["mean"]) * failure_cost


def render_markdown(summaries: list[dict], failure_cost: float | None = None) -> str:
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
    streamed = [s for s in summaries if s.get("ttft_ms")]
    if streamed:
        lines += ["", "Time to first token (streamed runs; from the request reaching the gateway):", "",
                  "| config | p50 ms | p95 ms | p50 / p95 ms to the full answer |", "|---|---|---|---|"]
        for s in streamed:
            t, lat = s["ttft_ms"], s["latency_ms"]
            lines.append(f"| {s['label']} | {t['p50']:.0f} | {t['p95']:.0f} | {lat['p50']:.0f} / {lat['p95']:.0f} |")
    if failure_cost is not None and summaries:
        lines += ["", f"Cost per completed task, if each failure costs ${failure_cost:g} to put right:", "",
                  "| config | model cost | failure cost | total per task |", "|---|---|---|---|"]
        for s in sorted(summaries, key=lambda s: cost_per_completed_task(s, failure_cost)):
            total = cost_per_completed_task(s, failure_cost)
            model = s["cost_usd"]["per_rollout"]
            lines.append(f"| {s['label']} | {_usd(model)} | {_usd(total - model)} | {_usd(total)} |")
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


def router_regret(control_paths: list[str | Path], routed_path: str | Path, failure_cost: float) -> dict:
    """How far the router is from always picking the best tier for each task.

    Per task, a config costs mean(model cost) + failure rate * failure_cost. The oracle takes the
    cheapest control per task. It is slightly optimistic: it picks using the same runs it is scored on."""
    def per_task(path: str | Path) -> dict[str, float]:
        costs: dict[str, list[float]] = {}
        for line in Path(path).read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                costs.setdefault(r["task_id"], []).append(r["cost_usd"] + (0.0 if r["correct"] else failure_cost))
        return {t: sum(v) / len(v) for t, v in costs.items()}

    controls = {Path(p).name.removesuffix(".rollouts.jsonl"): per_task(p) for p in control_paths}
    routed = per_task(routed_path)
    for name, tasks in controls.items():
        if set(tasks) != set(routed):
            raise ValueError(f"{name} and the routed run cover different tasks")
    mean = lambda d: sum(d.values()) / len(d)  # noqa: E731
    oracle = {t: min(c[t] for c in controls.values()) for t in routed}
    best = min(controls, key=lambda name: mean(controls[name]))
    return {"failure_cost_usd": failure_cost, "controls": {k: mean(v) for k, v in controls.items()},
            "best_control": best, "routed": mean(routed), "oracle": mean(oracle),
            "regret": mean(routed) - mean(oracle), "saving_vs_best_control": mean(controls[best]) - mean(routed),
            "worst_tasks": sorted(routed, key=lambda t: oracle[t] - routed[t])[:5]}

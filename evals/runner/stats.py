"""Aggregation. Tasks (not rollouts) are the independent unit, so CIs bootstrap over tasks."""
from __future__ import annotations

import random
from collections import defaultdict


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def bootstrap_ci(values: list[float], *, n_boot: int = 2000, alpha: float = 0.05,
                 seed: int = 0) -> tuple[float, float]:
    if not values:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    return means[int(alpha / 2 * n_boot)], means[int((1 - alpha / 2) * n_boot) - 1]


def _group_rate(records: list[dict], key: str) -> dict:
    groups: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        groups[r[key]][r["task_id"]].append(1.0 if r["correct"] else 0.0)
    return {g: {"n_tasks": len(tasks), "success_rate": sum(sum(v) / len(v) for v in tasks.values()) / len(tasks)}
            for g, tasks in groups.items()}


def _error_samples(records: list[dict], top: int = 3) -> list[dict]:
    counts: dict[str, int] = defaultdict(int)
    for r in records:
        if r.get("error"):
            counts[r["error"][:300]] += 1
    return [{"error": e, "count": c} for e, c in sorted(counts.items(), key=lambda x: -x[1])[:top]]


def summarize(records: list[dict], meta: dict) -> dict:
    by_task: dict[str, list[float]] = defaultdict(list)
    for r in records:
        by_task[r["task_id"]].append(1.0 if r["correct"] else 0.0)
    task_rates = [sum(v) / len(v) for v in by_task.values()]
    n = len(records)
    successes = sum(1 for r in records if r["correct"])
    total_cost = sum(r.get("cost_usd") or 0.0 for r in records)
    lat = [r["latency_ms"] for r in records if r.get("latency_ms") is not None]
    ttft = [r["ttft_ms"] for r in records if r.get("ttft_ms") is not None]
    lo, hi = bootstrap_ci(task_rates)
    return {
        **meta,
        "n_tasks": len(by_task),
        "n_rollouts": n,
        "success_rate": {"mean": sum(task_rates) / len(task_rates) if task_rates else float("nan"),
                         "ci95": [lo, hi]},
        "schema_valid_rate": sum(1 for r in records if r.get("schema_valid")) / n if n else float("nan"),
        "error_rate": sum(1 for r in records if r.get("error")) / n if n else float("nan"),
        "error_samples": _error_samples(records),
        # rollouts cut off at max_tokens: a harness/config defect, not a model answer
        "truncated_rate": sum(1 for r in records if r.get("truncated")) / n if n else 0.0,
        "usage_unreported_rate": sum(1 for r in records if r.get("usage_reported") is False) / n if n else 0.0,
        "cost_usd": {"total": total_cost, "per_rollout": total_cost / n if n else float("nan"),
                     # failed rollouts still cost money, so they stay in the numerator
                     "per_success": total_cost / successes if successes else None},
        "latency_ms": {"p50": percentile(lat, 0.5), "p95": percentile(lat, 0.95)},
        # streamed runs only: request arrival to first answer text, as the gateway measured it
        "ttft_ms": {"p50": percentile(ttft, 0.5), "p95": percentile(ttft, 0.95)} if ttft else None,
        "tokens": {"input": sum(r.get("input_tokens") or 0 for r in records),
                   "cached_input": sum(r.get("cached_input_tokens") or 0 for r in records),
                   "output": sum(r.get("output_tokens") or 0 for r in records)},
        "escalation_rate": sum(1 for r in records if r.get("escalation_reason")) / n if n else 0.0,
        # provider trouble during the run: success may still be high, but latency and tiers are affected
        "retries": sum(r.get("retries") or 0 for r in records),
        "failover_rate": sum(1 for r in records if r.get("failover_from")) / n if n else 0.0,
        # billed at a peak tariff: don't compare this run's cost with an off-peak one
        "peak_rate": sum(1 for r in records if r.get("peak_pricing")) / n if n else 0.0,
        "by_tier": {t: sum(1 for r in records if r.get("tier") == t)
                    for t in sorted({r["tier"] for r in records if r.get("tier")})},
        "by_difficulty": _group_rate(records, "difficulty"),
        "by_family": _group_rate(records, "family"),
    }

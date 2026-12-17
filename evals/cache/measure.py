"""How often would a similarity threshold, alone or with the guard, serve the wrong cached answer?

    python -m evals.cache.measure --model all-minilm-t4

False-hit rate is the share of red-team `different` pairs at or above the threshold. They are built to
be confusing, so it is a stress test, NOT the rate real traffic would see. Hit rate is the share of
`same` pairs at or above the threshold.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
from pathlib import Path

import yaml

from gateway.cache.embeddings import Embedder, similarity
from gateway.cache.guard import mismatch

PAIRS = Path(__file__).with_name("pairs.yaml")
THRESHOLDS = [0.70, 0.75, 0.80, 0.85, 0.90, 0.92, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99]


def load_pairs(split: str = "all", path: Path = PAIRS) -> list[dict]:
    out = []
    for label, categories in yaml.safe_load(path.read_text()).items():
        for category, pairs in categories.items():
            for i, (a, b) in enumerate(pairs):
                row = {"label": label, "category": category, "a": a, "b": b, "split": "dev" if i % 2 else "holdout"}
                if split in ("all", row["split"]):
                    out.append(row)
    return out


async def score(pairs: list[dict], embedder: Embedder) -> list[dict]:
    texts = sorted({t for p in pairs for t in (p["a"], p["b"])})
    vectors = dict(zip(texts, await embedder.embed(texts)))
    return [{**p, "similarity": similarity(vectors[p["a"]], vectors[p["b"]]), "guard": mismatch(p["a"], p["b"])}
            for p in pairs]


def rate(scored: list[dict], label: str, threshold: float, guarded: bool = False) -> float:
    rows = [p for p in scored if p["label"] == label]
    return sum(p["similarity"] >= threshold and not (guarded and p["guard"]) for p in rows) / len(rows)


def curve(scored: list[dict], thresholds: list[float] = THRESHOLDS) -> list[dict]:
    return [{"threshold": t, "false_hit_rate": rate(scored, "different", t), "hit_rate": rate(scored, "same", t),
             "guarded_false_hit_rate": rate(scored, "different", t, True),
             "guarded_hit_rate": rate(scored, "same", t, True)} for t in thresholds]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.cache.measure")
    ap.add_argument("--base-url", default="http://localhost:11434/v1")
    ap.add_argument("--model", default="all-minilm-t4")
    ap.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    ap.add_argument("--csv", default=None, help="write the curve here")
    args = ap.parse_args(argv)

    async def run() -> list[dict]:
        embedder = Embedder(args.base_url, args.model, timeout_s=120)
        try:
            return await score(load_pairs(args.split), embedder)
        finally:
            await embedder.aclose()

    scored = asyncio.run(run())
    n_diff = sum(p["label"] == "different" for p in scored)
    print(f"{args.model}, {args.split} split: {n_diff} traps, {len(scored) - n_diff} true rewordings\n")
    print("| threshold | false hits on traps | hits on rewordings | false hits, with guard | hits, with guard |")
    print("|---|---|---|---|---|")
    points = curve(scored)
    for p in points:
        print(f"| {p['threshold']:.2f} | {p['false_hit_rate']:.1%} | {p['hit_rate']:.1%} "
              f"| {p['guarded_false_hit_rate']:.1%} | {p['guarded_hit_rate']:.1%} |")
    print("\n| category | kind | min | mean | max |\n|---|---|---|---|---|")
    for category in dict.fromkeys(p["category"] for p in scored):
        rows = [p for p in scored if p["category"] == category]
        sims = [p["similarity"] for p in rows]
        print(f"| {category} | {rows[0]['label']} | {min(sims):.3f} | {sum(sims) / len(sims):.3f} | {max(sims):.3f} |")
    print("\nMost similar traps the guard lets through:")
    for p in sorted((p for p in scored if p["label"] == "different" and not p["guard"]),
                    key=lambda p: -p["similarity"])[:5]:
        print(f"  {p['similarity']:.3f}  {p['a']}  |  {p['b']}")
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, ["model", "split", *points[0]], lineterminator="\n")
            w.writeheader()
            w.writerows({"model": args.model, "split": args.split, **p} for p in points)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

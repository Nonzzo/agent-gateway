"""Can comparing answers tell a wrong cache hit from a right one? Sets cache.shadow.answer_threshold.

    python -m evals.cache.shadow_calibrate --split dev --route small_only

For every pair in evals/cache/pairs.yaml it gets real answers through a running gateway (cache off),
asks the first prompt a second time, and compares answers the way the shadow check does:

- same prompt asked twice: the model's own variation, the noise floor. Flagging these is a false alarm.
- true rewordings: a right hit. Flagging these is a false alarm too.
- traps: a wrong hit. Flagging these is the point.

It costs one model call per distinct prompt plus one per pair (about 190 calls for the dev split).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json

import httpx

from gateway.cache.embeddings import Embedder
from gateway.cache.shadow import compare_answers

from .measure import load_pairs

THRESHOLDS = [0.70, 0.75, 0.80, 0.85, 0.88, 0.90, 0.92, 0.94, 0.96]


async def answers(client: httpx.AsyncClient, prompts: list[str], route: str, concurrency: int) -> dict[str, str]:
    sem = asyncio.Semaphore(concurrency)
    total = 0.0

    async def one(prompt: str) -> tuple[str, str]:
        nonlocal total
        async with sem:
            r = await client.post("/v1/chat/completions",
                                  json={"messages": [{"role": "user", "content": prompt.split("\x00")[0]}]},
                                  headers={"x-gw-route": route, "x-gw-tenant": "eval", "x-gw-cache": "off",
                                           "x-gw-run-id": "shadow-calibrate"})
            r.raise_for_status()
            body = r.json()
            total += body["gw"]["cost_usd"]
            return prompt, body["choices"][0]["message"]["content"]
    out = dict(await asyncio.gather(*(one(p) for p in prompts)))
    print(f"{len(prompts)} calls, ${total:.4f}")
    return out


async def run(args) -> list[dict]:
    pairs = load_pairs(args.split)
    if args.limit:
        pairs = pairs[: args.limit]
    repeat = "\x00again"  # a second, independent ask of the same prompt
    prompts = sorted({t for p in pairs for t in (p["a"], p["b"], p["a"] + repeat)})
    async with httpx.AsyncClient(base_url=args.base_url, timeout=120) as client:
        got = await answers(client, prompts, args.route, args.concurrency)
    embedder = Embedder(args.embeddings_url, args.model, timeout_s=60)
    rows = []
    try:
        for p in pairs:
            for kind, a, b in [("same prompt", p["a"], p["a"] + repeat),
                               ("rewording" if p["label"] == "same" else "trap", p["a"], p["b"])]:
                v = await compare_answers(got[a], got[b], embedder, threshold=1.0)
                rows.append({"kind": kind, "category": p["category"], "a": a.split("\x00")[0],
                             "b": b.split("\x00")[0], "how": v.how, "similarity": v.similarity,
                             "answer_a": got[a], "answer_b": got[b]})
    finally:
        await embedder.aclose()
    return rows


def flagged(row: dict, threshold: float) -> bool:
    if row["how"] == "identical":
        return False
    if row["how"] == "json":
        return row["answer_a"] != row["answer_b"]
    return row["similarity"] is not None and row["similarity"] < threshold


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.cache.shadow_calibrate")
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--route", default="small_only")
    ap.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    ap.add_argument("--embeddings-url", default="http://localhost:11434/v1")
    ap.add_argument("--model", default="nomic-embed-text-t4")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0, help="debug: only the first N pairs")
    ap.add_argument("--out", default=None, help="write every compared pair here as JSON lines")
    ap.add_argument("--csv", default=None, help="write the threshold table here")
    args = ap.parse_args(argv)

    rows = asyncio.run(run(args))
    kinds = ["same prompt", "rewording", "trap"]
    print(f"\n{args.route}, {args.split} split, answers compared with {args.model}\n")
    print("| answer threshold | flags same prompt asked twice | flags true rewordings | flags traps |")
    print("|---|---|---|---|")
    table = []
    for t in THRESHOLDS:
        rates = {k: sum(flagged(r, t) for r in rows if r["kind"] == k) / max(1, sum(r["kind"] == k for r in rows))
                 for k in kinds}
        table.append({"threshold": t, **rates})
        print(f"| {t:.2f} | " + " | ".join(f"{rates[k]:.1%}" for k in kinds) + " |")
    print("\nTraps whose answers look most alike (a shadow check can't catch these):")
    traps = sorted((r for r in rows if r["kind"] == "trap" and r["similarity"] is not None),
                   key=lambda r: -r["similarity"])
    for r in traps[:5]:
        print(f"  {r['similarity']:.3f}  {r['a']}  |  {r['b']}")
    if args.out:
        with open(args.out, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, ["threshold", *kinds], lineterminator="\n")
            w.writeheader()
            w.writerows(table)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Live contract check: one tiny request per tier through the real adapters, no server needed.

    python -m gateway.verify --config config/gateway.yaml --env-file .env

Fails (exit 1) on anything that would silently corrupt eval numbers: errors, empty answers,
missing usage, truncation, or a $0 cost on a priced tier. Format drift and visible thinking
are reported as notes, not failures.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import time

from .config import load_config
from .cost import compute_cost_usd
from .providers import ChatRequest, ProviderError
from .providers.factory import build_providers

PROMPT = [{"role": "system", "content": "Follow the instruction exactly."},
          {"role": "user", "content": "Reply with exactly the word OK and nothing else."}]


def load_env_file(path: str) -> None:
    """KEY=VALUE lines; file values win over the shell (so a stray exported key can't shadow them),
    but empty values are skipped so a blank line in .env never wipes a real key."""
    with open(path) as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            val = val.strip().strip('"').strip("'")
            if val:
                os.environ[key.strip()] = val


async def check_tier(name, tier_cfg, provider) -> dict:
    t0 = time.perf_counter()
    try:
        r = await provider.chat(ChatRequest(messages=PROMPT, model=tier_cfg.model))
    except ProviderError as exc:
        return {"tier": name, "model": tier_cfg.model, "problems": [f"{exc.error_type}: {exc}"], "notes": []}
    ms = (time.perf_counter() - t0) * 1000
    cost = compute_cost_usd(tier_cfg, r.input_tokens, r.output_tokens, r.cached_input_tokens)
    problems, notes = [], []
    if not r.content.strip():
        problems.append("empty answer")
    if not r.usage_reported:
        problems.append("provider reported no token usage: cost would be wrong")
    if r.truncated:
        problems.append("hit max_tokens: raise default_max_tokens for this tier")
    if (tier_cfg.price_in_per_mtok > 0 or tier_cfg.price_out_per_mtok > 0) and cost <= 0:
        problems.append("cost computed as $0 on a priced tier")
    if r.content.strip().strip(".").upper() != "OK":
        notes.append(f"answer was {r.content.strip()[:60]!r} (format drift, not a failure)")
    if r.output_tokens > 50:
        notes.append(f"{r.output_tokens} output tokens for a one-word answer: the model is thinking "
                     "(expected on Claude Opus 5.5; on DeepSeek check extra_body.thinking)")
    return {"tier": name, "model": r.model, "problems": problems, "notes": notes,
            "line": (f"in={r.input_tokens} (cached {r.cached_input_tokens}) out={r.output_tokens} "
                     f"stop={r.finish_reason} cost=${cost:.7f} {ms:.0f}ms")}


async def run(config_path: str | None) -> int:
    cfg = load_config(config_path)
    providers = build_providers(cfg)
    failed = False
    try:
        for name, tier_cfg in cfg.tiers.items():
            res = await check_tier(name, tier_cfg, providers[name])
            status = "FAIL" if res["problems"] else "PASS"
            failed |= bool(res["problems"])
            print(f"[{name}] {status} {res['model']}  {res.get('line', '')}")
            for p in res["problems"]:
                print(f"    problem: {p}")
            for note in res["notes"]:
                print(f"    note: {note}")
    finally:
        for p in providers.values():
            await p.aclose()
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gateway.verify")
    ap.add_argument("--config", default=None, help="defaults to $GW_CONFIG, then config/gateway.mock.yaml")
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)
    if args.env_file:
        load_env_file(args.env_file)
    return asyncio.run(run(args.config))


if __name__ == "__main__":
    raise SystemExit(main())

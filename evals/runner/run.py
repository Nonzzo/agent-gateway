"""Eval runner: replays tasks through the gateway for k rollouts and scores them.

Every HTTP failure is kept as a failed rollout with its error (never dropped), so an
unhealthy gateway shows up as error_rate instead of flattering the success rate.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .checks import run_check
from .stats import summarize


def load_tasks(path: str | Path, split: str) -> list[dict]:
    tasks = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    return tasks if split == "all" else [t for t in tasks if t["split"] == split]


def _oracle_header(task: dict, rollout: int) -> str:
    payload = {"task_id": task["id"], "rollout": rollout, "difficulty": task["difficulty"],
               "reference": task["reference"], "wrong": "WRONG"}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _failed(rec: dict, error: str) -> dict:
    rec.update(error=error, correct=False, schema_valid=False, cost_usd=0.0, latency_ms=None,
               input_tokens=0, output_tokens=0, usage_reported=True, cached_input_tokens=0, truncated=False)
    return rec


async def run_one(client: httpx.AsyncClient, task: dict, rollout: int, *, route: str, label: str,
                  mock_oracle: bool, temperature: float | None, max_tokens: int | None,
                  cache: bool = False, stream: bool = False) -> dict:
    headers = {"x-gw-route": route, "x-gw-run-id": f"{label}/{task['id']}/{rollout}",
               "x-gw-task-id": task["id"], "x-gw-tenant": "eval"}
    if not cache:
        headers["x-gw-cache"] = "off"  # otherwise rollouts 2..k would be cache hits of rollout 1
    if mock_oracle:
        headers["x-gw-mock-oracle"] = _oracle_header(task, rollout)
    body: dict = {"messages": task["messages"]}
    if task["check"]["type"] == "json_fields":
        # What a real client would send: the keys the prompt already asks for, never the values.
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "answer", "schema": {"type": "object", "required": sorted(task["check"]["expected"])}}}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    rec = {"task_id": task["id"], "family": task["family"], "difficulty": task["difficulty"],
           "rollout": rollout, "route": route}
    t0 = time.perf_counter()
    try:
        if stream:
            data, err = await _read_stream(client, body, headers, rec, t0)
            if err:
                return _failed(rec, err)
        else:
            r = await client.post("/v1/chat/completions", json=body, headers=headers)
            rec["client_latency_ms"] = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return _failed(rec, f"http {r.status_code}: {r.text[:200]}")
            data = r.json()
        content = data["choices"][0]["message"]["content"]
        gw = data.get("gw", {})
        res = run_check(task["check"], content)
        rec.update(correct=res.correct, schema_valid=res.schema_valid, check_detail=res.detail,
                   content=content[:500], tier=gw.get("tier"), model=data.get("model"),
                   route_reason=gw.get("route_reason"), attempts=gw.get("attempts"),
                   escalation_reason=gw.get("escalation_reason"), retries=gw.get("retries", 0),
                   failover_from=gw.get("failover_from"), peak_pricing=gw.get("peak_pricing", False), cost_usd=gw.get("cost_usd", 0.0),
                   latency_ms=gw.get("latency_ms"), input_tokens=data["usage"]["prompt_tokens"],
                   output_tokens=data["usage"]["completion_tokens"], trace_id=gw.get("trace_id"),
                   usage_reported=gw.get("usage_reported", True),
                   cached_input_tokens=gw.get("cached_input_tokens", 0), truncated=gw.get("truncated", False),
                   ttft_ms=gw.get("ttft_ms"), error=None)
    except Exception as exc:  # noqa: BLE001 - transport/parse failures count as failed rollouts
        _failed(rec, repr(exc))
    return rec


async def _read_stream(client: httpx.AsyncClient, body: dict, headers: dict, rec: dict,
                       t0: float) -> tuple[dict, str | None]:
    """Reads a streamed answer into the non-streamed shape. Also notes when the client saw the first text."""
    parts: list[str] = []
    final: dict = {}
    async with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True},
                             headers=headers) as r:
        if r.status_code != 200:
            return {}, f"http {r.status_code}: {(await r.aread()).decode()[:200]}"
        async for line in r.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            event = json.loads(line[6:])
            if "error" in event:
                return {}, f"stream error: {json.dumps(event['error'])[:200]}"
            for choice in event.get("choices") or []:
                if text := (choice.get("delta") or {}).get("content"):
                    rec.setdefault("client_ttft_ms", (time.perf_counter() - t0) * 1000.0)
                    parts.append(text)
            if "gw" in event:
                final = event
    rec["client_latency_ms"] = (time.perf_counter() - t0) * 1000.0
    if not final:
        return {}, "stream ended without the final gw event"
    return {"model": final.get("model"), "usage": final["usage"], "gw": final["gw"],
            "choices": [{"message": {"content": "".join(parts)}}]}, None


def make_client(*, inprocess: bool, config: str, base_url: str) -> httpx.AsyncClient:
    if inprocess:
        from gateway.api.app import create_app
        from gateway.config import load_config
        from gateway.telemetry import Telemetry

        app = create_app(load_config(config), Telemetry(from_env=False))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway", timeout=60)
    return httpx.AsyncClient(base_url=base_url, timeout=120)


async def run_eval(args) -> dict:
    tasks = load_tasks(args.tasks, args.split)
    if args.limit:
        tasks = tasks[: args.limit]
    if not tasks:
        raise SystemExit(f"no tasks for split={args.split!r} in {args.tasks}")
    sem = asyncio.Semaphore(args.concurrency)
    client = make_client(inprocess=args.inprocess, config=args.config, base_url=args.base_url)

    async def guarded(task: dict, k: int) -> dict:
        async with sem:
            return await run_one(client, task, k, route=args.route, label=args.label,
                                 mock_oracle=args.mock_oracle, temperature=args.temperature,
                                 max_tokens=args.max_tokens, cache=getattr(args, "cache", False),
                                 stream=getattr(args, "stream", False))

    async with client:
        if not args.inprocess:  # fail fast instead of writing a results file full of ConnectErrors
            try:
                (await client.get("/healthz")).raise_for_status()
            except Exception as exc:  # noqa: BLE001
                raise SystemExit(f"gateway not reachable at {args.base_url} ({exc!r}). "
                                 "Start it first (`make serve`) and check the port.")
        records = await asyncio.gather(*[guarded(t, k) for t in tasks for k in range(args.k)])

    meta = {"label": args.label, "route": args.route, "split": args.split, "k": args.k,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "synthetic_mock": bool(args.mock_oracle), "tasks_file": str(args.tasks)}
    summary = summarize(list(records), meta)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.label}.rollouts.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n")
    (out / f"{args.label}.summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary

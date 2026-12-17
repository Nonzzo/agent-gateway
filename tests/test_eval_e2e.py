"""End to end in the mock-oracle regime: validates harness + accounting, NOT model quality."""
import argparse
import asyncio
import json

from evals.runner.cli import build_parser
from evals.runner.report import measure_difficulty, render_markdown, load_summaries
from evals.runner.run import run_eval


def _run(route, out, label):
    args = build_parser().parse_args(["run", "--inprocess", "--mock-oracle", "--route", route, "--label", label,
                                      "--split", "holdout", "--k", "3", "--out", str(out)])
    return asyncio.run(run_eval(args))


def test_baselines_pipeline(tmp_path):
    big = _run("frontier_only", tmp_path, "frontier-only")
    small = _run("small_only", tmp_path, "small-only")
    for s in (big, small):
        assert s["error_rate"] == 0 and s["n_tasks"] == 72 and s["n_rollouts"] == 216
        assert s["synthetic_mock"] is True
    assert big["success_rate"]["mean"] > small["success_rate"]["mean"]
    assert big["cost_usd"]["per_rollout"] > small["cost_usd"]["per_rollout"]
    assert set(big["by_difficulty"]) == {"easy", "medium", "hard"}

    md = render_markdown(load_summaries(tmp_path))
    assert "WARNING" in md and "frontier-only" in md and "small-only" in md

    rollouts = tmp_path / "small-only.rollouts.jsonl"
    assert len(rollouts.read_text().splitlines()) == 216
    measured = measure_difficulty(rollouts, tmp_path / "measured.json")
    assert len(measured) == 72


def test_reproducible(tmp_path):
    a = _run("small_only", tmp_path / "a", "x")
    b = _run("small_only", tmp_path / "b", "x")
    assert a["success_rate"] == b["success_rate"]


def test_unreachable_gateway_fails_fast(tmp_path):
    import pytest

    args = build_parser().parse_args(["run", "--route", "small_only", "--label", "x", "--k", "1",
                                      "--base-url", "http://127.0.0.1:9", "--out", str(tmp_path)])
    with pytest.raises(SystemExit, match="not reachable"):
        asyncio.run(run_eval(args))
    assert not list(tmp_path.iterdir())  # no results file written


def test_error_samples_surface_in_summary():
    from evals.runner.stats import summarize

    recs = [{"task_id": "t", "family": "f", "difficulty": "easy", "correct": False, "error": "http 502: boom"}] * 3
    assert summarize(recs, {})["error_samples"] == [{"error": "http 502: boom", "count": 3}]


def test_streamed_run_matches_and_reports_ttft(tmp_path):
    plain = _run("small_only", tmp_path / "a", "plain")
    args = build_parser().parse_args(["run", "--inprocess", "--mock-oracle", "--route", "small_only", "--label",
                                      "streamed", "--split", "holdout", "--k", "3", "--out", str(tmp_path / "b"),
                                      "--stream"])
    streamed = asyncio.run(run_eval(args))
    assert streamed["error_rate"] == 0 and streamed["success_rate"] == plain["success_rate"]
    assert streamed["cost_usd"]["total"] == plain["cost_usd"]["total"]
    assert plain["ttft_ms"] is None and streamed["ttft_ms"]["p50"] is not None
    assert "Time to first token" in render_markdown(load_summaries(tmp_path / "b"))

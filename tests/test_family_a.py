"""Recompute every reference answer from the prompt text alone, so a generator bug can't pass as a
model failure. Deliberately shares no code with the generator."""
import json
import re
from pathlib import Path

import pytest

from evals.runner.checks import run_check

TASKS = [json.loads(line) for line in Path("evals/tasks/family_a.jsonl").read_text().splitlines()]


def _family(name):
    return [pytest.param(t, id=t["id"]) for t in TASKS if t["family"] == name]


def _prompt(task):
    return task["messages"][-1]["content"]


def test_prompts_are_unique_and_splits_balanced():
    assert len({_prompt(t) for t in TASKS}) == len(TASKS) == 144
    assert sum(t["split"] == "holdout" for t in TASKS) == 72


def test_sentiment_wording_is_never_reused():
    products = r"blender|backpack|headphones|desk lamp|water bottle|keyboard|jacket|router"
    texts = [re.sub(products, "X", _prompt(t)) for t in TASKS if t["family"] == "sentiment"]
    assert len(set(texts)) == len(texts) == 24


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t["id"])
def test_reference_passes_its_own_check(task):
    assert run_check(task["check"], task["reference"]).correct


@pytest.mark.parametrize("task", _family("sla_credit"))
def test_sla_reference(task):
    text = _prompt(task)
    fee = int(re.search(r"Monthly fee: \$(\d+)", text)[1])
    per_day = {}
    for day, h1, m1, h2, m2 in re.findall(r"day (\d+), (\d+):(\d+)-(\d+):(\d+), outage", text):
        per_day.setdefault(day, []).append((int(h1) * 60 + int(m1), int(h2) * 60 + int(m2)))
    down = 0
    for spans in per_day.values():
        reached = 0
        for start, end in sorted(spans):
            assert start < end < 1440
            down += max(0, end - max(start, reached))
            reached = max(reached, end)
    rate = next(r for limit, r in [(43, 0), (432, 0.10), (2160, 0.25), (43200, 0.50)] if down <= limit)
    expected = task["check"]["expected"]
    assert expected["downtime_minutes"] == down
    assert expected["credit_usd"] == pytest.approx(fee * rate)


@pytest.mark.parametrize("task", _family("log_triage"))
def test_log_reference(task):
    rows = re.findall(r"^(\S+) svc=(\w+) req=(\w+) status=(\d+)$", _prompt(task), re.M)
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)
    last = {req: (svc, int(status)) for _, svc, req, status in rows}
    bad = [svc for svc, status in last.values() if status >= 500]
    ranked = sorted({s: bad.count(s) for s in bad}.items(), key=lambda kv: -kv[1])
    assert len(ranked) == 1 or ranked[0][1] > ranked[1][1]
    assert task["check"]["expected"] == {"failed_requests": len(bad), "worst_service": ranked[0][0]}


@pytest.mark.parametrize("task", _family("ledger"))
def test_ledger_reference(task):
    ledger, bank = (dict(re.findall(r"^(P\d+) (\S+)$", part, re.M))
                    for part in _prompt(task).split("Bank statement:"))
    assert task["check"]["expected"] == {
        "mismatched": sorted(k for k in ledger if k in bank and bank[k] != ledger[k]),
        "missing": sorted(set(ledger) - set(bank))}

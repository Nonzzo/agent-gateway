from evals.runner.checks import run_check
from evals.runner.stats import bootstrap_ci, percentile


def test_exact_match_normalizes_and_scores_schema_separately():
    chk = {"type": "exact_match", "expected": "positive", "labels": ["positive", "negative", "neutral"]}
    assert run_check(chk, " Positive. ").correct
    wrong = run_check(chk, "negative")
    assert (wrong.correct, wrong.schema_valid) == (False, True)
    junk = run_check(chk, "I think it is good")
    assert (junk.correct, junk.schema_valid) == (False, False)


def test_numeric_takes_last_number_and_handles_commas():
    chk = {"type": "numeric", "expected": 1250.5, "tolerance": 0.01}
    assert run_check(chk, "Total is $1,250.50").correct
    assert not run_check(chk, "about 1300").correct
    assert not run_check(chk, "no idea").schema_valid


def test_json_fields_handles_fences_and_numeric_tolerance():
    chk = {"type": "json_fields", "expected": {"id": "A1", "total": 10.5}, "numeric_fields": ["total"],
           "tolerance": 0.005}
    assert run_check(chk, 'Sure!\n```json\n{"id": "A1", "total": 10.50}\n```').correct
    off = run_check(chk, '{"id": "A1", "total": 10.6}')
    assert (off.correct, off.schema_valid) == (False, True)
    assert not run_check(chk, '{"id": "A1"}').schema_valid
    assert not run_check(chk, "not json").schema_valid


def test_stats_helpers():
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    lo, hi = bootstrap_ci([1.0] * 10)
    assert lo == hi == 1.0
    lo, hi = bootstrap_ci([0.0, 1.0] * 20)
    assert lo < 0.5 < hi

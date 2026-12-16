"""Deterministic checkers. Each returns correctness AND schema validity as separate subscores."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


@dataclass
class CheckResult:
    correct: bool
    schema_valid: bool
    detail: str = ""


def _norm_label(text: str) -> str:
    return re.sub(r"[^\w\s-]", "", text).strip().lower()


def check_exact_match(check: dict, output: str) -> CheckResult:
    got = _norm_label(output)
    labels = {x.lower() for x in check.get("labels", [])}
    valid = got in labels if labels else bool(got)
    return CheckResult(valid and got == check["expected"].lower(), valid, f"got={got!r}")


def last_number(text: str) -> float | None:
    found = _NUM.findall(text)
    return float(found[-1].replace(",", "")) if found else None


def check_numeric(check: dict, output: str) -> CheckResult:
    val = last_number(output)
    if val is None:
        return CheckResult(False, False, "no number found")
    ok = abs(val - float(check["expected"])) <= check.get("tolerance", 0.01)
    return CheckResult(ok, True, f"got={val}")


def extract_json_object(text: str) -> dict | None:
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(text[i:])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def check_json_fields(check: dict, output: str) -> CheckResult:
    obj = extract_json_object(output)
    if obj is None:
        return CheckResult(False, False, "no JSON object")
    expected = check["expected"]
    missing = [k for k in expected if k not in obj]
    if missing:
        return CheckResult(False, False, f"missing keys: {missing}")
    numeric = set(check.get("numeric_fields", []))
    tol = check.get("tolerance", 0.005)
    bad = []
    for key, want in expected.items():
        got = obj[key]
        if key in numeric:
            try:
                ok = abs(float(got) - float(want)) <= tol
            except (TypeError, ValueError):
                ok = False
        else:
            ok = str(got).strip() == str(want)
        if not ok:
            bad.append(key)
    return CheckResult(not bad, True, f"mismatch: {','.join(bad)}" if bad else "")


_CHECKS = {"exact_match": check_exact_match, "numeric": check_numeric, "json_fields": check_json_fields}


def run_check(check: dict, output: str) -> CheckResult:
    try:
        return _CHECKS[check["type"]](check, output)
    except KeyError as exc:
        raise ValueError(f"unknown check type: {check.get('type')!r}") from exc

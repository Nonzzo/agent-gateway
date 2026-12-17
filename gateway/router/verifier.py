"""Cheap, deterministic answer checks that decide whether to escalate.

They catch answers that are unusable (empty, cut off, not the JSON the client asked for). They do
NOT catch a well-formed wrong answer; only the up-front routing decision protects against those.
"""
from __future__ import annotations

import json

from ..providers import ChatResult

# Every reason verify() can return; telemetry zeroes a counter for each.
ESCALATION_REASONS = ("truncated", "empty", "invalid_json", "missing_keys")


def _parse_json(text: str):
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):  # models often fence JSON
        text = text[3:-3].removeprefix("json")
    return json.loads(text)


def verify(result: ChatResult, response_format: dict | None) -> str | None:
    """None if the answer is usable, else a low-cardinality failure reason."""
    if result.truncated:
        return "truncated"
    if not result.content.strip():
        return "empty"
    kind = (response_format or {}).get("type")
    if kind not in ("json_object", "json_schema"):
        return None
    try:
        obj = _parse_json(result.content)
    except ValueError:
        return "invalid_json"
    if not isinstance(obj, dict):
        return "invalid_json"
    schema = ((response_format or {}).get("json_schema") or {}).get("schema") or {}
    if any(key not in obj for key in schema.get("required", [])):
        return "missing_keys"
    return None

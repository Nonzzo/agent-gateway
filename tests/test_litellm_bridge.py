"""The Collector bridge for LiteLLM only produces error types the SLO pack knows how to judge."""
import re
from pathlib import Path

import yaml

from gateway.reliability.caller import PROVIDER_FAULTS

ROOT = Path(__file__).resolve().parent.parent
COLLECTOR = yaml.safe_load((ROOT / "deploy" / "otel-collector.yaml").read_text())
BRIDGE = COLLECTOR["processors"]["transform/litellm"]
CALLERS = {"client_error", "unsupported_parameter"}  # left out of provider availability by the SLO pack


def _statements(context: str) -> list[str]:
    return [st for group in BRIDGE["metric_statements"] if group["context"] == context for st in group["statements"]]


def test_bridge_runs_before_export():
    assert COLLECTOR["service"]["pipelines"]["metrics"]["processors"][0] == "transform/litellm"


def test_bridge_copies_to_the_names_the_slo_pack_reads():
    copies = {re.search(r'copy_metric\(name="([^"]+)"\)', st)[1] for st in _statements("metric")}
    specs = (ROOT / "slo" / "specs" / "genai-inference.yml").read_text()
    for name in copies:
        assert name.replace(".", "_") + "_seconds" in specs, name
    assert all('resource.attributes["service.name"] == "litellm"' in st for st in _statements("metric"))


def test_mapped_error_types_are_ones_the_pack_knows():
    mapped = {re.search(r'set\(attributes\["error.type"\], "([^"]+)"\)', st)[1] for st in _statements("datapoint")}
    assert mapped <= PROVIDER_FAULTS | CALLERS
    for name in ("client_error", "unsupported_parameter"):
        assert name in (ROOT / "slo" / "specs" / "genai-inference.yml").read_text()


def test_each_litellm_class_is_mapped_once():
    classes = []
    for st in _statements("datapoint"):
        if m := re.search(r'IsMatch\(attributes\["error.type"\], "\^\(([^)]+)\)\$"\)', st):
            classes += m[1].split("|")
        elif m := re.search(r'attributes\["error.type"\] == "([^"]+)"$', st):
            classes.append(m[1])
    assert len(classes) == len(set(classes)) and "InternalServerError" in classes and "RateLimitError" in classes

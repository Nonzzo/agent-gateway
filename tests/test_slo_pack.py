"""Every alert in the SLO pack links to a runbook that exists."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
RULE_FILES = sorted((ROOT / "slo" / "rules").glob("*.yml"))


def alerts() -> list[dict]:
    return [rule for path in RULE_FILES for group in yaml.safe_load(path.read_text())["groups"]
            for rule in group["rules"] if "alert" in rule]


def test_rule_files_found():
    assert RULE_FILES
    assert alerts()


@pytest.mark.parametrize("alert", alerts(), ids=lambda a: f"{a['alert']}-{a['labels'].get('sloth_severity', '')}")
def test_alert_has_runbook(alert):
    runbook = alert.get("annotations", {}).get("runbook")
    assert runbook, f"{alert['alert']} has no runbook annotation"
    page = ROOT / runbook
    assert page.is_file(), f"{alert['alert']} links to {runbook}, which doesn't exist"
    assert alert["alert"] in page.read_text(), f"{runbook} doesn't mention {alert['alert']}"


def test_every_runbook_is_linked():
    linked = {alert["annotations"]["runbook"] for alert in alerts()}
    pages = {str(p.relative_to(ROOT)) for p in (ROOT / "slo" / "runbooks").glob("*.md") if p.name != "README.md"}
    assert pages == linked

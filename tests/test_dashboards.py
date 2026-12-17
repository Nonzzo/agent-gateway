"""The committed dashboard JSON is what build.py makes, and its panels are well formed."""
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "slo" / "dashboards"

spec = importlib.util.spec_from_file_location("build_dashboards", DIR / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
RENDERED = build.render()


@pytest.mark.parametrize("name", sorted(RENDERED))
def test_committed_json_is_up_to_date(name):
    assert (DIR / name).read_text() == RENDERED[name], f"run `make dashboards` and commit {name}"


def test_no_stray_json():
    assert {p.name for p in DIR.glob("*.json")} == set(RENDERED)


@pytest.mark.parametrize("name", sorted(RENDERED))
def test_panels_fit_and_ids_are_unique(name):
    board = json.loads(RENDERED[name])
    ids = [p["id"] for p in board["panels"]]
    assert len(ids) == len(set(ids))
    for p in board["panels"]:
        pos = p["gridPos"]
        assert pos["x"] >= 0 and pos["x"] + pos["w"] <= 24, p["title"]
        assert not any(k.startswith("_") for k in p), p["title"]


def test_uids_unique():
    uids = [json.loads(c)["uid"] for c in RENDERED.values()]
    assert len(uids) == len(set(uids))


def test_datasource_uid_is_provisioned():
    provisioned = yaml.safe_load((ROOT / "deploy/grafana/provisioning/datasources/datasources.yml").read_text())
    assert build.DS["uid"] in {d.get("uid") for d in provisioned["datasources"]}


def test_queries_only_use_known_variables():
    for content in RENDERED.values():
        board = json.loads(content)
        declared = {v["name"] for v in board["templating"]["list"]} | {"__rate_interval"}
        for title, expr in build.queries(board):
            used = set(re.findall(r"\$(\w+)", expr))
            assert used <= declared, f"{title}: {used - declared}"


def test_slo_panels_cover_every_slo_service():
    services = {yaml.safe_load(p.read_text())["service"] for p in (ROOT / "slo" / "specs").glob("*.yml")}
    exprs = " ".join(expr for c in RENDERED.values() for _, expr in build.queries(json.loads(c)))
    for service in services:
        assert f'sloth_service="{service}"' in exprs


def test_every_slo_has_an_error_budget_from_its_own_queries():
    exprs = {expr for c in RENDERED.values() for title, expr in build.queries(json.loads(c))
             if title.startswith("Error budget")}
    for spec in build.slo_specs().values():
        for slo in spec["slos"]:
            expr = build.budget_left(slo)
            assert expr in exprs, slo["name"]
            assert "{{.window}}" not in expr and "[30d]" in expr
            assert "slo:period_error_budget_remaining" not in expr  # NaN after any idle 5 minutes


def test_budget_divides_by_the_allowed_error_ratio():
    slo = {"objective": 99.5, "sli": {"events": {"error_query": "e[{{.window}}]", "total_query": "t[{{.window}}]"}}}
    assert build.budget_left(slo) == "(1 - ((e[30d]) / (t[30d])) / 0.005) > -Inf"


def test_alert_table_is_one_frame():
    board = json.loads(RENDERED["agent-gateway.json"])
    panel = next(p for p in board["panels"] if p["type"] == "table")
    assert all(t.get("format") == "table" for t in panel["targets"])

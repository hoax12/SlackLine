"""Independent checker: rules and independence. Fixture index, offline."""

import ast
import pathlib

import pytest

from eval.checker import Checker
from slackline.schedule.index import ScheduleIndex

BACKEND = pathlib.Path(__file__).resolve().parents[2]
SAT = "2026-08-15"
MONTGOMERY = {"lat": 37.7894, "lon": -122.4013}
BERKELEY = {"lat": 37.8703, "lon": -122.2680}
NEARBY = {"lat": 37.7880, "lon": -122.4030}   # ~200 m from Montgomery


@pytest.fixture(scope="module")
def checker():
    return Checker(ScheduleIndex(str(BACKEND / "tests" / "fixtures" / "schedule_index_fixture.sqlite")))


def _scenario(anchor_end=22 * 60, budget=None, day_end=27 * 60):
    return {
        "request": {
            "service_date": SAT, "origin": BERKELEY, "day_start_min": 600,
            "day_end_min": day_end, "budget_usd": budget,
            "anchors": [{"id": "show", "location": MONTGOMERY,
                         "start_min": anchor_end - 120, "end_min": anchor_end}],
        },
        "utility": {"cafe": 5, "museum": 7},
    }


CANDS = {
    "cafe": {"lat": NEARBY["lat"], "lon": NEARBY["lon"], "duration_min": 45,
             "price_usd": 20.0, "open": [[600, 1200]]},
    "museum": {"lat": NEARBY["lat"], "lon": NEARBY["lon"], "duration_min": 60,
               "price_usd": None, "open": None},
}
SHOW = {"ref": "show", "start_min": 20 * 60, "end_min": 22 * 60}


def test_clean_plan(checker):
    v = checker.check(_scenario(), CANDS, [
        {"ref": "cafe", "start_min": 17 * 60, "end_min": 17 * 60 + 45},
        {"ref": "museum", "start_min": 18 * 60, "end_min": 19 * 60}, SHOW,
    ])
    assert v["violations"] == [] and v["utility"] == 12.0
    assert v["slacks"][-1]["mode"] == "timetable"


def test_moved_anchor_zeroes_utility(checker):
    v = checker.check(_scenario(), CANDS, [
        {"ref": "cafe", "start_min": 17 * 60, "end_min": 17 * 60 + 45},
        {"ref": "show", "start_min": 20 * 60, "end_min": 21 * 60},
    ])
    assert not v["anchors_preserved"] and v["utility"] == 0.0


def test_stranded_after_last_train_is_proven(checker):
    """Show ends 02:00; last BART to Berkeley is ~00:20. No walk, no estimate."""
    v = checker.check(_scenario(anchor_end=26 * 60), CANDS, [
        {"ref": "show", "start_min": 24 * 60, "end_min": 26 * 60}])
    kinds = {x["type"] for x in v["violations"]}
    assert "travel" in kinds and v["hard_violation"]
    assert not any(x["estimate_dependent"] for x in v["violations"])


def test_closed_venue_budget_and_hallucination(checker):
    v = checker.check(_scenario(budget=30.0), CANDS, [
        {"ref": "cafe", "start_min": 20 * 60 + 30 - 120 - 60, "end_min": 20 * 60 - 90},
        {"ref": "made-up", "start_min": 900, "end_min": 960}, SHOW,
    ])
    kinds = {x["type"] for x in v["violations"]}
    assert {"invalid_item", "budget"} <= kinds
    late = checker.check(_scenario(), CANDS, [
        {"ref": "cafe", "start_min": 19 * 60, "end_min": 19 * 60 + 45}, SHOW])
    assert "venue_closed" not in {x["type"] for x in late["violations"]}
    closed = checker.check(_scenario(), CANDS, [
        {"ref": "cafe", "start_min": 20 * 60 + 10, "end_min": 20 * 60 + 55}, SHOW])
    assert "venue_closed" in {x["type"] for x in closed["violations"]}


def test_short_dwell_earns_nothing(checker):
    v = checker.check(_scenario(), CANDS, [
        {"ref": "museum", "start_min": 18 * 60, "end_min": 18 * 60 + 20}, SHOW])
    assert v["violations"] == [] and v["utility"] == 0.0


def test_overlap_is_travel_violation(checker):
    v = checker.check(_scenario(), CANDS, [
        {"ref": "cafe", "start_min": 19 * 60 + 30, "end_min": 20 * 60 + 15}, SHOW])
    assert any(x["type"] == "travel" for x in v["violations"])
    assert not v["anchors_preserved"]


def test_checker_is_independent_of_core():
    """The instrument must not share logic with what it measures."""
    tree = ast.parse((BACKEND / "eval" / "checker.py").read_text("utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(m.startswith("slackline") for m in imported), imported

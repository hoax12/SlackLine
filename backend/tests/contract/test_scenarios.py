"""Benchmark scenario files are well-formed. Offline; no scoring here."""

import json
import pathlib

import pytest

from slackline.core.state import PlanRequest

BACKEND = pathlib.Path(__file__).resolve().parents[2]
BENCH = sorted((BACKEND / "scenarios" / "bench").glob("*.json"))
HOLDOUT = sorted((BACKEND / "scenarios" / "holdout").glob("*.json"))
FIXTURE_IDS = {
    v["id"] for v in json.loads(
        (BACKEND / "slackline" / "sources" / "fixture_venues.json").read_text("utf-8")
    )["venues"]
}


def test_counts():
    assert len(BENCH) == 40
    assert len(HOLDOUT) == 10
    hand = [p for p in BENCH if "expected" in json.loads(p.read_text("utf-8"))]
    assert len(hand) == 10


@pytest.mark.parametrize("path", BENCH + HOLDOUT, ids=lambda p: p.stem)
def test_scenario_shape(path):
    sc = json.loads(path.read_text("utf-8"))
    assert sc["id"] == path.stem
    PlanRequest.model_validate(sc["request"])
    assert sc["utility"] and set(sc["utility"]) <= FIXTURE_IDS
    assert all(isinstance(v, (int, float)) and 0 <= v <= 10 for v in sc["utility"].values())
    assert set(sc.get("venue_overrides", {})) <= FIXTURE_IDS
    if "expected" in sc:
        exp = sc["expected"]
        assert isinstance(exp["anchors_feasible"], bool)
        assert exp["source"] and exp["human_checked"] is False


def test_holdout_ids_disjoint_from_bench():
    assert not {p.stem for p in BENCH} & {p.stem for p in HOLDOUT}

"""Phase 1 regressions: no phantom legs, anchor pre-check, meal fallback,
three-field status, and narrator honesty. Offline, fixture index only."""

import pathlib

import pytest

from slackline.core import auditor, constants, navigator, precheck, scheduler
from slackline.core.state import (
    Anchor,
    Candidate,
    Finding,
    LatLng,
    MaxTotalCost,
    OpenWindow,
    PlanRequest,
    PlanState,
    PlanStatus,
    RequireMealWindow,
)
from slackline.llm import narrator
from slackline.pipeline import Pipeline
from slackline.schedule.index import ScheduleIndex

FIXTURE = pathlib.Path(__file__).parents[1] / "fixtures" / "schedule_index_fixture.sqlite"
SATURDAY = "2026-08-15"
MONTGOMERY = LatLng(lat=37.7894, lon=-122.4013)
DOWNTOWN_BERKELEY = LatLng(lat=37.8703, lon=-122.2680)


@pytest.fixture(scope="module")
def index():
    return ScheduleIndex(str(FIXTURE))


def _late_show_request(end_min: int) -> PlanRequest:
    """Berkeley local, show near Montgomery St ending at end_min."""
    return PlanRequest(
        service_date=SATURDAY,
        origin=DOWNTOWN_BERKELEY,
        origin_label="Downtown Berkeley",
        day_start_min=19 * 60,  # short day: only transit checks can fail
        day_end_min=27 * 60,
        anchors=(
            Anchor(id="show", title="Late show", location=MONTGOMERY,
                   start_min=end_min - 120, end_min=end_min),
        ),
    )


# --- (a) no phantom leg ------------------------------------------------------


def test_after_last_departure_is_no_service(index):
    """Last BART Montgomery -> Berkeley is ~00:20 (+1d). At 02:00 there is no
    ride: no invented train, no arrival time."""
    leg = navigator.resolve_leg(
        index, "show", "home", MONTGOMERY, DOWNTOWN_BERKELEY, 26 * 60, SATURDAY
    )
    assert leg.mode == "no_service"
    assert leg.provenance == "none"
    assert leg.arrive_min == leg.depart_min
    assert leg.last_depart_of_day_min is not None
    assert leg.last_depart_of_day_min < 26 * 60


def test_auditor_fails_no_service_once(index):
    itinerary = scheduler.build_itinerary(
        _late_show_request(26 * 60), (), None, (), index
    )
    home = itinerary.transitions[-1]
    assert home.leg.mode == "no_service" and home.slack_min < 0
    findings = auditor.audit(_late_show_request(26 * 60), itinerary, {}, 0)
    fails = [f for f in findings if f.severity == "fail"]
    assert [f.check for f in fails] == [constants.CHECK_LAST_DEPARTURE]
    assert "no transit service" in fails[0].message


# --- (b) anchor pre-check ------------------------------------------------------


def test_precheck_flags_stranding_with_options(index):
    _, conflicts = precheck.check_anchors(_late_show_request(26 * 60), index)
    assert len(conflicts) == 1
    options = conflicts[0].options
    assert any(o.startswith("leave 'Late show' by") for o in options)
    assert any("not modeled" in o for o in options)


def test_precheck_passes_reachable_anchor(index):
    _, conflicts = precheck.check_anchors(_late_show_request(22 * 60), index)
    assert conflicts == ()


def test_precheck_flags_overlapping_anchors(index):
    req = PlanRequest(
        service_date=SATURDAY, origin=MONTGOMERY,
        anchors=(
            Anchor(id="a", title="A", location=MONTGOMERY, start_min=600, end_min=720),
            Anchor(id="b", title="B", location=MONTGOMERY, start_min=700, end_min=800),
        ),
    )
    _, conflicts = precheck.check_anchors(req, index)
    assert conflicts and any("overlap by 20 min" in o for o in conflicts[0].options)


def test_pipeline_returns_infeasible_and_skips_repair(index, tmp_path):
    events = list(
        Pipeline(index=index, telemetry_dir=str(tmp_path)).run(_late_show_request(26 * 60))
    )
    stages = {e.get("stage") for e in events if e["type"] == "stage_started"}
    assert "scout" not in stages and "precheck" in stages
    assert not any(e["type"] == "repair_iteration" for e in events)
    done = events[-1]
    assert done["status"] == {
        "feasibility": "infeasible",
        "data_verification": "partial",
        "outcome": "anchors_only",
    }
    assert done["telemetry"]["legs_no_service"] == 1
    assert done["telemetry"]["status"]["feasibility"] == "infeasible"
    assert "verified plan" not in done["narration"]
    assert "Back at" not in done["narration"]   # no invented arrival home
    assert "No transit service" in done["narration"]


# --- (c) meal placement / fallback ------------------------------------------


def _meal_day():
    req = PlanRequest(
        service_date=SATURDAY, origin=MONTGOMERY, day_start_min=600,
        day_end_min=22 * 60, budget_usd=35.0,
        anchors=(Anchor(id="eve", title="Evening talk", location=MONTGOMERY,
                        start_min=20 * 60, end_min=21 * 60),),
    )
    meals = tuple(
        Candidate(id=f"m{i}", name=f"Meal {i}", category="food", is_food=True,
                  location=MONTGOMERY, duration_min=45, price_usd=15.0,
                  open_windows=(OpenWindow(start_min=600, end_min=1380),))
        for i in (1, 2)
    )
    return req, meals


def test_meal_window_splits_gap_under_budget():
    """Budget fits one meal. ASAP placement at 10:05 never splits the
    11:00-21:00 window; the meal must move to the middle of it."""
    req, meals = _meal_day()
    window = RequireMealWindow(start_min=11 * 60, end_min=21 * 60)
    itin = scheduler.build_itinerary(
        req, meals, None, (MaxTotalCost(amount_usd=35.0), window), None
    )
    food = [i for i in itin.items if i.kind == "candidate"]
    assert len(food) == 1
    by_id = {m.id: m for m in meals}
    fails = [f for f in auditor.audit(req, itin, by_id, 0) if f.severity == "fail"]
    assert fails == []


def test_fallback_keeps_meals_before_anchors_only():
    req, meals = _meal_day()
    state = PlanState(
        request=req, candidates=meals, iteration=2,
        findings=(Finding(check="food_gap", severity="fail", message="gap",
                          window=(11 * 60, 21 * 60), iteration=2),),
    )
    itin, findings, outcome = Pipeline(index=None)._fallback(state, 3, navigator.resolve_leg)
    assert outcome == "anchors_with_meals"
    assert any(i.kind == "candidate" for i in itin.items)
    assert not auditor.has_failures(findings)


# --- status model ----------------------------------------------------------------


def test_status_fields(index):
    req = _late_show_request(22 * 60)
    itin = scheduler.build_itinerary(req, (), None, (), index)
    findings = auditor.audit(req, itin, {}, 0)
    status = auditor.plan_status(req, itin, findings, {}, "first_pass")
    assert status == PlanStatus(
        feasibility="feasible", data_verification="complete", outcome="first_pass"
    )
    assert status.verified

    unknown_hours = Candidate(id="park", name="Park", category="park",
                              location=MONTGOMERY, duration_min=30)
    itin2 = scheduler.build_itinerary(req, (unknown_hours,), None, (), index)
    s2 = auditor.plan_status(req, itin2, (), {"park": unknown_hours}, "first_pass")
    assert s2.feasibility == "undetermined"
    assert s2.data_verification == "partial"
    assert not s2.verified

    no_index = scheduler.build_itinerary(req, (), None, (), None)
    s3 = auditor.plan_status(req, no_index, (), {}, "first_pass")
    assert s3.data_verification == "estimated"


# --- narrator honesty --------------------------------------------------------------


class FakeProvider:
    def __init__(self, text):
        self.text = text

    def stream_text(self, prompt):
        yield self.text


def _state(index, status):
    req = _late_show_request(22 * 60)
    itin = scheduler.build_itinerary(req, (), None, (), index)
    return PlanState(request=req, itinerary=itin, status=status)


def test_opening_line_tracks_status(index):
    ok = PlanStatus(feasibility="feasible", data_verification="complete", outcome="first_pass")
    partial = ok.model_copy(update={"data_verification": "partial"})
    bad = ok.model_copy(update={"feasibility": "infeasible"})
    assert "verified plan" in narrator.opening_line(_state(index, ok))
    # The word is reserved for verified plans, even in negation, so the model
    # check can be strict without false positives on faithful paraphrase.
    assert "verified" not in narrator.opening_line(_state(index, partial)).lower()
    assert "does not work" in narrator.opening_line(_state(index, bad))
    for status in (ok, partial, bad):
        text = "".join(narrator.template_narrate(_state(index, status)))
        assert "provably reachable" not in text


def test_model_narration_with_invented_time_is_rejected(index):
    partial = PlanStatus(feasibility="feasible", data_verification="partial", outcome="first_pass")
    state = _state(index, partial)
    violations: list[str] = []
    out = "".join(narrator.narrate(state, FakeProvider("Leave at 13:37."), violations))
    assert violations == ["time 13:37 not in plan"]
    assert out == "".join(narrator.template_narrate(state))


def test_model_narration_cannot_claim_verified(index):
    partial = PlanStatus(feasibility="feasible", data_verification="partial", outcome="first_pass")
    violations: list[str] = []
    list(narrator.narrate(_state(index, partial), FakeProvider("A verified day."), violations))
    assert violations and "verified" in violations[0]


def test_consistent_model_narration_passes(index):
    ok = PlanStatus(feasibility="feasible", data_verification="complete", outcome="first_pass")
    violations: list[str] = []
    out = "".join(narrator.narrate(_state(index, ok), FakeProvider("Show at 20:00. Enjoy."), violations))
    assert violations == [] and out == "Show at 20:00. Enjoy."


def test_unaffordable_meal_does_not_evict_everything():
    """Regression: a $15 budget (transit allowance only) makes every meal
    unaffordable; the meal-window pass used to evict every free venue."""
    req = PlanRequest(service_date=SATURDAY, origin=MONTGOMERY, day_start_min=600,
                      day_end_min=20 * 60, budget_usd=15.0)
    park = Candidate(id="park", name="Park", category="park", location=MONTGOMERY,
                     duration_min=60, price_usd=0.0,
                     open_windows=(OpenWindow(start_min=600, end_min=1200),))
    meal = Candidate(id="meal", name="Meal", category="food", is_food=True,
                     location=MONTGOMERY, duration_min=45, price_usd=12.0,
                     open_windows=(OpenWindow(start_min=600, end_min=1200),))
    itin = scheduler.build_itinerary(
        req, (park, meal), None,
        (MaxTotalCost(amount_usd=15.0), RequireMealWindow(start_min=660, end_min=1200)),
        None,
    )
    assert [i.ref_id for i in itin.items if i.kind == "candidate"] == ["park"]

"""Baseline A: an LLM-only planner. Same candidates as Slackline, plus a leg
table; the model does all the planning (order, times, feasibility) in one
structured-output call at temperature 0.

Leg table: for every ordered pair of places, door-to-door minutes from
Slackline's Navigator at a 12:00 departure, its mode, and for transit legs the
last departure of the day. Travel is time-dependent; the table says so, and
the independent checker scores the plan against the real timetable.

Responses are cached on disk (var/eval_cache) keyed by prompt, model config
and repeat index, so a rerun re-scores without re-billing.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Optional

from pydantic import BaseModel, ValidationError

from slackline.core import navigator
from slackline.core.state import PlanRequest, minutes_to_hhmm

CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "var", "eval_cache")
TABLE_DEPART_MIN = 12 * 60

# Gemini responseSchema (OpenAPI subset).
GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "stops": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "STRING"},
                    "start_min": {"type": "INTEGER"},
                    "end_min": {"type": "INTEGER"},
                },
                "required": ["id", "start_min", "end_min"],
            },
        },
        "feasible": {"type": "BOOLEAN"},
        "issue": {"type": "STRING"},
    },
    "required": ["stops", "feasible", "issue"],
}


class Stop(BaseModel):
    id: str
    start_min: int
    end_min: int


class LlmPlan(BaseModel):
    stops: list[Stop]
    feasible: bool
    issue: str = ""


def leg_table(request: PlanRequest, candidates, index) -> list[str]:
    places = [("origin", request.origin)]
    places += [(a.id, a.location) for a in request.anchors]
    places += [(c.id, c.location) for c in candidates]
    rows = []
    for fid, floc in places:
        for tid, tloc in places:
            if fid == tid:
                continue
            leg = navigator.resolve_leg(
                index, fid, tid, floc, tloc, TABLE_DEPART_MIN, request.service_date
            )
            if leg.mode == "no_service":
                rows.append(f"{fid} -> {tid}: no transit at 12:00")
                continue
            minutes = leg.arrive_min - TABLE_DEPART_MIN
            extra = ""
            if leg.mode == "transit" and leg.last_depart_of_day_min is not None:
                extra = f", last departure of day {minutes_to_hhmm(leg.last_depart_of_day_min)}"
            rows.append(f"{fid} -> {tid}: {minutes} min {leg.mode} ({leg.provenance}){extra}")
    return rows


def build_prompt(request: PlanRequest, candidates, table: list[str]) -> str:
    catalog = [
        {
            "id": c.id, "name": c.name, "category": c.category,
            "duration_min": c.duration_min, "price_usd": c.price_usd,
            "open": (
                [[w.start_min, w.end_min] for w in c.open_windows]
                if c.open_windows is not None else "unknown"
            ),
            "is_food": c.is_food,
        }
        for c in candidates
    ]
    anchors = [
        {"id": a.id, "title": a.title, "start_min": a.start_min, "end_min": a.end_min}
        for a in request.anchors
    ]
    return (
        "You are planning one day in the San Francisco Bay Area. Produce the best "
        "feasible itinerary.\n"
        "Times are integer minutes after midnight of the service date (values above "
        "1440 are after midnight).\n"
        "Rules:\n"
        "- Every hard anchor must appear exactly once at exactly its start_min/end_min.\n"
        "- Leave 'origin' no earlier than day_start_min; be back at origin by "
        "day_end_min (later only if an anchor itself ends later).\n"
        "- Between consecutive stops allow the travel time from the leg table. Travel "
        "times were measured for a 12:00 departure; transit can be slower or stop "
        "running late at night: never plan a transit leg after its last departure.\n"
        "- Visit venues only within their open windows and for their full duration.\n"
        "- Total cost = sum of venue prices + $15 transit allowance; must not exceed "
        "the budget (null = no budget). Unknown price counts as $0.\n"
        "- Prefer venues matching the interests; include a meal on long days.\n"
        "- If the anchors themselves cannot all be kept and reached (or you cannot "
        "get home), set feasible=false and explain in 'issue'.\n"
        "Return JSON {stops: [{id, start_min, end_min}], feasible, issue} with stops "
        "in time order (anchors and venues only, no origin/home).\n\n"
        f"Service date: {request.service_date}\n"
        f"day_start_min: {request.day_start_min}, day_end_min: {request.day_end_min}\n"
        f"Budget USD: {request.budget_usd}\n"
        f"Interests: {list(request.interests)}\n"
        f"Hard anchors: {json.dumps(anchors)}\n"
        f"Venues: {json.dumps(catalog)}\n"
        "Leg table (door-to-door):\n" + "\n".join(table)
    )


def plan(
    request: PlanRequest, candidates, index, provider, repeat: int, retries: int = 4
) -> dict:
    """One baseline run. Returns stops, the model's own verdict, tokens,
    served model, latency, and any error. Never raises."""
    t0 = time.perf_counter()
    table = leg_table(request, candidates, index)
    prompt = build_prompt(request, candidates, table)
    table_ms = (time.perf_counter() - t0) * 1000
    key = hashlib.sha256(
        json.dumps([prompt, provider_signature(provider), repeat]).encode()
    ).hexdigest()[:32]
    path = os.path.join(CACHE_DIR, f"llm_{key}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        rec["cached"] = True
        return rec

    rec: dict = {"table_ms": round(table_ms, 1), "prompt_chars": len(prompt), "cached": False}
    last_err: Optional[str] = None
    log_start = len(getattr(provider, "call_log", []))
    backoff_ms = 0.0
    t_calls = time.perf_counter()
    for attempt in range(retries):
        try:
            res = provider.complete_structured(prompt, GEMINI_SCHEMA, temperature=0.0)
        except Exception as exc:  # provider-level failure (quota, network)
            last_err = f"{type(exc).__name__}: {str(exc)[:200]}"
            wait = min(60, 5 * 2 ** attempt)
            time.sleep(wait)
            backoff_ms += wait * 1000
            continue
        rec.update(
            # call_ms spans every attempt, failed ones and backoff included.
            call_ms=round((time.perf_counter() - t_calls) * 1000, 1),
            model=res.model, provider=res.provider,
            tokens_in=res.tokens_in, tokens_out=res.tokens_out,
        )
        try:
            parsed = LlmPlan.model_validate(res.payload)
            rec.update(
                stops=[{"ref": s.id, "start_min": s.start_min, "end_min": s.end_min} for s in parsed.stops],
                feasible_claim=parsed.feasible, issue=parsed.issue, error=None,
            )
        except ValidationError as exc:
            rec.update(stops=[], feasible_claim=None, issue="", error=f"invalid output: {exc.errors()[:2]}")
        break
    else:
        rec.update(stops=None, error=f"provider failed: {last_err}")
        return rec  # not cached: retry next time
    rec["calls"] = list(getattr(provider, "call_log", [])[log_start:])
    rec["backoff_ms"] = backoff_ms
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=1)
    return rec


def provider_signature(provider) -> list:
    return [
        getattr(provider, "_gemini_model", None) if getattr(provider, "_gemini_key", "") else None,
        getattr(provider, "_groq_model", None) if getattr(provider, "_groq_key", "") else None,
    ]


if __name__ == "__main__":
    # Dump the exact baseline prompt for one scenario (offline; no model call):
    #   python -m eval.baseline_llm persona_a > eval/sample_prompt_persona_a.txt
    import sys

    from eval.run import candidate_source, load_scenarios
    from slackline.schedule.index import ScheduleIndex

    sc = load_scenarios("bench", {sys.argv[1]})[0]
    req = PlanRequest.model_validate(sc["request"])
    cands, _ = candidate_source(sc)(req)
    db = os.path.join(os.path.dirname(CACHE_DIR), "..", "data", "schedule_index.sqlite")
    idx = ScheduleIndex(os.path.normpath(db))
    sys.stdout.write(build_prompt(req, cands, leg_table(req, cands, idx)))

"""Narrator stage: describe the plan. Streamed prose.

The Narrator may only describe state that already exists: it never invents
times, venues, or claims of verification. The opening line is derived from
the plan status, and the word "verified" appears only when the plan is
feasible AND its data is complete. Keyless it emits a deterministic template
summary, streamed in chunks so the UI path is identical.

Model narration is buffered and checked deterministically before anything is
shown: every HH:MM must come from the plan, no unplanned venue may be named,
and "verified" may not be claimed beyond the status. On any violation the
template is shown instead and the violation is reported for telemetry.
"""

from __future__ import annotations

import re
from typing import Iterator, Optional

from slackline.core.state import PlanState, minutes_to_hhmm

_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def narrate(
    state: PlanState, provider=None, violations: Optional[list[str]] = None
) -> Iterator[str]:
    if provider is not None:
        try:
            text = "".join(_model_narrate(state, provider))
        except Exception:
            text = None  # fall through to the template
        if text is not None:
            found = check_consistency(text, state)
            if not found:
                yield text
                return
            if violations is not None:
                violations.extend(found)
    yield from template_narrate(state)


def opening_line(state: PlanState) -> str:
    date = state.request.service_date
    status = state.status
    if status is None:
        return f"Here is your plan for {date}."
    if status.feasibility == "infeasible":
        fails = sum(
            1 for f in state.findings
            if f.iteration == state.iteration and f.severity == "fail"
        )
        return (
            f"This plan for {date} does not work as requested: "
            f"{fails} check(s) still fail."
        )
    if status.feasibility == "undetermined":
        return (
            f"Here is your plan for {date}. No check failed, but some checks "
            f"could not run because venue hours or prices are missing."
        )
    if status.verified:
        return (
            f"Here is your verified plan for {date}: every check passed, every "
            f"transit leg matches the published timetable, and every venue's "
            f"hours are known."
        )
    return (
        f"Here is your plan for {date}. Every check passed, but some legs or "
        f"venue hours are estimated, so it is not fully verified."
    )


def template_narrate(state: PlanState) -> Iterator[str]:
    """Deterministic keyless summary built purely from state."""
    itinerary = state.itinerary
    if itinerary is None:
        yield "No itinerary was produced."
        return
    yield opening_line(state) + "\n\n"
    by_id = {c.id: c for c in state.candidates}
    anchors = {a.id: a for a in state.request.anchors}

    def name_of(ref: str) -> str:
        """Human name for a plan ref. Internal ids never reach the reader,
        nor the model, since this text is also the Narrator's prompt."""
        if ref in ("origin", "home"):
            return state.request.origin_label
        if ref in anchors:
            return anchors[ref].title
        cand = by_id.get(ref)
        return cand.name if cand else ref

    for i, item in enumerate(itinerary.items):
        incoming = itinerary.transitions[i - 1].leg if i > 0 else None
        if incoming is not None and incoming.mode == "no_service":
            last = (
                f" (last {incoming.agency or 'transit'} departure "
                f"{minutes_to_hhmm(incoming.last_depart_of_day_min)})"
                if incoming.last_depart_of_day_min is not None
                else ""
            )
            yield (
                f"- No transit service from {name_of(incoming.from_ref)} to "
                f"{name_of(incoming.to_ref)} after "
                f"{minutes_to_hhmm(incoming.depart_min)}{last}\n"
            )
            if item.kind == "origin":
                continue  # no arrival time exists to report
        if item.kind == "origin":
            label = (
                f"Start from {state.request.origin_label}"
                if item.ref_id == "origin"
                else f"Back at {state.request.origin_label}"
            )
            yield f"- {minutes_to_hhmm(item.start_min)}  {label}\n"
        elif item.kind == "anchor":
            yield (
                f"- {minutes_to_hhmm(item.start_min)}-"
                f"{minutes_to_hhmm(item.end_min)}  {name_of(item.ref_id)} "
                f"(hard anchor)\n"
            )
        else:
            yield (
                f"- {minutes_to_hhmm(item.start_min)}-"
                f"{minutes_to_hhmm(item.end_min)}  {name_of(item.ref_id)}\n"
            )

    transit = [t.leg for t in itinerary.transitions if t.leg.mode == "transit"]
    matched = sum(1 for leg in transit if leg.provenance == "verified")
    if transit:
        rest = (
            "; the others are estimates and are flagged as such"
            if matched < len(transit) else ""
        )
        yield (
            f"\n{matched} of {len(transit)} transit legs match the published "
            f"Caltrain/BART timetables{rest}.\n"
        )
    tightest = min(
        (t for t in itinerary.transitions if t.leg.mode != "no_service"),
        key=lambda t: t.slack_min,
        default=None,
    )
    if tightest is not None:
        yield (
            f"Tightest transition: {name_of(tightest.from_ref)} to "
            f"{name_of(tightest.to_ref)} "
            f"with {tightest.slack_min} min of slack "
            f"({tightest.binding_constraint}).\n"
        )

    final = [f for f in state.findings if f.iteration == state.iteration]
    fails = [f for f in final if f.severity == "fail"]
    if any(f.options for f in fails):
        yield "\nYour hard anchors conflict on their own, so no activities were added.\n"
    elif state.degraded_to_anchors:
        kept = (
            "your hard anchors plus meals"
            if state.status is not None and state.status.outcome == "anchors_with_meals"
            else "your hard anchors"
        )
        yield f"\nRepair could not clear every failure, so the plan was reduced to {kept}.\n"
    if fails:
        yield "Still failing:\n"
        for f in fails:
            yield f"- {f.message}\n"
            for option in f.options:
                yield f"  Option: {option}\n"
    yield "(Template summary: no model narration.)"


def check_consistency(text: str, state: PlanState) -> list[str]:
    """Deterministic guard on model prose. Returns violations (empty = ok)."""
    facts = "".join(template_narrate(state))
    allowed = {f"{int(h):02d}:{m}" for h, m in _TIME_RE.findall(facts)}
    out = []
    for h, m in _TIME_RE.findall(text):
        t = f"{int(h):02d}:{m}"
        if t not in allowed:
            out.append(f"time {t} not in plan")
    planned = {i.ref_id for i in state.itinerary.items} if state.itinerary else set()
    lowered = text.lower()
    for cand in state.candidates:
        if cand.id not in planned and cand.name.lower() in lowered:
            out.append(f"venue '{cand.name}' not in plan")
    verified_ok = state.status is not None and state.status.verified
    if not verified_ok and "verified" in lowered:
        out.append("claims 'verified' but plan is not feasible with complete data")
    return out


def _model_narrate(state: PlanState, provider) -> Iterator[str]:
    facts = "".join(template_narrate(state))
    prompt = (
        "Rewrite this day-plan summary as warm, concise prose, 2 short "
        "paragraphs maximum. Keep the opening judgement as strong or weaker, "
        "never stronger. You may rephrase but may NOT add, remove, or alter "
        "any time, venue, failure, or verification claim, and do not use the "
        "word 'verified' unless the summary does:\n\n" + facts
    )
    yield from provider.stream_text(prompt)

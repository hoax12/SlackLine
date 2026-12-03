"""Anchor pre-check: are the hard anchors feasible on their own? Pure.

Runs before Scout. If the anchors alone already conflict (overlap, can't
travel between them in time, no way home after the last one), no candidate
choice or repair can help, so the pipeline skips the repair loop and returns
status ``infeasible`` with the specific conflict and deterministic options.

It reuses the Scheduler (anchors-only layout) and the Auditor, keeping only
the time/transit checks: an anchors-only day failing food_gap or budget is
not an anchor conflict.
"""

from __future__ import annotations

from typing import Optional

from slackline.core import auditor, constants, navigator, scheduler
from slackline.core.state import Finding, Itinerary, PlanRequest, minutes_to_hhmm

ANCHOR_CONFLICT_CHECKS = (constants.CHECK_FEASIBILITY, constants.CHECK_LAST_DEPARTURE)
NOT_MODELED = "rideshare, taxi, or driving (not modeled by Slackline)"


def check_anchors(
    request: PlanRequest,
    index: Optional[navigator.ScheduleIndexLike],
    leg_resolver=None,
) -> tuple[Itinerary, tuple[Finding, ...]]:
    """Returns the anchors-only itinerary and its conflicts (empty = ok)."""
    resolve = leg_resolver or navigator.resolve_leg
    itinerary = scheduler.build_itinerary(
        request, (), None, (), index, leg_resolver=resolve
    )
    findings = [
        f for f in auditor.audit(request, itinerary, {}, 0)
        if f.severity == "fail" and f.check in ANCHOR_CONFLICT_CHECKS
        # origin -> first anchor is excluded: the layout leaves home only 30
        # min before the first anchor, so a "conflict" there may just mean
        # "leave earlier". The full audit still checks that leg.
        and f.subject_ids[:1] != ("origin",)
    ]
    anchors = {a.id: a for a in request.anchors}
    _, day_end = scheduler.effective_day_bounds(request)
    out = []
    for f in findings:
        t = next(
            (t for t in itinerary.transitions
             if (t.from_ref, t.to_ref) == tuple(f.subject_ids[:2])),
            None,
        )
        options: list[str] = []
        src = anchors.get(t.from_ref) if t else None
        dst = anchors.get(t.to_ref) if t else None
        if t is not None and src is not None and dst is not None and src.end_min > dst.start_min:
            options.append(
                f"'{src.title}' and '{dst.title}' overlap by "
                f"{src.end_min - dst.start_min} min: drop or shorten one"
            )
        elif t is not None and src is not None:
            to_loc = dst.location if dst else request.origin
            deadline = (
                dst.start_min - constants.WALK_ARRIVAL_BUFFER_MIN if dst else day_end
            )
            leave_by = _latest_workable_departure(
                resolve, index, request, t.from_ref, t.to_ref,
                src.location, to_loc, src.start_min, src.end_min, deadline,
            )
            target = f"'{dst.title}'" if dst else request.origin_label
            if leave_by is not None:
                options.append(
                    f"leave '{src.title}' by {minutes_to_hhmm(leave_by)} to reach "
                    f"{target} in time (breaks the anchor)"
                )
            options.append(f"{NOT_MODELED} from '{src.title}' to {target}")
        out.append(f.model_copy(update={"options": tuple(options)}))
    return itinerary, tuple(out)


def _latest_workable_departure(
    resolve, index, request, from_ref, to_ref, from_loc, to_loc,
    lo: int, hi: int, deadline: int,
) -> Optional[int]:
    """Latest departure in [lo, hi] whose leg has service and arrives by the
    deadline. Workability is monotone in departure time (later never makes
    it easier), so binary search; ~9 leg resolutions."""

    def works(t: int) -> bool:
        leg = resolve(index, from_ref, to_ref, from_loc, to_loc, t, request.service_date)
        return leg.mode != "no_service" and leg.arrive_min <= deadline

    if not works(lo):
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if works(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo

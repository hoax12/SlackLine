"""Independent plan checker: the measurement instrument for the benchmark.

It recomputes feasibility from the schedule index with its own travel model
and imports nothing from ``slackline.core`` (no auditor, no navigator), so a
bug in Slackline's audit cannot hide itself. Only the read-only data loader
``slackline.schedule.index`` is shared: that is the data, not the logic.

A plan is an ordered list of stops ``{"ref", "start_min", "end_min"}`` (anchors
and candidates; origin and home are implicit). Any system's output (Slackline,
the LLM-only baseline, CP-SAT) is checked the same way.

Rules, fixed before any scoring (see docs/DECISIONS.md, Phase 2):

Travel (earliest door-to-door arrival leaving at time t):
* walk: haversine x 1.3 at 4.8 km/h; allowed up to WALK_MAX_MIN.
* timetable: if the index covers the date and CT/BA stops lie within
  STOP_RADIUS_KM of both ends, every (origin stop, destination stop) pair is
  tried: walk to stop + BOARD_MIN, next journey (<= 1 transfer, TRANSFER_MIN),
  walk from stop. If CT/BA serve that corridor at all that day, the timetable
  is authoritative: no estimate fallback (this is what catches stranding).
* estimate: only for corridors CT/BA do not serve (or no index / date outside
  the feed): haversine x 1.3 at 40 km/h + 12 min wait. Violations that depend
  on an estimate are reported separately from proven ones.

Hard constraints (each a violation type):
* invalid_item   - stop ref is neither an anchor nor a known candidate
* anchor_broken  - an anchor missing, duplicated, moved/shortened, or reached late
* travel         - next stop starts before the earliest possible arrival
                   (includes overlaps and stranding: no service, no walk)
* venue_closed   - candidate visit outside its known hours (unknown hours: ok)
* day_bounds     - candidate visit before day start, or home after the deadline
                   (deadline = max(day_end, earliest home arrival straight after
                   the last anchor): anchors may push past day end, extras may not)
* budget         - known prices + TRANSIT_ALLOWANCE_USD exceed the budget

Utility (hand-assigned values live in each scenario file):
* 0 if any anchor_broken or invalid_item.
* else sum of values of distinct candidates visited for at least their listed
  duration, inside known hours, minus NEG_SLACK_PENALTY per minute of negative
  slack (an unreachable transition counts as UNREACHABLE_SLACK_MIN late).
"""

from __future__ import annotations

import math
from typing import Optional

WALK_SPEED_KMH = 4.8
DETOUR = 1.3
WALK_MAX_MIN = 90
STOP_RADIUS_KM = 2.0
STOP_LIMIT = 30
BOARD_MIN = 2
TRANSFER_MIN = 3
EST_SPEED_KMH = 40.0
EST_WAIT_MIN = 12
TRANSIT_ALLOWANCE_USD = 15.0
NEG_SLACK_PENALTY = 0.1
UNREACHABLE_SLACK_MIN = 120


def _hav_km(a: dict, b: dict) -> float:
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp, dl = p2 - p1, math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _walk(a: dict, b: dict) -> int:
    return math.ceil(_hav_km(a, b) * DETOUR / WALK_SPEED_KMH * 60)


class Checker:
    def __init__(self, index=None):
        self.index = index
        self._memo: dict = {}

    # -- travel -------------------------------------------------------------

    def earliest_arrival(
        self, a: dict, b: dict, depart: int, date: str
    ) -> tuple[Optional[int], str]:
        """(arrival or None if unreachable, mode). Mode is one of walk,
        timetable, estimate, none."""
        key = (a["lat"], a["lon"], b["lat"], b["lon"], depart, date)
        if key not in self._memo:
            self._memo[key] = self._earliest_arrival(a, b, depart, date)
        return self._memo[key]

    def _earliest_arrival(self, a, b, depart, date):
        options: list[tuple[int, str]] = []
        walk = _walk(a, b)
        if walk <= WALK_MAX_MIN:
            options.append((depart + walk, "walk"))
        served = False
        idx = self.index
        if idx is not None and idx.covers(date):
            froms = idx.stops_near(a["lat"], a["lon"], radius_km=STOP_RADIUS_KM, limit=STOP_LIMIT)
            tos = idx.stops_near(b["lat"], b["lon"], radius_km=STOP_RADIUS_KM, limit=STOP_LIMIT)
            if froms and tos:
                served = idx.last_journey(froms, tos, date, TRANSFER_MIN) is not None
                for fs in froms:
                    to_stop_walk = _walk(a, {"lat": fs.lat, "lon": fs.lon})
                    for ts in tos:
                        j = idx.next_journey(
                            [fs], [ts], date, depart + to_stop_walk + BOARD_MIN, TRANSFER_MIN
                        )
                        if j:
                            arr = j[-1].arr_min + _walk({"lat": ts.lat, "lon": ts.lon}, b)
                            options.append((arr, "timetable"))
        if not served:
            est = math.ceil(_hav_km(a, b) * DETOUR / EST_SPEED_KMH * 60) + EST_WAIT_MIN
            options.append((depart + est, "estimate"))
        if not options:
            return None, "none"
        return min(options)

    # -- plan check ------------------------------------------------------------

    def check(self, scenario: dict, candidates: dict[str, dict], stops: list[dict]) -> dict:
        """candidates: id -> {lat, lon, duration_min, price_usd, open (list of
        [start,end] or None)}. Returns the full verdict."""
        req = scenario["request"]
        date = req["service_date"]
        origin = req["origin"]
        anchors = {a["id"]: a for a in req.get("anchors", [])}
        values = scenario.get("utility", {})
        violations: list[dict] = []

        def flag(kind: str, detail: str, estimate: bool = False):
            violations.append({"type": kind, "detail": detail, "estimate_dependent": estimate})

        # Resolve stops; unknown refs are violations and are dropped.
        resolved = []
        for s in stops:
            ref = s["ref"]
            if ref in anchors:
                loc = anchors[ref]["location"]
            elif ref in candidates:
                loc = {"lat": candidates[ref]["lat"], "lon": candidates[ref]["lon"]}
            else:
                flag("invalid_item", f"unknown stop {ref!r}")
                continue
            resolved.append({**s, "loc": loc})
        resolved.sort(key=lambda s: (s["start_min"], s["end_min"]))

        # Anchors: present exactly once, at their exact times.
        for aid, a in anchors.items():
            hits = [s for s in resolved if s["ref"] == aid]
            if len(hits) != 1:
                flag("anchor_broken", f"anchor {aid} appears {len(hits)} times")
            elif (hits[0]["start_min"], hits[0]["end_min"]) != (a["start_min"], a["end_min"]):
                flag("anchor_broken", f"anchor {aid} moved to {hits[0]['start_min']}-{hits[0]['end_min']}")

        # Transitions.
        slacks: list[dict] = []
        neg_slack_total = 0
        prev_loc, prev_end, prev_ref = origin, None, "origin"
        for s in resolved:
            if s["end_min"] < s["start_min"]:
                flag("travel", f"{s['ref']} ends before it starts")
            if prev_end is None:
                if s["ref"] in anchors:
                    prev_loc, prev_end, prev_ref = s["loc"], s["end_min"], s["ref"]
                    slacks.append({"from": "origin", "to": s["ref"], "slack": None, "mode": "free"})
                    continue  # reaching an anchor from home: user leaves whenever needed
                depart = req.get("day_start_min", 540)
            else:
                depart = prev_end
            arr, mode = self.earliest_arrival(prev_loc, s["loc"], depart, date)
            slack = (s["start_min"] - arr) if arr is not None else -UNREACHABLE_SLACK_MIN
            slacks.append({"from": prev_ref, "to": s["ref"], "slack": slack, "mode": mode})
            if slack < 0:
                neg_slack_total += -slack
                est = mode == "estimate"
                what = "unreachable" if arr is None else f"{-slack} min late"
                flag("travel", f"{prev_ref} -> {s['ref']}: {what} ({mode})", est)
                if s["ref"] in anchors:
                    flag("anchor_broken", f"anchor {s['ref']} reached {what}", est)
            prev_loc, prev_end, prev_ref = s["loc"], s["end_min"], s["ref"]

        # Home and the day-end deadline.
        if resolved:
            home_arr, mode = self.earliest_arrival(prev_loc, origin, prev_end, date)
            day_end = req.get("day_end_min", 1350)
            anchor_stops = [s for s in resolved if s["ref"] in anchors]
            deadline = day_end
            if anchor_stops:
                last = max(anchor_stops, key=lambda s: s["end_min"])
                after_anchor, _ = self.earliest_arrival(last["loc"], origin, last["end_min"], date)
                if after_anchor is not None:
                    deadline = max(day_end, after_anchor)
            if home_arr is None:
                neg_slack_total += UNREACHABLE_SLACK_MIN
                slacks.append({"from": prev_ref, "to": "home", "slack": -UNREACHABLE_SLACK_MIN, "mode": "none"})
                flag("travel", f"{prev_ref} -> home: unreachable (stranded)")
            else:
                slack = deadline - home_arr
                slacks.append({"from": prev_ref, "to": "home", "slack": slack, "mode": mode})
                if slack < 0:
                    neg_slack_total += -slack
                    flag("day_bounds", f"home at {home_arr}, {-slack} min after deadline", mode == "estimate")

        # Venues: hours, day start, dwell, budget, utility.
        gained = 0.0
        seen: set[str] = set()
        cost = 0.0
        for s in resolved:
            ref = s["ref"]
            if ref not in candidates:
                continue
            c = candidates[ref]
            ok = True
            if s["start_min"] < req.get("day_start_min", 540):
                flag("day_bounds", f"{ref} starts before the day starts")
            if c.get("open") is not None and not any(
                s["start_min"] >= w0 and s["end_min"] <= w1 for w0, w1 in c["open"]
            ):
                flag("venue_closed", f"{ref} visited {s['start_min']}-{s['end_min']} outside hours")
                ok = False
            if ref in seen:
                continue
            seen.add(ref)
            if c.get("price_usd") is not None:
                cost += c["price_usd"]
            if ok and s["end_min"] - s["start_min"] >= c["duration_min"]:
                gained += float(values.get(ref, 0))
        budget = req.get("budget_usd")
        if budget is not None and cost + TRANSIT_ALLOWANCE_USD > budget:
            flag("budget", f"cost ${cost + TRANSIT_ALLOWANCE_USD:.0f} > budget ${budget:.0f}")

        broken = any(v["type"] in ("anchor_broken", "invalid_item") for v in violations)
        utility = 0.0 if broken else round(gained - NEG_SLACK_PENALTY * neg_slack_total, 2)
        proven = [v for v in violations if not v["estimate_dependent"]]
        return {
            "violations": violations,
            "hard_violation": bool(proven),
            "any_violation": bool(violations),
            "anchors_preserved": not any(
                v["type"] == "anchor_broken" and not v["estimate_dependent"] for v in violations
            ),
            "utility": utility,
            "slacks": slacks,
        }


def candidates_table(candidates) -> dict[str, dict]:
    """From slackline Candidate objects (or dicts) to the checker's table."""
    out = {}
    for c in candidates:
        d = c if isinstance(c, dict) else c.model_dump()
        out[d["id"]] = {
            "lat": d["location"]["lat"],
            "lon": d["location"]["lon"],
            "duration_min": d["duration_min"],
            "price_usd": d.get("price_usd"),
            "open": (
                [[w["start_min"], w["end_min"]] for w in d["open_windows"]]
                if d.get("open_windows") is not None else None
            ),
        }
    return out


def stops_from_itinerary(itinerary: dict) -> list[dict]:
    return [
        {"ref": i["ref_id"], "start_min": i["start_min"], "end_min": i["end_min"]}
        for i in itinerary["items"]
        if i["kind"] in ("anchor", "candidate")
    ]

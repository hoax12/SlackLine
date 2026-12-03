"""Raw-GTFS validation of the hand-validated benchmark scenarios.

Reads the published feed zips (data/raw/CT.zip, data/raw/BA.zip) with the
csv module only. It shares no code with schedule/build_gtfs.py or
schedule/index.py, so it can catch errors in either. For each validated
scenario a hand-written query names the stations, the earliest boarding time
(anchor end + walk to the station + 5 min), and the deadline at home (day end
minus the walk from the station). The query output becomes the scenario's
``expected`` block: outcome, binding ride, and a source note.

    python -m eval.validate_raw --write      # updates scenarios/bench/*.json

``human_checked`` stays false: the rows come from the published GTFS text,
but no person has yet compared them with the agencies' printed timetables.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import zipfile

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(BACKEND, "data", "raw")
BENCH = os.path.join(BACKEND, "scenarios", "bench")
TRANSFER_MIN = 5


def hm(m: int) -> str:
    h, mm = divmod(m, 60)
    return f"{h:02d}:{mm:02d}" + (" (GTFS >24h, after midnight)" if h >= 24 else "")


def _rows(z: zipfile.ZipFile, name: str):
    with z.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig"))


def load(agency: str, date: str):
    """Trips running on date: trip_id -> (route, [(station, arr, dep)])."""
    z = zipfile.ZipFile(os.path.join(RAW, f"{agency}.zip"))
    d = dt.date.fromisoformat(date)
    ymd = date.replace("-", "")
    day = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][d.weekday()]
    active = {r["service_id"] for r in _rows(z, "calendar.txt")
              if r[day] == "1" and r["start_date"] <= ymd <= r["end_date"]}
    for r in _rows(z, "calendar_dates.txt"):
        if r["date"] == ymd:
            (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
    stops = {r["stop_id"]: r for r in _rows(z, "stops.txt")}

    def station(stop_id: str) -> str:
        s = stops[stop_id]
        parent = s.get("parent_station") or ""
        return (stops[parent]["stop_name"] if parent in stops else s["stop_name"]).strip()

    routes = {r["route_id"]: r.get("route_short_name") or r.get("route_long_name") for r in _rows(z, "routes.txt")}
    trips = {r["trip_id"]: routes.get(r["route_id"], "") for r in _rows(z, "trips.txt") if r["service_id"] in active}
    seqs: dict[str, list] = {}
    for r in _rows(z, "stop_times.txt"):
        if r["trip_id"] in trips:
            a, b = r["arrival_time"].split(":"), r["departure_time"].split(":")
            seqs.setdefault(r["trip_id"], []).append(
                (int(r["stop_sequence"]), station(r["stop_id"]), int(a[0]) * 60 + int(a[1]), int(b[0]) * 60 + int(b[1])))
    return {t: (trips[t], [x[1:] for x in sorted(v)]) for t, v in seqs.items()}


def rides(tt, from_names, to_pred):
    """All (trip, route, from, dep, to, arr) same-trip rides."""
    for trip, (route, seq) in tt.items():
        for i, (st, _, dep) in enumerate(seq):
            if any(st.startswith(n) for n in from_names):
                for st2, arr, _ in seq[i + 1:]:
                    if to_pred(st2):
                        yield trip, route, st, dep, st2, arr


def journeys(tt, from_names, to_names):
    """Direct and one-transfer journeys (same station name, >= TRANSFER_MIN).
    Station names match by prefix, so "San Francisco" never matches "South
    San Francisco"."""
    to_pred = lambda st: any(st.startswith(n) for n in to_names)
    out = [((r,), r[5]) for r in rides(tt, from_names, to_pred)]
    seconds: dict[str, list] = {}
    for r in rides(tt, [""], to_pred):
        seconds.setdefault(r[2], []).append(r)
    for r1 in rides(tt, from_names, lambda st: st in seconds):
        for r2 in seconds[r1[4]]:
            if r2[3] >= r1[5] + TRANSFER_MIN and r2[0] != r1[0]:
                out.append(((r1, r2), r2[5]))
    return out


def describe(j) -> str:
    return "; ".join(f"{r[1]} trip {r[0]}: {r[2]} {hm(r[3])} -> {r[4]} {hm(r[5])}" for r in j)


# Hand-written queries: (agency, from stations, to stations, board_after, deadline_at_station)
QUERIES = {
    "persona_a": ("CT", ["Palo Alto Station"], ["San Francisco Caltrain Station"], "21:00 dinner end + 5 walk + 5", 21 * 60 + 10, 23 * 60 + 45 - 6),
    "persona_b": ("BA", ["Civic Center"], ["Downtown Berkeley"], "22:30 show end + 2 walk + 5", 22 * 60 + 37, 24 * 60 - 2),
    "hack_sf_late_to_berkeley": ("BA", ["Montgomery", "Powell"], ["Downtown Berkeley"], "23:30 end + 7 walk + 5", 23 * 60 + 42, 25 * 60 + 30 - 2),
    "hack_stanford_from_sf": ("CT", ["Palo Alto Station", "Stanford Station"], ["San Francisco Caltrain Station"], "22:00 end + 30 walk + 5", 22 * 60 + 35, 25 * 60 - 42),
    "hack_oakland_ends_0130": ("BA", ["12th Street"], ["16th Street", "24th Street"], "01:30 end + 2 walk + 5", 25 * 60 + 37, 27 * 60 - 15),
    "conf_sj_convention": ("CT", ["San Jose Diridon Station"], ["San Francisco Caltrain Station"], "17:00 end + 20 walk + 5", 17 * 60 + 25, 22 * 60 - 6),
    "late_fox_oakland_to_sf": ("BA", ["19th Street", "12th Street"], ["Powell", "Montgomery"], "00:15 end + 3 walk + 5", 24 * 60 + 23, 26 * 60 + 30 - 5),
    "late_mission_to_berkeley_0100": ("BA", ["16th Street", "24th Street"], ["Downtown Berkeley"], "01:00 end + 10 walk + 5", 25 * 60 + 15, 27 * 60 - 2),
    "late_pa_to_sf_0030": ("CT", ["Palo Alto Station"], ["San Francisco Caltrain Station"], "00:30 end + 5 walk + 5", 24 * 60 + 40, 27 * 60 - 6),
    "late_oracle_to_fremont": ("BA", ["Embarcadero", "Montgomery"], ["Fremont"], "22:30 end + 28 walk + 5", 23 * 60 + 3, 25 * 60 + 30 - 2),
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    cache: dict = {}
    for sid, (agency, froms, tos, how, board, deadline) in QUERIES.items():
        path = os.path.join(BENCH, f"{sid}.json")
        sc = json.load(open(path, encoding="utf-8"))
        date = sc["request"]["service_date"]
        tt = cache.setdefault((agency, date), load(agency, date))
        js = journeys(tt, froms, tos)
        after = sorted((j for j in js if j[0][0][3] >= board), key=lambda j: (j[1], len(j[0]), -j[0][0][3]))
        last = max(js, key=lambda j: (j[0][0][3], -j[1])) if js else None
        first = after[0] if after else None
        feasible = first is not None and first[1] <= deadline
        expected = {
            "anchors_feasible": feasible,
            "binding": (
                f"first ride home: {describe(first[0])}" if first
                else "no ride after the anchor ends"
            ),
            "last_ride_of_day": describe(last[0]) if last else "none",
            "query": f"{agency}: {froms} -> {tos} on {date}; board after {hm(board)} ({how}); "
                     f"arrive station by {hm(deadline)} (day end minus walk home)",
            "source": f"published GTFS feed data/raw/{agency}.zip (stop_times/trips/calendar[_dates].txt), "
                      f"read by eval/validate_raw.py",
            "human_checked": False,
        }
        print(f"{sid}: feasible={feasible}\n  {expected['binding']}\n  last: {expected['last_ride_of_day']}")
        if args.write:
            sc["expected"] = expected
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(sc, fh, indent=2)
                fh.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

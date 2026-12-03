"""Read-only ScheduleIndex loader. Pure: zero network, zero keys.

Reads the compact SQLite index produced by ``build_gtfs.py``. The connection
is opened lazily (cold-start friendly) and read-only. All query results are
plain tuples/dataclasses so the deterministic core can consume them without
importing anything from here (the Navigator types the index structurally).

Time convention matches the rest of Slackline: minutes past midnight of the
service date, with post-midnight service above 1440 (GTFS 24:xx preserved).
"""

from __future__ import annotations

import bisect
import datetime as dt
import math
import sqlite3
from dataclasses import dataclass
from typing import NamedTuple, Optional


@dataclass(frozen=True)
class Stop:
    agency: str
    stop_id: str
    name: str
    lat: float
    lon: float


class Departure(NamedTuple):
    """One scheduled ride between two stops on one trip. A NamedTuple, not a
    frozen dataclass: a cold plan builds ~270k of these and frozen-dataclass
    construction was the top remaining cost."""

    agency: str
    trip_id: str
    route: str
    headsign: str
    from_stop: Stop
    to_stop: Stop
    dep_min: int
    arr_min: int


_WEEKDAY_COLUMNS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
)


class ScheduleIndex:
    """Lazy, read-only view over the schedule SQLite index."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._con: Optional[sqlite3.Connection] = None
        self._meta: Optional[dict[str, str]] = None
        self._stops: Optional[list[Stop]] = None
        self._service_cache: dict[tuple[str, str], frozenset[str]] = {}
        # Pure memoization: the Scheduler resolves the same stop pairs over
        # and over across insertion trials; the SQL scan is the hot path.
        self._pair_cache: dict[tuple, list[Departure]] = {}
        self._near_cache: dict[tuple, list[Stop]] = {}
        self._stop_lookup_cache: Optional[dict[tuple[str, str], Stop]] = None
        self._timetables: dict[tuple[str, str], tuple[dict, dict]] = {}

    # -- plumbing ----------------------------------------------------------

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            uri = f"file:{self._db_path}?mode=ro"
            self._con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        return self._con

    @property
    def meta(self) -> dict[str, str]:
        if self._meta is None:
            self._meta = dict(self.con.execute("SELECT key, value FROM meta"))
        return self._meta

    # -- metadata ----------------------------------------------------------

    @property
    def build_date(self) -> str:
        return self.meta.get("build_date", "unknown")

    @property
    def agencies(self) -> tuple[str, ...]:
        return tuple(a for a in self.meta.get("agencies", "").split(",") if a)

    def validity(self, agency: str) -> tuple[str, str]:
        """(start, end) as GTFS YYYYMMDD strings."""
        return (
            self.meta.get(f"feed_start_{agency}", ""),
            self.meta.get(f"feed_end_{agency}", ""),
        )

    def covers(self, service_date: str) -> bool:
        """True when every agency's calendar covers the ISO date."""
        compact = service_date.replace("-", "")
        for agency in self.agencies:
            start, end = self.validity(agency)
            if not start or not end or not (start <= compact <= end):
                return False
        return True

    # -- stops ---------------------------------------------------------------

    def all_stops(self) -> list[Stop]:
        if self._stops is None:
            self._stops = [
                Stop(*row)
                for row in self.con.execute(
                    "SELECT agency, stop_id, name, lat, lon FROM stops"
                )
            ]
        return self._stops

    def stops_near(
        self, lat: float, lon: float, radius_km: float = 1.2, limit: int = 4
    ) -> list[Stop]:
        """Stops within radius, nearest first. Station counts are small
        (tens), so a python-side scan is simpler and fast enough."""
        cache_key = (round(lat, 5), round(lon, 5), radius_km, limit)
        cached = self._near_cache.get(cache_key)
        if cached is not None:
            return cached
        scored = []
        for stop in self.all_stops():
            d = _haversine_km(lat, lon, stop.lat, stop.lon)
            if d <= radius_km:
                scored.append((d, stop))
        scored.sort(key=lambda pair: (pair[0], pair[1].agency, pair[1].stop_id))
        result = [stop for _, stop in scored[:limit]]
        self._near_cache[cache_key] = result
        return result

    # -- service calendars ------------------------------------------------------

    def active_services(self, agency: str, service_date: str) -> frozenset[str]:
        """Service ids running on the ISO date. calendar_dates overrides
        calendar: exception 1 adds, exception 2 removes."""
        key = (agency, service_date)
        if key in self._service_cache:
            return self._service_cache[key]
        date = dt.date.fromisoformat(service_date)
        compact = service_date.replace("-", "")
        weekday_col = _WEEKDAY_COLUMNS[date.weekday()]
        active = {
            row[0]
            for row in self.con.execute(
                f"SELECT service_id FROM calendar WHERE agency=? AND {weekday_col}=1 "
                "AND start_date<=? AND end_date>=?",
                (agency, compact, compact),
            )
        }
        for service_id, exception_type in self.con.execute(
            "SELECT service_id, exception_type FROM calendar_dates "
            "WHERE agency=? AND date=?",
            (agency, compact),
        ):
            if exception_type == 1:
                active.add(service_id)
            elif exception_type == 2:
                active.discard(service_id)
        result = frozenset(active)
        self._service_cache[key] = result
        return result

    # -- in-memory timetable ---------------------------------------------------------

    def _timetable(self, agency: str, service_date: str) -> tuple[dict, dict]:
        """Every trip running on the date, loaded in one scan and memoized.

        ``trips``: trip_id -> (route, headsign, ((stop_id, arr, dep), ...) in
        stop_sequence order). ``visits``: stop_id -> [(trip_id, position)].
        The feed is small (~60k stop_times), so this replaces per-query SQL
        self-joins, which were ~90% of plan latency.
        """
        key = (agency, service_date)
        cached = self._timetables.get(key)
        if cached is not None:
            return cached
        services = self.active_services(agency, service_date)
        meta: dict[str, tuple[str, str]] = {}
        for trip_id, service_id, headsign, short_name, long_name in self.con.execute(
            "SELECT t.trip_id, t.service_id, t.headsign, r.short_name, r.long_name "
            "FROM trips t LEFT JOIN routes r "
            "ON r.agency=t.agency AND r.route_id=t.route_id WHERE t.agency=?",
            (agency,),
        ):
            if service_id in services:
                meta[trip_id] = (short_name or long_name or agency, headsign or "")
        seqs: dict[str, list[tuple[str, int, int]]] = {}
        for trip_id, stop_id, arr, dep in self.con.execute(
            "SELECT trip_id, stop_id, arr_min, dep_min FROM stop_times "
            "WHERE agency=? ORDER BY trip_id, seq",
            (agency,),
        ):
            if trip_id in meta:
                seqs.setdefault(trip_id, []).append((stop_id, arr, dep))
        trips: dict[str, tuple[str, str, tuple]] = {}
        visits: dict[str, list[tuple[str, int]]] = {}
        for trip_id, seq in seqs.items():
            trips[trip_id] = (*meta[trip_id], tuple(seq))
            for pos, (stop_id, _, _) in enumerate(seq):
                visits.setdefault(stop_id, []).append((trip_id, pos))
        result = (trips, visits)
        self._timetables[key] = result
        return result

    # -- departures ----------------------------------------------------------------

    def departures_between(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
    ) -> list[Departure]:
        """All same-trip rides from any from_stop to any to_stop on the date,
        sorted by departure time. Same-trip with increasing stop_sequence is
        what makes a ride real (right line, right direction)."""
        cache_key = (
            tuple(sorted((s.agency, s.stop_id) for s in from_stops)),
            tuple(sorted((s.agency, s.stop_id) for s in to_stops)),
            service_date,
        )
        cached = self._pair_cache.get(cache_key)
        if cached is not None:
            return cached
        by_agency: dict[str, tuple[list[Stop], list[Stop]]] = {}
        for stop in from_stops:
            by_agency.setdefault(stop.agency, ([], []))[0].append(stop)
        for stop in to_stops:
            by_agency.setdefault(stop.agency, ([], []))[1].append(stop)

        out: list[Departure] = []
        for agency, (froms, tos) in by_agency.items():
            if not froms or not tos:
                continue
            trips, visits = self._timetable(agency, service_date)
            stop_by_id = {s.stop_id: s for s in froms + tos}
            to_ids = {s.stop_id for s in tos}
            for f_id in dict.fromkeys(s.stop_id for s in froms):
                for trip_id, pos in visits.get(f_id, ()):
                    route, headsign, seq = trips[trip_id]
                    dep = seq[pos][2]
                    for t_id, arr, _ in seq[pos + 1:]:
                        if t_id in to_ids:
                            out.append(Departure(
                                agency, trip_id, route, headsign,
                                stop_by_id[f_id], stop_by_id[t_id], dep, arr,
                            ))
        out.sort(key=lambda d: (d.dep_min, d.arr_min, d.agency, d.trip_id))
        self._pair_cache[cache_key] = out
        return out

    def next_departure(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
        after_min: int,
    ) -> Optional[Departure]:
        """Earliest ride departing at or after ``after_min``; among equal
        departures the earliest arrival wins (then agency/trip id, stable)."""
        for dep in self.departures_between(from_stops, to_stops, service_date):
            if dep.dep_min >= after_min:
                return dep
        return None

    def last_departure(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
    ) -> Optional[Departure]:
        """Last ride of the service day, post-midnight (24:xx) included."""
        departures = self.departures_between(from_stops, to_stops, service_date)
        return departures[-1] if departures else None

    # -- one-transfer journeys ------------------------------------------------
    #
    # Single-seat rides alone understate late service: the last SF-bound
    # train from Downtown Berkeley is not the last Red-line departure but an
    # Orange ride plus a Yellow transfer. A journey is one or two same-agency
    # rides with a transfer buffer between them. Cross-agency transfers are
    # out of scope for v1 (documented in DECISIONS.md).

    def _rides_from(self, from_stops: list[Stop], service_date: str) -> list[Departure]:
        """Rides from any of from_stops to every downstream stop."""
        return self._half_rides(from_stops, service_date, from_side=True)

    def _rides_to(self, to_stops: list[Stop], service_date: str) -> list[Departure]:
        """Rides into any of to_stops from every upstream stop."""
        return self._half_rides(to_stops, service_date, from_side=False)

    def _half_rides(
        self, stops: list[Stop], service_date: str, from_side: bool
    ) -> list[Departure]:
        cache_key = (
            "half",
            tuple(sorted((s.agency, s.stop_id) for s in stops)),
            service_date,
            from_side,
        )
        cached = self._pair_cache.get(cache_key)
        if cached is not None:
            return cached
        stop_lookup = self._stop_lookup()
        out: list[Departure] = []
        by_agency: dict[str, list[Stop]] = {}
        for stop in stops:
            by_agency.setdefault(stop.agency, []).append(stop)
        for agency, pinned in by_agency.items():
            trips, visits = self._timetable(agency, service_date)
            for pin_id in dict.fromkeys(s.stop_id for s in pinned):
                for trip_id, pos in visits.get(pin_id, ()):
                    route, headsign, seq = trips[trip_id]
                    if from_side:
                        f_id, _, dep = seq[pos]
                        pairs = ((f_id, dep, t_id, arr) for t_id, arr, _ in seq[pos + 1:])
                    else:
                        t_id, arr, _ = seq[pos]
                        pairs = ((f_id, dep, t_id, arr) for f_id, _, dep in seq[:pos])
                    for f_id, dep, t_id, arr in pairs:
                        f_stop = stop_lookup.get((agency, f_id))
                        t_stop = stop_lookup.get((agency, t_id))
                        if f_stop is None or t_stop is None:
                            continue
                        out.append(Departure(
                            agency, trip_id, route, headsign, f_stop, t_stop, dep, arr,
                        ))
        self._pair_cache[cache_key] = out
        return out

    def _stop_lookup(self) -> dict[tuple[str, str], Stop]:
        if self._stop_lookup_cache is None:
            self._stop_lookup_cache = {
                (s.agency, s.stop_id): s for s in self.all_stops()
            }
        return self._stop_lookup_cache

    # The Scheduler calls next_journey thousands of times per plan while it
    # tries insertion positions, so the after_min-independent structure is
    # precomputed once per (stop set, date) and each query is a bisect.

    def _from_tables(self, from_stops: list[Stop], service_date: str) -> dict:
        """Per intermediate station: first-leg rides sorted by (dep, arr, trip)
        with a suffix argmin over (arr, dep, trip) — 'earliest arrival among
        departures at or after t' in O(log n) — plus the same rides sorted by
        (arr,) with a prefix argmax over (dep, -arr, trip) — 'latest departure
        among arrivals at or before t'."""
        key = (
            "from_tables",
            tuple(sorted((s.agency, s.stop_id) for s in from_stops)),
            service_date,
        )
        cached = self._pair_cache.get(key)
        if cached is not None:
            return cached
        groups: dict[tuple[str, str], list[Departure]] = {}
        for ride in self._rides_from(from_stops, service_date):
            groups.setdefault(_station(ride.to_stop), []).append(ride)
        tables = {}
        for group_key, rides in groups.items():
            by_dep = sorted(rides, key=lambda d: (d.dep_min, d.arr_min, d.trip_id))
            deps = [d.dep_min for d in by_dep]
            suffix_min_arr: list[int] = [0] * len(by_dep)
            best = len(by_dep) - 1
            for i in range(len(by_dep) - 1, -1, -1):
                cand, cur = by_dep[i], by_dep[best]
                if (cand.arr_min, cand.dep_min, cand.trip_id) <= (
                    cur.arr_min, cur.dep_min, cur.trip_id
                ):
                    best = i
                suffix_min_arr[i] = best
            by_arr = sorted(rides, key=lambda d: d.arr_min)
            arrs = [d.arr_min for d in by_arr]
            prefix_max_dep: list[int] = [0] * len(by_arr)
            best = 0
            for i in range(len(by_arr)):
                cand, cur = by_arr[i], by_arr[best]
                if (cand.dep_min, -cand.arr_min, cand.trip_id) >= (
                    cur.dep_min, -cur.arr_min, cur.trip_id
                ):
                    best = i
                prefix_max_dep[i] = best
            tables[group_key] = (by_dep, deps, suffix_min_arr,
                                 by_arr, arrs, prefix_max_dep)
        self._pair_cache[key] = tables
        return tables

    def _to_tables(self, to_stops: list[Stop], service_date: str) -> dict:
        """Per intermediate station: second-leg rides sorted by (dep, arr, trip)
        — 'first connection departing at or after t' is a bisect — plus the
        single ride with the latest departure (max (dep, -arr, trip))."""
        key = (
            "to_tables",
            tuple(sorted((s.agency, s.stop_id) for s in to_stops)),
            service_date,
        )
        cached = self._pair_cache.get(key)
        if cached is not None:
            return cached
        groups: dict[tuple[str, str], list[Departure]] = {}
        for ride in self._rides_to(to_stops, service_date):
            groups.setdefault(_station(ride.from_stop), []).append(ride)
        tables = {}
        for group_key, rides in groups.items():
            by_dep = sorted(rides, key=lambda d: (d.dep_min, d.arr_min, d.trip_id))
            deps = [d.dep_min for d in by_dep]
            last = max(rides, key=lambda d: (d.dep_min, -d.arr_min, d.trip_id))
            tables[group_key] = (by_dep, deps, last)
        self._pair_cache[key] = tables
        return tables

    def next_journey(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
        after_min: int,
        transfer_buffer_min: int,
    ) -> Optional[tuple[Departure, ...]]:
        """Earliest-arriving journey (direct or one transfer) departing at or
        after ``after_min``. Deterministic: final arrival, then fewer rides,
        then departure time, then trip ids."""
        key = (
            "next_journey",
            tuple(sorted((s.agency, s.stop_id) for s in from_stops)),
            tuple(sorted((s.agency, s.stop_id) for s in to_stops)),
            service_date,
            after_min,
            transfer_buffer_min,
        )
        if key not in self._pair_cache:
            self._pair_cache[key] = self._next_journey(
                from_stops, to_stops, service_date, after_min, transfer_buffer_min
            )
        return self._pair_cache[key]

    def _next_journey(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
        after_min: int,
        transfer_buffer_min: int,
    ) -> Optional[tuple[Departure, ...]]:
        candidates: list[tuple[Departure, ...]] = []
        direct = self.next_departure(from_stops, to_stops, service_date, after_min)
        if direct is not None:
            candidates.append((direct,))

        to_ids = {_station(s) for s in to_stops}
        from_ids = {_station(s) for s in from_stops}
        from_tables = self._from_tables(from_stops, service_date)
        to_tables = self._to_tables(to_stops, service_date)
        for key, (by_dep, deps, suffix_min_arr, _, _, _) in from_tables.items():
            if key in to_ids or key in from_ids:
                continue
            second_group = to_tables.get(key)
            if second_group is None:
                continue
            i = bisect.bisect_left(deps, after_min)
            if i >= len(by_dep):
                continue
            first = by_dep[suffix_min_arr[i]]
            s_by_dep, s_deps, _ = second_group
            j = bisect.bisect_left(s_deps, first.arr_min + transfer_buffer_min)
            if j >= len(s_by_dep):
                continue
            candidates.append((first, s_by_dep[j]))

        if not candidates:
            return None
        return min(
            candidates,
            key=lambda j: (
                j[-1].arr_min,
                len(j),
                j[0].dep_min,
                tuple(r.trip_id for r in j),
            ),
        )

    def last_journey(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
        transfer_buffer_min: int,
    ) -> Optional[tuple[Departure, ...]]:
        """Journey with the latest possible initial departure of the service
        day (direct or one transfer), post-midnight included."""
        key = (
            "last_journey",
            tuple(sorted((s.agency, s.stop_id) for s in from_stops)),
            tuple(sorted((s.agency, s.stop_id) for s in to_stops)),
            service_date,
            transfer_buffer_min,
        )
        if key not in self._pair_cache:
            self._pair_cache[key] = self._last_journey(
                from_stops, to_stops, service_date, transfer_buffer_min
            )
        return self._pair_cache[key]

    def _last_journey(
        self,
        from_stops: list[Stop],
        to_stops: list[Stop],
        service_date: str,
        transfer_buffer_min: int,
    ) -> Optional[tuple[Departure, ...]]:
        candidates: list[tuple[Departure, ...]] = []
        direct = self.last_departure(from_stops, to_stops, service_date)
        if direct is not None:
            candidates.append((direct,))

        to_ids = {_station(s) for s in to_stops}
        from_ids = {_station(s) for s in from_stops}
        from_tables = self._from_tables(from_stops, service_date)
        to_tables = self._to_tables(to_stops, service_date)
        for key, (_, _, last_second) in to_tables.items():
            if key in to_ids or key in from_ids:
                continue
            first_group = from_tables.get(key)
            if first_group is None:
                continue
            _, _, _, by_arr, arrs, prefix_max_dep = first_group
            latest_arr_allowed = last_second.dep_min - transfer_buffer_min
            i = bisect.bisect_right(arrs, latest_arr_allowed) - 1
            if i < 0:
                continue
            candidates.append((by_arr[prefix_max_dep[i]], last_second))

        if not candidates:
            return None
        return max(
            candidates,
            key=lambda j: (
                j[0].dep_min,
                -len(j),
                -j[-1].arr_min,
                tuple(r.trip_id for r in j),
            ),
        )


def _station(stop: Stop) -> tuple[str, str]:
    """Transfer key. BART publishes one stop_id per platform (MacArthur is
    K30-1..K30-4), so keying transfers on stop_id silently dropped every
    cross-platform change, e.g. the late-night Yellow->Orange at MacArthur.
    Platforms of one station share a name; the transfer buffer covers the
    platform change."""
    return (stop.agency, stop.name)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def load_index(db_path: str) -> ScheduleIndex:
    return ScheduleIndex(db_path)

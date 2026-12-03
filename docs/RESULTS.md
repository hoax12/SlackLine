# RESULTS

Every number here is measured, never estimated. Each entry records the exact
command, date, git SHA, and scenario count. Missed targets are recorded as is.

Machine for all latency entries: the author's Windows 11 laptop, Python 3.12.1,
offline (fixture venues, no weather, no model keys), real index
`data/schedule_index.sqlite` (build date 2026-09-23).

Two latency modes, because the `ScheduleIndex` memoizes per process:

- **cold**: `--fresh-index`, a new `ScheduleIndex` per run. This is what the first
  request after a server start sees.
- **warm**: one `ScheduleIndex` shared across runs (the runner's default; a
  long-lived server). Run 0 of each persona is cold, so p95 over 5 runs is the cold
  number.

## Phase 1 baseline (before any change)

- Date: 2026-12-03
- Git SHA: 3159db7 (plus the uncommitted runner flag `--fresh-index`; no pipeline code changed)
- Scenarios: 3 personas x 5 repeats = 15 runs per mode
- Commands (from `backend/`):
  - cold: `python scenarios/runner.py --db data/schedule_index.sqlite --repeat 5 --fresh-index`
  - warm: `python scenarios/runner.py --db data/schedule_index.sqlite --repeat 5`

| persona | cold p50 ms | cold p95 ms | warm p50 ms | warm p95 ms |
|---|---|---|---|---|
| persona_a | 18837 | 20252 | 585 | 19348 |
| persona_b | 28142 | 30008 | 427 | 29448 |
| persona_c | 19238 | 20800 | 360 | 20453 |

Profile (cProfile, one cold persona_b run, 20.1 s total): `ScheduleIndex._half_rides`
12.6 s cumulative over 77 calls, `departures_between` 5.9 s over 2,830 calls.
The phase doc's "2.6-4 s" figure did not reproduce on this machine: cold runs are
~19-30 s, and only memo-warm runs are sub-second.

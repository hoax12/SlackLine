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

## Phase 1 after (latency + correctness fixes)

- Date: 2026-12-03
- Git SHA: 6834ffb
- Scenarios: 3 personas x 5 repeats = 15 runs per mode
- Commands: identical to the baseline above (cold: `--fresh-index`; warm: default)

| persona | cold p50 ms | cold p95 ms | warm p50 ms | warm p95 ms |
|---|---|---|---|---|
| persona_a | 2483 | 2803 | 236 | 1659 |
| persona_b | 1962 | 3046 | 184 | 1953 |
| persona_c | 1701 | 1973 | 189 | 1731 |

Target "under 500 ms offline": **met warm (p50 184-236 ms), missed cold (p50
1.7-2.5 s)**. Cold cost is now building per-stop ride tables on first touch.
Before/after compare the same 3 scenarios but not identical work: after the fixes,
persona_b plans a meal and repairs instead of degrading, and every plan runs the
anchor pre-check.

Golden test (`tests/contract/test_golden.py`): the index speedup alone left all
6 golden outputs (3 personas x fixture/real DB) byte-identical. Goldens were then
regenerated on purpose for the correctness fixes below.

Batch outcomes at 6834ffb (both modes identical, 15 runs): clean first pass 5,
repaired 10, fell to fallback 0; verified transit leg share 0.727.
(Baseline 3159db7: persona_b degraded to anchors on all 5 runs.)

### Per-persona result after Phase 1 (real index, offline, keyless)

| persona | feasibility | data_verification | outcome | tightest slack |
|---|---|---|---|---|
| persona_a | undetermined | partial | repaired | 51 min (was 21) |
| persona_b | feasible | complete | repaired | 16 min (ride home) |
| persona_c | undetermined | partial | first_pass | 41 min |

`undetermined` for A and C: placed venues without published hours (parks), so
venue_hours could not run. `partial`: Muni legs are not modeled and stay estimated.

### Correction to the phase doc's persona_b premise

The doc says the show ends 22:30, after the last BART (21:28). That 21:28 came
from a bug: transfers were keyed on platform stop_id, so BART cross-platform
transfers were invisible. The published feed (BA, valid 2026-08-10..2027-01-10)
has, on Sat 2026-08-15, Civic Center 22:50 Blue-N -> Lake Merritt 23:08, Orange-N
23:29 -> Downtown Berkeley 23:43 (also Yellow-N 22:55 -> MacArthur 23:17, Orange-N
23:38 -> Downtown Berkeley 23:43). Last journey Montgomery -> Berkeley that night
leaves 00:20 (+1d). So persona_b is **feasible**, not infeasible. The infeasible
path is covered by tests with a show ending 02:00 (no service) and by persona_b on
the fixture index (home 00:04, 4 min after its 24:00 day end: pre-check returns
infeasible with "leave by 22:14" and the not-modeled option).

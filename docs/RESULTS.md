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

## Phase 2: evaluation benchmark

- Date: 2026-12-03
- Git SHA: 9defbc9 (clean tree for `backend/`)
- Command (from `backend/`): `python -m eval.run --systems greedy,greedy_llm,llm --repeat 3`
- Scenarios: 40 dev (`scenarios/bench`), 3 repeats per system = 120 runs per system, 360 total, 0 errors.
  Holdout (`scenarios/holdout`, 10) **not run**: reserved for a single final run.
- Full report: `backend/eval/report.md`; per-run records: `backend/var/eval/runs_20261203_152204.jsonl` (gitignored).
- Systems: `greedy` = Slackline keyless (heuristic Selector, template Narrator); `greedy_llm` =
  Slackline with live Selector + Narrator; `llm` = LLM-only planner (same candidates + leg table,
  temperature 0, schema-constrained output).
- Scored by the independent checker (`eval/checker.py`, no shared logic with Slackline).
  35 of 40 scenarios have feasible anchors per the checker; 5 are infeasible by construction.

### Headline (feasible scenarios, 105 runs per system)

| system | hard-constraint violation rate | utility mean | optimality gap |
|---|---|---|---|
| greedy | 0.0% (0/105) | 5.57 | n/a until Phase 3 |
| greedy_llm | 0.0% (0/105) | 4.80 | n/a until Phase 3 |
| llm (baseline A) | 25.7% (27/105) | 4.72 | n/a until Phase 3 |

LLM-only proven violation types on feasible scenarios (counts of violations, not runs):
budget 18, venue_closed 16, travel 4, anchor_broken 1.

### Other metrics

| metric | greedy | greedy_llm | llm |
|---|---|---|---|
| anchor preservation, feasible scenarios | 105/105 | 105/105 | 104/105 |
| detected infeasible (15 runs on 5 infeasible scenarios) | 15/15 | 15/15 | 3/15 |
| silent failures (claims success, checker proves a violation; all 120 runs) | 0 | 0 | 39 |
| estimate-dependent violations (feasible) | 3 runs | 3 runs | 3 runs |
| latency p50 / p95 ms | 89 / 1098 | 10662 / 18408 | 1859 / 5891 |
| tokens per plan (mean) | 0 | 3771 | 17614 |
| cost per plan, USD list price | 0 | 0.0042 | 0.0055 |
| narration consistency | - | 99.2% (119/120) | - |

Notes, so none of these numbers is read wrong:
- Anchor preservation over all 120 runs is 95.0% / 95.0% / 94.2%; every miss outside the feasible set
  is in `conflict_overlap` or `conflict_too_far`, where the anchors cannot all be kept by construction.
- The 3 estimate-dependent runs per system are all `conflict_sj_to_berkeley` (needs a Caltrain->BART
  transfer; cross-agency transfers are not modeled, so the checker can only estimate).
- The LLM baseline detected only `conflict_overlap` as infeasible; it claimed the three stranding
  scenarios and `conflict_too_far` were feasible in all 12 runs.
- `greedy_llm` is not pure Gemini: 21/120 runs used Groq `openai/gpt-oss-120b` for at least one call
  (Gemini failure -> fallback), and 3/120 runs fell back to the heuristic Selector. Gemini requests for
  `gemini-2.5-flash` were served by `gemini-3.5-flash-lite` (response `modelVersion`).
- The one narration violation (`conflict_three_cities`) was a model-invented time (16:00); the template
  was shown instead and the violation was logged.
- Cost is list price at the standard paid tier (Gemini 3.5 Flash-Lite $0.30/$2.50 per 1M in/out; Groq
  gpt-oss-120b $0.15/$0.60, with one unconfirmed report of a 2026-12-01 increase to $0.33/$0.71). The keys
  may be on a free tier, in which case actual spend was $0.
- `greedy` latency here is warm (one index shared across all runs); see Phase 1 for cold numbers.
- Repair convergence (Slackline, excluding anchor-conflict runs): greedy 84 runs initially failing ->
  27 cleared after 1 pass, 21 after 2, 36 to the deterministic fallback; greedy_llm 94 -> 32 / 24 / 38.
  The fallback share is high and is the main thing Phase 3 should improve.

### Findings worth stating plainly

- On this benchmark the live LLM Selector did **not** raise utility over the keyless heuristic
  (4.80 vs 5.57); it added ~10.6 s p50 latency and $0.0042/plan.
- The keyless heuristic also misroutes: it ranks price above distance under a budget, sending an SF
  museum-lover in `closed_sfmoma` to Palo Alto and Berkeley (utility 0).
- Utility values are on a 0-10-per-activity scale chosen per scenario; compare systems against each
  other, not against an absolute.

### Hand-validated scenarios

Slackline's anchor pre-check and the independent checker both agree with the expected outcome on
10/10. The expectations come from `eval/validate_raw.py` reading the published GTFS text (csv only, no
shared code with the index): 7 feasible, 3 infeasible (late-night strandings).
`human_checked` is false for all 10: no person has yet compared them with the printed timetables.

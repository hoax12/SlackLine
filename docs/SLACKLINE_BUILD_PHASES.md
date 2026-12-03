# Slackline - Build Phases (for Claude Code)

## Context
Slackline is a Bay Area day planner whose product is proof the plan works. Stack: Python 3.12 / FastAPI / Pydantic v2 backend, Vite + React + TS frontend. Pipeline over one typed state object: Scout -> Selector (LLM, ranks) -> Scheduler (deterministic greedy insertion + local improvement) -> Navigator (legs resolved against a 4.7 MB SQLite index compiled from Caltrain/BART GTFS) -> Auditor (six checks: budget, food_gap, venue_hours, feasibility, last_departure_risk, out_of_area) -> bounded repair loop (max 2) -> anchors-only fallback -> Narrator (LLM, prose).
Layout: `backend/slackline/{core/,schedule/,sources/,events/,llm/,pipeline.py,telemetry.py,api.py}`, `backend/tests/{unit,contract}`, `backend/scenarios/{persona_a,b,c}.json` + `runner.py`, `frontend/src`.
Commands: `cd backend && pytest` (46 tests pass today); `python scenarios/runner.py --db data/schedule_index.sqlite --repeat 1`.

## Ground rules
- Work one phase at a time; stop at each checkpoint and report results before continuing.
- Keep all existing tests green. `core/` and `schedule/index` stay pure (no I/O, no network); `test_purity` must pass.
- Never commit `backend/.env` or any key. Never print key values.
- Never invent numbers. Every metric goes into `docs/RESULTS.md` with the exact command, date, git SHA, and scenario count. If a target is missed, record the real number.
- Do not add: GeoLens merge, LangGraph, extra agents, personalization/embeddings, MCP, OpenTelemetry/Langfuse.
- Commit at the end of each phase.

## Phase 1 - Reliability + speed (do first; must finish tonight)
Verified bugs, found by running the code:
- (a) Phantom train: `navigator.resolve_leg` (`core/navigator.py` ~lines 141-171) emits an "estimated transit" leg after service has ended. persona_b shows "Back at Downtown Berkeley 23:15, 45 min slack" though the last BART leaves 21:28.
- (b) Fallback cannot fix anchor-caused conflicts (persona_b: the hard anchor show ends 22:30, after last BART). The anchors-only plan also always fails food_gap on long days because it drops every meal.
- (c) Narrator (`llm/narrator.py`) always opens "Here is your verified plan"; the fallback line claims "everything shown is provably reachable". `pipeline.py` narrates without checking final findings.
- (d) Latency: 2.6-4 s per offline plan with zero network; ~90% is in `schedule/index.py` transit lookups (`_half_rides`: 1.5 s over 69 calls; `next_journey`, `last_journey`, `departures_between`).

Tasks, in order:
1. **Baseline first.** Record p50/p95 latency per persona (5 repeats) in `docs/RESULTS.md` before changing anything. Save current itineraries for all 3 personas as golden fixtures.
2. **Latency.** Optimize the index hot path: memoize per stop/service_date, precompute stop-pair tables, batch SQL. Golden test: persona a and c itineraries identical before/after. Target under 500 ms offline (a target, not a promise).
3. **Phantom leg.** When no service remains, emit a leg with mode `no_service` (no fake arrival train). Auditor fails it; never present it as transit.
4. **Anchor pre-check.** Before Scout, deterministically check anchors alone: overlaps, travel between anchors, return home after the last anchor vs last departure. If infeasible, skip the repair loop and return status `infeasible` with the specific conflict and options (e.g. "leave the show by 21:05 - breaks the anchor - or rideshare/drive, not modeled").
5. **Fallback.** Anchors + best fitting meal candidates; only then anchors-only.
6. **Status model** in `core/state.py`, three separate fields:
   - `feasibility` = feasible | infeasible | undetermined (feasible = no fail findings at final iteration; undetermined = a hard check could not run for missing data).
   - `data_verification` = complete | partial | estimated (complete = every transit leg verified and every venue's hours known).
   - `outcome` = first_pass | repaired | anchors_only.
   Emit in the `done` event, in telemetry, and as a frontend badge in `PlanView`.
7. **Narrator honesty.** Opening line derived from status. The word "verified" only when feasible AND complete. Delete "provably reachable". Add a deterministic consistency check on model narration: every HH:MM time and venue name must appear in the structured plan, else fall back to the template and log the violation in telemetry.

**Checkpoint:** persona_b returns infeasible with the conflict explained and no phantom leg; new unit tests for each fix; all tests green; `RESULTS.md` shows before/after latency.

## Phase 2 - Evaluation benchmark (weekend)
- Grow to 50 scenarios: interviews, hackathons, conferences, conflicting commitments, late returns, tight budget, closed venues, out-of-area, date outside feed.
- 10 hand-validated against published BART/Caltrain timetables (store expected outcome + source note in the JSON).
- 10 held out in `scenarios/holdout/`, never used while developing.
- Define utility BEFORE scoring: hand-assigned value per optional activity in each scenario file, minus a penalty for negative slack; any broken anchor -> utility 0. Never derive utility from Selector rankings (circular).
- Independent checker `eval/checker.py` that recomputes feasibility from the schedule index without importing `core/auditor.py`.
- Baseline A: LLM-only planner given the same candidates and a leg table, Pydantic structured output, temperature 0, 3 repeats.
- Run the real LLM stages for Slackline too and record tokens/cost (current benchmarks show 0 tokens; LLM stages have never been measured).
- Metrics: hard-constraint violation rate, anchor preservation, utility, repair convergence, p50/p95 latency, cost per plan, narration consistency. Headline three: violation rate, utility, optimality gap (phase 3).
- One command `python -m eval.run --systems llm,greedy` writes `eval/report.md` (tables + command + SHA).

**Checkpoint:** report generated end to end.

## Phase 3 - Algorithmic depth: greedy vs CP-SAT (after Phase 2)
- OR-Tools CP-SAT model of the time-dependent orienteering problem with time windows: optional interval vars per candidate, fixed anchors, 5-min time grid, transit legs precomputed per 15-min departure bucket, budget and meal constraints, objective = maximize utility.
- Use it first as a yardstick for greedy. Time limit ~10 s.
- Report "optimality gap" only when the solver proves OPTIMAL or gives a bound; otherwise report "gap vs best known".
- Add as system C in `eval/run`. Keep greedy as default unless CP-SAT wins on the tradeoff.

**Checkpoint:** `--systems llm,greedy,cpsat` report with gap figures labelled correctly.

## Phase 4 - Production readiness
- Treat scraped event text as untrusted: delimit it in the Selector prompt; Selector output may only reference allowlisted candidate IDs, otherwise reject. Adversarial tests (injected event descriptions) in `tests/adversarial/`.
- Per-request model-call budget, in addition to existing rate limits.
- Weekly GitHub Actions job refreshes GTFS; UI shows the feed date.
- Deploy the existing single Docker image (backend serves the built frontend) to Cloud Run (min instances 0); `render.yaml` stays as the no-card fallback. Set a billing alert; smoke test against prod.

**Checkpoint:** adversarial tests pass; prod smoke test passes; feed date visible in UI.

## Phase 5 - Validation
- Share with Bay Area hackathon attendees; log anonymous usage and feedback.

**Checkpoint:** usage and feedback summary recorded in `docs/RESULTS.md`, real numbers only.

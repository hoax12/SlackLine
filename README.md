# SlackLine

**Constraint-aware AI day planning | Deterministic scheduling · GTFS verification · Bounded repair**

SlackLine is a full-stack AI planning system for the San Francisco Bay Area that treats itinerary feasibility as an engineering problem rather than an LLM generation problem. Models rank activities and explain results; deterministic services schedule activities, resolve transit legs and independently audit constraints.

**Stack:** Python · FastAPI · SQLite · GTFS · Gemini · Groq · React · TypeScript · Vite · Server-Sent Events · pytest

## Architecture

```mermaid
flowchart LR
    U[User request] --> S[Scout: candidate data]
    S --> L[Selector: model or heuristic]
    L --> P[Scheduler: deterministic]
    P --> N[Navigator: GTFS timetable]
    N --> A[Auditor: constraints]
    A --> R[Narrator: checked summary]
    A -->|Bounded repair| P
    A -->|Invalid activity choice| L
    DB[(SQLite GTFS index)] --> N
```

The six stages share a typed state contract. Only Selector and Narrator use models. Scheduling, travel arithmetic and feasibility remain deterministic, with a maximum of two repair iterations and a deterministic fallback. Stage progress is streamed through SSE.

## Benchmark results

The December 3, 2026 evaluation used 40 development scenarios, three repeats per system (360 total runs), and a separate checker that does not import SlackLine's scheduling or auditing logic.

| Metric | Keyless planner | Hybrid LLM planner | LLM-only baseline |
|---|---:|---:|---:|
| Proven hard-constraint violations on feasible scenarios | **0/105** | **0/105** | 27/105 (25.7%) |
| Infeasible scenarios detected | 15/15 | 15/15 | 3/15 |
| Silent failures across 120 runs | 0 | 0 | 39 |
| End-to-end latency p50 | 89 ms | 10.66 s | 1.86 s |
| Mean tokens per plan | 0 | 3,771 | 17,614 |
| Mean scenario utility | 5.57 | 4.80 | 4.72 |

The hybrid planner used provider fallback on some runs. The keyless planner achieved higher measured utility than the hybrid planner in this development set; model usage is not automatically beneficial. The ten-scenario holdout had not been run, and estimate-dependent violations are reported separately.

### Timetable performance optimization

Replaced repeated SQLite joins with memoized agency/date timetable indexes, station-based transfers and reusable ride lookups. In three offline scenarios with five repeats per mode:

| Metric | Before | After |
|---|---:|---:|
| Cold p50 across personas | 18.84–28.14 s | **1.70–2.48 s** |
| Warm p50 across personas | 360–585 ms | **184–236 ms** |

The index optimization alone preserved all six golden outputs byte-for-byte; subsequent correctness changes intentionally changed some outputs and added work. These are local measurements, not hosted service guarantees.

[Full results, methodology and limitations](docs/RESULTS.md) · [Engineering decisions](docs/DECISIONS.md) · [Usage guide](HOW_TO_USE.md)

## What makes it different

* **Hard anchors are inviolable constraints.** The Scheduler plans around
  them and may never move, shorten, or drop them.
* **Per-transition slack in minutes is the headline metric**, with the
  binding constraint named ("last CT departure 23:57", "venue closes 17:00").
* **Every transit leg is either `verified` against the real published GTFS
  schedule or `estimated` — never conflated.** The UI badges both, plus the
  age of the schedule feed and the events dataset. Feasibility and data verification are separate statuses.
* **When the audit fails, a bounded repair loop runs** (two iterations,
  Scheduler-only for temporal findings, Selector re-invoked only when a
  choice is invalidated), with a deterministic fallback to anchors plus meals or anchors alone.
  Findings accumulate across iterations and are never overwritten.

## Running locally with zero keys

A reviewer can clone and run with nothing configured:

```powershell
cd backend
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# offline test suite (network-blocked by contract tests)
.venv\Scripts\python -m pytest

# build the schedule index (keyless fallback: direct agency GTFS URLs)
.venv\Scripts\python -m slackline.schedule.build_gtfs --out data/schedule_index.sqlite --download

# build the dated events artifact (curated seed, fully offline)
.venv\Scripts\python -m slackline.events.build_events --out data/events.json

# offline scenario batch: personas A and B, heuristic ranking, batch record
.venv\Scripts\python -m scenarios.runner --db data/schedule_index.sqlite --repeat 3

# API server
.venv\Scripts\python -m uvicorn slackline.api:app --port 8000
```

Frontend (dev server proxies `/api` to `localhost:8000`):

```powershell
cd frontend
npm install
npm test        # Vitest: fragment share codec
npm run dev     # http://localhost:5173
npm run build   # static build in dist/
```

Then stream a plan:

```bash
curl -N -X POST -H "Content-Type: application/json" \
  -d @scenarios/persona_a_request.json http://localhost:8000/api/plan
```

With no keys at all: Scout serves bundled fixture venues flagged as such,
the Selector degrades to a deterministic heuristic ranking flagged
`heuristic: true`, and the Narrator emits a template summary. The pipeline
still runs end to end and transit legs are still **verified** — the
schedule index needs no key.

### Optional provider keys

Copy `backend/.env` from your own values (never committed):
`TRANSIT_511_API_KEY` (511.org, build-time only), `GEMINI_API_KEY`
(AI Studio), `GROQ_API_KEY` (fallback), `GEOAPIFY_API_KEY` (places).
Plus config: `ALLOWED_ORIGINS`, `SCHEDULE_INDEX_PATH`,
`EVENTS_DATASET_PATH`, `RATE_LIMIT_RPM`, `CACHE_TTL_SECONDS`.

## Verified against reality

The GTFS build pulls only operators CT and BA from 511 (never the regional
feed), compiles a compact SQLite index, and handles the GTFS post-midnight
encoding (`24:40` stays 1480 minutes). Hand-verified against public
schedules on 2026-08-08 and frozen as test assertions:

| journey | weekday (2026-08-12) | Saturday (2026-08-15) |
|---|---|---|
| Last northbound Caltrain, Palo Alto → SF | **23:57** (trip 173, arr 00:48+1d) | **23:58** (trip 665, arr 00:50+1d) |
| Last SF-bound BART, Downtown Berkeley → Embarcadero | **00:17+1d**, Orange → Yellow transfer at 19th St, arr 01:09+1d | same |

Holiday exceptions are tested too: Labor Day 2026-09-07 (a Monday) runs
Caltrain's weekend schedule via `calendar_dates`.

## Operational behavior

The keyless pipeline uses fixture venues, heuristic ranking and template narration. Provider fallback, request rate limiting, telemetry and batch recording are implemented. See [the results report](docs/RESULTS.md) for dated measurements, and [engineering decisions](docs/DECISIONS.md) for the latest repair, narration and feasibility behavior.

## Repository layout

```
backend/
  slackline/
    core/        DETERMINISTIC: state contract, constants, scheduler,
                 navigator, auditor, repair. Zero network, zero keys —
                 enforced by a socket-ban contract test.
    schedule/    build_gtfs.py (offline build), index.py (pure loader)
    events/      build_events.py (offline build), dataset.py (pure loader)
    sources/     places.py (Geoapify), weather.py (Open-Meteo)
    llm/         providers.py (Gemini→Groq), selector.py, narrator.py
    pipeline.py  orchestration, repair wiring, SSE event emission
    telemetry.py per-request + batch records
    cache.py     in-process TTL cache
    api.py       FastAPI: SSE endpoint, warmup, rate limiting, CORS
  tests/         unit/, contract/, fixtures/ — fully offline
  scenarios/     runner.py + persona JSONs
frontend/        Vite + React + TS static build
docs/DECISIONS.md  every non-obvious choice, three lines each
```

## Honest limitations

* Events are a dated curated artifact (no viable free events API exists in
  2026); the UI shows dataset age, and every entry carries a source URL and
  fetch timestamp.
* Cross-agency transfers (BART↔Caltrain) are out of scope for v1; journeys
  are direct or one same-agency transfer.
* Weather is a context string for the prompts, never a feasibility input.
* v1 plans exactly one day.
* Cold starts still pay first-touch timetable construction costs. See the December benchmark above; warm measurements are not representative of cold requests.

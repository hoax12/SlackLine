# Slackline

Bay Area day planner whose product is proof the plan works, not the itinerary. Hard anchors (user commitments) are inviolable. Per-transition slack in minutes is the headline metric. Every transit leg is labelled verified (matched against published Caltrain/BART GTFS) or estimated, never conflated.

Build status and results live elsewhere: see `docs/SLACKLINE_BUILD_PHASES.md` and `docs/RESULTS.md`. Do not duplicate them here.

## Architecture

- Backend: Python 3.12, FastAPI, Pydantic v2, sse-starlette, in `backend/`.
- Frontend: Vite + React 18 + TypeScript, in `frontend/`.
- One Docker image: a Node stage builds the frontend; a Python stage builds the GTFS index and events dataset at build time and serves the built frontend from `/app/static`.
- Endpoints: `GET /api/health`, `GET /api/warmup`, `POST /api/plan` (SSE stream).

### Pipeline

`backend/slackline/pipeline.py` runs over one typed, frozen state object (`core/state.py`):

1. Scout (`sources/places.py`, events dataset, optional weather)
2. Selector (`llm/selector.py`, ranks only)
3. Scheduler (`core/scheduler.py`, greedy insertion + local improvement)
4. Navigator (`core/navigator.py`, legs against the SQLite schedule index)
5. Auditor (`core/auditor.py`, six named checks: budget, food_gap, venue_hours, feasibility, last_departure_risk, out_of_area)
6. Bounded repair loop (`core/repair.py`, max `REPAIR_MAX_ITERATIONS = 2`; typed constraints: ban_candidate, must_depart_by, max_total_cost, require_meal_window)
7. Deterministic fallback
8. Narrator (`llm/narrator.py`, describes only)

SSE event types: `stage_started`, `stage_completed`, `finding`, `repair_iteration`, `narration_delta`, `done`.

### Data

- `schedule/build_gtfs.py` compiles CT + BA GTFS zips into `data/schedule_index.sqlite`; `schedule/index.py` is the read-only loader.
- `events/build_events.py` produces `data/events.json`, a dated artifact. Every entry has a source URL and fetch time.
- Raw zips and the built index are gitignored. Tests use `tests/fixtures/schedule_index_fixture.sqlite`.

### LLM providers

- Live only in `llm/providers.py`: Gemini primary, Groq fallback.
- With no keys, the Selector uses a deterministic heuristic and the Narrator a template. The whole system must run keyless.

## Non-negotiable rules

- LLMs only rank and describe. Never let a model compute times, durations, costs, or feasibility. All arithmetic is deterministic code.
- `core/` and `schedule/index.py` are pure: no network, no file writes, no imports from `sources/` or `llm/`. Data comes in as arguments. `tests/contract/test_purity.py` enforces this; keep it passing.
- Determinism: identical input gives identical output. Tie-breaks: Selector rank, then earliest feasible start, then candidate ID.
- Absent data is absent. Missing venue hours or prices produce a warning and a disclosure, never a guess and never a fail.
- Never call a plan "verified" unless the audit actually passed and the data supports it.
- No phantom legs: if no transit service exists, say so.
- All thresholds and buffers live in `core/constants.py`. Every non-obvious choice gets a 3-line entry (choice / alternative / why) in `docs/DECISIONS.md`.
- Call the stages "two model stages and four deterministic services", not "agents".
- Do not add frameworks or agents without a measured reason. No LangGraph, MCP, extra agents, embeddings/personalization, or tracing platforms unless the user asks.

## Commands

Backend (run from `backend/`):

```
pip install -r requirements.txt
pytest                      # unit + contract, fully offline
python scenarios/runner.py --db data/schedule_index.sqlite --repeat 5   # persona batch, writes var/batch/
python -m slackline.schedule.build_gtfs --out data/schedule_index.sqlite --download
python -m slackline.events.build_events --out data/events.json
uvicorn slackline.api:app --reload --port 8080
```

Frontend (run from `frontend/`):

```
npm install
npm run dev      # port 5173
npm test         # vitest
npm run build
```

Docker:

```
docker build -t slackline .
docker run -p 8080:8080 slackline
```

The user develops on Windows. Use cross-platform Python paths and don't assume bash-only tooling in scripts.

## Testing

- Every bug fix gets a regression test. Every new audit check or constraint gets a unit test.
- Tests run offline with fixtures. Never hit the network or require keys in tests.
- Run the full pytest suite before every commit; it must be green.

## Secrets

- `backend/.env` holds real keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `GEOAPIFY_API_KEY`). Never commit, print, log, or copy it.
- There is no committed env template yet. If one is needed, create `backend/.env.example` with every key present and every value empty.
- Other env vars: `ALLOWED_ORIGINS`, `SCHEDULE_INDEX_PATH`, `EVENTS_DATASET_PATH`, `RATE_LIMIT_RPM`, `CACHE_TTL_SECONDS`.

## Metrics honesty

- Never invent, estimate, or round up a metric.
- Every reported number goes into `docs/RESULTS.md` with the exact command, date, git SHA, and scenario count.
- If a target is missed, record the real number.
- The user will put these numbers on a resume and defend them in interviews.

## Workflow

- Follow `docs/SLACKLINE_BUILD_PHASES.md` one phase at a time. Stop at each checkpoint and report before continuing.
- Measure before optimizing. Keep a golden-output test when refactoring for speed.
- Commit per phase with a clear message. Keep changes minimal and focused; don't refactor unrelated code.
- Ignore `Geolens/` (a stray Python venv, not project code) and `debug_*.py` scratch scripts.

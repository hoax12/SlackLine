# DECISIONS

Every non-obvious choice: what was chosen, the alternative, and why.
Constants live in `backend/slackline/core/constants.py`; this file is their
rationale mirror. Format: three lines per decision, roughly.

## Naming and framing

**"Two model stages and four deterministic services", never "agents".**
Alternative: call everything an agent, as the fashion goes.
The thesis is that verification must not be probabilistic; calling the
verifier an agent implies model involvement exactly where there is none.

## Architecture

**Precompiled GTFS SQLite index, queried offline at request time.**
Alternative: live 511/agency API calls per request.
Build-time compilation makes the Navigator zero-network, deterministic, and
offline-testable — strictly stronger than live checks. "Verified" means
verified against the official published schedule of a stated age, and the
UI shows the feed date.

**CT (Caltrain) and BA (BART) only, never the regional RG feed.**
Alternative: the consolidated RG feed covering every Bay Area operator.
RG bloats the image and slows index load; cold start is the tightest budget
in the project, and CT+BA cover both personas.

**Events are a dated precompiled artifact, no live API, no runtime scraping.**
Alternative: request-time scraping of public pages (previous plan) or paid
APIs. Meetup is Pro-gated, Eventbrite killed public search in 2019, and
runtime scraping is slow, blockable, and legally grey inside a 20-second
budget. Every entry carries a source URL + fetch timestamp; the UI shows
dataset age. Mirrors the GTFS design exactly.

**Repair does not always re-run the Selector.**
Alternative: full re-rank every iteration.
Most findings (negative slack, last-departure risk) are purely temporal;
re-ranking burns tokens to solve nothing. Scheduler-only repair for
temporal/ordering constraints; the Selector is re-invoked only when a
finding invalidates a choice (closed venue, budget overrun).

**Bounded repair: two iterations, then a deterministic degrade-to-anchors floor.**
Alternative: iterate until clean, or let the model "try harder".
An honest fallback beats a fourth guess (since Phase 1: anchors plus meals,
then anchors only, with a status that says whether even that passes). Findings
accumulate across iterations and are never overwritten — repair convergence
is the strongest number this project produces and overwriting would make it
unmeasurable.

**Typed repair constraints (`ban_candidate`, `must_depart_by`,
`max_total_cost`, `require_meal_window`), no English parsing anywhere.**
Alternative: natural-language feedback loops between stages.
Typed objects are consumed natively by the Scheduler and rendered into the
Selector prompt as data; there is no parser to get wrong.

**Boundary rule with CI teeth: `core/` and `schedule/index` import nothing
from `sources/` or `llm/`, do no I/O, take all data as arguments.**
Enforced by `tests/contract/test_purity.py`, which imports core with sockets
monkeypatched to raise. Proves Scheduler/Auditor/Navigator run keyless and
offline, always.

## Stack

**Python 3.12 + FastAPI + Pydantic v2 frozen models.** Alternative:
TypeScript end to end. Frozen models give the typed state contract and
stage-ownership enforcement directly; state evolves only via `model_copy`.

**SSE via sse-starlette, not WebSockets.** Unidirectional is all this
needs, survives proxies and scale-to-zero better, and demos with `curl -N`.

**Plain REST via httpx for Gemini and Groq, no vendor SDKs.** Keeps the
image slim and the cold start short; both APIs are a single POST.

**Gemini Flash primary, Groq (Llama) automatic fallback, one interface.**
Both card-free with permanent free tiers, so a reviewer reproduces for $0.
Fallback engagement is recorded and was verified live (invalid Gemini key →
Groq answered, `fallback_engaged=True`).

**Gemini `thinkingBudget: 0` for both stages.** The 2.5 models spend
10-20 s "thinking" by default; ranking with one-line reasons and constrained
rewriting need none of it. Measured: Selector 19.2 s → 6.6 s, Narrator
9.8 s → 1.7 s.

**In-process TTL cache and in-process token-bucket rate limiting only.**
Alternative: Redis et al. Non-negotiable in the plan: one process, zero
infra dependencies, portfolio-scale traffic.

**Share URLs are zlib-deflated base64url JSON in the URL fragment.**
Fragments are never sent to the server, so shared plans cost zero backend
state and leak nothing into logs.

## Section-5 constants

**Transit boarding buffer: 10 min; walking arrival buffer at venues: 5 min.**
Covers finding the platform plus schedule jitter; venues forgive more than
train doors do.

**Food gap: fail > 6 h, warn > 4.5 h, inside 11:00-21:00 only.**
Outside the eating window a gap is sleep or ambition, not a planning error.

**Scheduler tie-breaking: Selector rank asc, then earliest feasible start,
then candidate ID.** The final stable key guarantees the
identical-input-identical-output test passes.

**Last-departure risk: fail if after the last service, warn within 20 min.**
20 minutes is one missed connection or one long goodbye.

**Estimates: walking 4.8 km/h over haversine × 1.3 detour factor; per-mode
transit speeds + flat wait. Always flagged `estimated`.** Verified and
estimated are never conflated — that distinction is the product.

**Day boundaries default 09:00-22:30, stretched to contain every anchor
with 30 min margin.** Anchors are inviolable; the window bends, not them.

**Budget = known venue prices + flat $15 transit allowance. Absent prices
excluded and disclosed, never guessed.** Absent is absent.

**Missing venue hours: warn "hours unverified", never fail.** OSM hours
coverage is incomplete; punishing missing data would teach sources to lie.

**Out of area: nine-county bounding box, outside is a soft warning.**
Best effort beats refusal; the warning keeps the claim honest.

**Cache keys: (stage, sha256 of canonical JSON inputs); transit legs
bucketed to 15-min departures** so repair iterations hit cache.

**Scout pool 20-40 candidates.** Fewer starves the Selector; more burns
tokens and scheduling time for options nobody reaches.

**GTFS validity horizon: dates outside any agency's calendar degrade to
estimates with an explicit notice.** A stale artifact is visible, never
silent.

**v1 is strictly single-day.** Persona B is scoped to the Saturday; the
last-BART-home constraint — the whole point — survives intact.

## Schedule index internals

**GTFS post-midnight times (24:xx) are stored as minutes > 1440, never
normalized.** Naive parsing concludes the last train is much earlier than
it is, which breaks the signature demo in the most embarrassing direction.
Frozen tests assert the 24:xx values survive end to end.

**`calendar_dates` overrides `calendar`.** Tested against Labor Day
2026-09-07, a Monday that runs Caltrain's weekend schedule (trip 665,
23:58) rather than the weekday 173 at 23:57.

**One-transfer same-agency journeys in the index (e.g. Orange line +
Yellow line at 19th St Oakland).** Single-seat rides understate late
service: after ~21:00 BART runs 3-line service and the last SF-bound
journey from Downtown Berkeley is Orange 00:17 → transfer → Yellow 00:56 →
Embarcadero 01:09. Cross-agency transfers are out of scope for v1.

**Aggressive pure memoization inside `ScheduleIndex`** (departure lists,
half-ride tables, per-intermediate bisect tables). The Scheduler probes
thousands of insertion positions per plan; measured effect 29.4 s → 3.4 s
per offline plan, warm scenario runs ~250 ms.

**Hand-verified frozen assertions** (checked against caltrain.com tables
and the official BART Aug 10, 2026 timetable PDFs on 2026-08-08):
* Caltrain weekday: trip 173 departs Palo Alto 23:57, arrives SF 00:48 (+1d)
* Caltrain Saturday: trip 665 departs Palo Alto 23:58, arrives SF 00:50 (+1d)
* BART weekday & Saturday: last SF-bound from Downtown Berkeley departs
  00:17 (+1d), transfers at 19th St Oakland to the 00:56 Yellow, arrives
  Embarcadero 01:09 (+1d)

## Rejected outright

* **SerpAPI** — 100 searches/month ≈ 3/day; one curious visitor exhausts it.
* **BART Legacy real-time API** — demo garnish; GTFS covers the requirement.
* **Foursquare / Yelp Fusion** — free tier too tight / paid-only (both
  unverified claims from the earlier plan; both rejected anyway).
* **Next.js** — SSR machinery unusable on a static host; Vite static build.
* **Playwright** — one Vitest suite for the URL codec is the only frontend
  logic that can corrupt data.

## Phase 1: reliability and honesty

**In-memory timetable per (agency, service date) instead of per-query SQL self-joins.**
Alternative: add SQLite indexes or precompute stop-pair tables at build time.
The feed is ~60k stop_times; one scan per agency per date is ~0.1 s and turns
every later lookup into dict/list walks. No build-format change, golden
outputs identical. `Departure` became a NamedTuple: ~270k are built per cold
plan and frozen-dataclass construction was the next hotspot.

**Transfers are keyed by station (agency + stop name), not stop_id.**
Alternative: keep stop_id keys, or add parent_station to the index build.
BART publishes one stop_id per platform, so cross-platform transfers (the
late-night Yellow->Orange at MacArthur) were invisible and the index claimed
service ended at 21:28. Names are unique per agency in CT+BA; the 10-min
transfer buffer covers the platform change. Rebuilding with parent_station
would be cleaner if a future feed reuses names.

**Navigator queries each destination station separately and picks earliest door arrival.**
Alternative: let the index minimize arrival over all nearby stops at once.
The index minimizes stop arrival; a 2-min-earlier arrival at a station a
30-min walk away beat the station next door (persona B home at 00:13, -13
slack, instead of 23:44, +16).

**`no_service` leg mode with provenance `none`; arrive_min = depart_min.**
Alternative: keep an "estimated transit" leg after service ends, or fall back
to a multi-hour walk. An estimate after the last train is a phantom ride.
`no_service` carries the last departure; the Auditor fails it under
last_departure_risk (once; feasibility skips it) and the UI never shows an
arrival time for it.

**Anchor pre-check reuses Scheduler + Auditor on anchors alone, keeping only feasibility / last_departure_risk fails, excluding the origin leg.**
Alternative: a separate conflict solver. Reuse means one definition of
"reachable". food_gap/budget on an anchors-only day are not anchor conflicts.
The origin -> first-anchor leg is excluded because the layout leaves home only
30 min before the first anchor; a "conflict" there may only mean "leave earlier".
Options: latest workable departure by binary search (monotone in departure
time) and "rideshare/drive, not modeled".

**Fallback: anchors + meals (up to FALLBACK_MEAL_PASSES = 3 gap re-targets), then anchors only.**
Alternative: anchors only (old), or another full repair pass. Anchors-only
long days always fail food_gap. Two meals cover the 10h window against the 6h
threshold; the third pass is headroom; the loop stops early when no new gap
appears. Outcome `anchors_with_meals` was added to the doc's three outcomes.

**Meal-window pass may move a placed meal and start it later (centred) — but only when earliest placement doesn't already split the gap.**
Alternative: always centre, or never wait. The layout starts venues at
arrival, so a meal could only land at a gap's edge, never splitting it
(persona B: one affordable meal, gap never closed). Always centring cost
persona A fixture 30 min of tightest slack for nothing, so earliest wins when
both resulting gaps are under FOOD_GAP_FAIL_MIN.

**Three status fields (feasibility / data_verification / outcome), "verified" only when feasible AND complete.**
Alternative: one verified flag. A plan can pass every check on estimated
legs, or have perfect data and still fail. undetermined = no fail but a hard
check lacked data (unknown hours, or unpriced venues under a budget);
estimated transit legs lower data_verification, not feasibility.

**Narrator: model text is buffered and checked before display (times, unplanned venue names, "verified").**
Alternative: stream model tokens directly. A violation cannot be un-streamed,
so the check runs first; on violation the template is shown and the
violation is recorded in telemetry. Venue check is the negative form (no
candidate outside the plan named) because free prose can't be parsed for names.
Leg counts say "match the published timetables" so "verified" is reserved for
the plan-level claim.

## Phase 2: evaluation benchmark

**Utility = hand-assigned value per optional activity (0-10, in each scenario file) minus 0.1 per minute of negative slack; 0 if any anchor is broken or an invented venue appears.**
Alternative: derive value from Selector rankings, or count stops. Rankings
would make the metric circular; stop counts reward packing. Values were
committed (1989891) before any scoring code existed. A visit earns its value
only if it lasts the venue's listed duration and sits inside known hours. An
unreachable transition counts as 120 min late (stranding must cost something
bounded so utility stays comparable).

**Independent checker shares data, not logic.**
Alternative: score with core/auditor.py. An instrument that shares code with
the system can't catch that system's bugs. eval/checker.py imports nothing
from slackline (test-enforced); the schedule index object is passed in.
Its buffers are smaller than Slackline's (2-min boarding, 3-min transfer):
it checks physical feasibility, not Slackline's comfort margins.

**Where CT/BA serve a corridor, the timetable is authoritative; estimates only elsewhere.**
Alternative: always allow a Muni/rideshare estimate. Then no plan could ever
be proven stranded. Violations that depend on an estimate are reported
separately from proven ones.

**Hard vs soft: food gap is soft in the checker.**
Alternative: count food_gap as hard. It is a comfort rule Slackline chose,
not a physical or user-stated constraint; scoring other systems on it would
grade them by Slackline's own preferences. Hard = anchors, travel (incl.
stranding/overlap), venue hours, day bounds, budget, invented venues.

**Scenarios split by the checker into feasible vs infeasible-by-construction.**
Alternative: one violation rate over everything. When the anchors alone are
infeasible, every honest plan "violates"; the right behaviour is to say so.
Violation rate and utility are reported on feasible scenarios; infeasible
ones report detection rate and silent failures (claims success, checker
proves a violation).

**Hand-validated means raw-GTFS validated, human_checked=false.**
Alternative: claim "hand-validated against published timetables". The 10
expectations come from eval/validate_raw.py reading the published GTFS text
with csv only (no shared code with the index). No person has yet compared
them with the agencies' printed timetables; the flag says so.

**LLM baseline gets a 12:00 leg table plus last departures, same candidates, temperature 0, schema-constrained output, 3 repeats, disk cache.**
Alternative: give it the full timetable (too large) or nothing (unfair). The
table states its departure time and each transit pair's last departure, so
stranding is avoidable from the prompt alone. The model also returns its own
feasible/issue verdict so detection can be scored.

**Cost is list price per plan from served model and tokens.**
Gemini reroutes gemini-2.5-flash to gemini-3.5-flash-lite (response
modelVersion), so prices key on the served model. Thinking tokens count as
output. Free-tier calls cost nothing; the report states list price, not spend.

**Gemini thinking is disabled per model family: thinkingLevel "minimal" on 3.x, thinkingBudget 0 on 2.x.**
Alternative: send no thinkingConfig (default thinking adds seconds per call) or
one setting for all models. gemini-3.5-flash-lite requested by name returns HTTP
400 for thinkingBudget; the 2.5-flash alias accepted it, which hid the bug.

**Provider usage and served model reset at the start of every call.**
Alternative: let callers clear them. A failed narration inherited the previous
call's tokens and model, so template fallbacks were counted as model narration
and billed; one reset in the provider fixes every caller.

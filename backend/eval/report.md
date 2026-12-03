# Slackline benchmark report

- Command (from `backend/`): `python -m eval.run --systems greedy,greedy_llm,llm --repeat 3`
- Date: 2026-12-03
- Git SHA: 9defbc9
- Scenarios: 40 (closed_venue 4, conference 5, conflict 5, hackathon 5, interview 5, late_return 5, out_of_area 3, outside_feed 1, persona 3, tight_budget 4), repeats per system: see runs
- Candidates: bundled fixture venues (+ per-scenario overrides) for every system
- Checker: eval/checker.py (independent; imports nothing from slackline)

Definitions (fixed before scoring, see eval/checker.py):
- *feasible scenario*: the independent checker finds the anchors alone feasible (35 of 40). Violation rate and utility are computed on these only.
- *violation rate*: runs with at least one proven hard-constraint violation (timetable/hours/anchor/budget/day bounds); estimate-dependent ones are listed separately.
- *detected infeasible*: on infeasible scenarios, the share of runs where the system said so (Slackline status infeasible; LLM `feasible=false`).
- *silent failure*: the system claims success but the checker proves a violation.
- *optimality gap*: n/a until Phase 3 (CP-SAT).

## Headline

| system | runs | violation rate (feasible) | utility mean (feasible) | optimality gap |
|---|---|---|---|---|
| greedy | 120 | 0.0% | 5.57 | n/a (Phase 3) |
| greedy_llm | 120 | 0.0% | 4.8 | n/a (Phase 3) |
| llm | 120 | 25.7% | 4.72 | n/a (Phase 3) |

## All metrics

| metric | greedy | greedy_llm | llm |
|---|---|---|---|
| errors (harness/provider) | 0 | 0 | 0 |
| runs on feasible scenarios | 105 | 105 | 105 |
| runs on infeasible scenarios | 15 | 15 | 15 |
| hard-constraint violation rate (feasible) | 0.0% | 0.0% | 25.7% |
| estimate-dependent violation rate (feasible) | 2.9% | 2.9% | 2.9% |
| anchor preservation (all) | 95.0% | 95.0% | 94.2% |
| utility mean (feasible) | 5.57 | 4.8 | 4.72 |
| detected infeasible | 100.0% | 100.0% | 20.0% |
| silent failures (count) | 0 | 0 | 39 |
| latency p50 ms | 89.3 | 10662.4 | 1859.0 |
| latency p95 ms | 1098.1 | 18408.3 | 5890.8 |
| tokens per plan (mean) | 0.0 | 3770.6 | 17613.5 |
| cost per plan USD (list price) | 0.0 | 0.004184 | 0.005519 |
| narration consistency (model narration shown / attempted) | - | 99.2% | - |
| live Selector fell back to heuristic (runs) | - | 3 | - |
| live Narrator fell back to template (runs) | - | 0 | - |
| invalid LLM output (count) | - | - | 0 |
| served models | - | gemini-3.5-flash-lite, openai/gpt-oss-120b | gemini-3.5-flash-lite |

Proven violation types on feasible scenarios:

- greedy: none
- greedy_llm: none
- llm: {'budget': 18, 'travel': 4, 'venue_closed': 16, 'anchor_broken': 1}

Repair convergence (greedy, excluding anchor-conflict runs): {'initially_failing': 84, 'cleared_after_1_pass': 27, 'cleared_after_2_passes': 21, 'fell_to_deterministic_fallback': 36}

Repair convergence (greedy_llm, excluding anchor-conflict runs): {'initially_failing': 94, 'cleared_after_1_pass': 32, 'cleared_after_2_passes': 24, 'fell_to_deterministic_fallback': 38}

## Hand-validated scenarios (expected outcome from raw GTFS)

Slackline anchor pre-check agrees on 10/10; independent checker agrees on 10/10. `human_checked` is false for all: the expectations come from the published GTFS text, not yet compared by a person with the printed timetables.

| scenario | expected anchors feasible | Slackline | checker |
|---|---|---|---|
| conf_sj_convention | True | True | True |
| hack_oakland_ends_0130 | False | False | False |
| hack_sf_late_to_berkeley | True | True | True |
| hack_stanford_from_sf | True | True | True |
| late_fox_oakland_to_sf | True | True | True |
| late_mission_to_berkeley_0100 | False | False | False |
| late_oracle_to_fremont | True | True | True |
| late_pa_to_sf_0030 | False | False | False |
| persona_a | True | True | True |
| persona_b | True | True | True |

## Per scenario (mean utility / runs with proven violation)

| scenario | anchors feasible | greedy | greedy_llm | llm |
|---|---|---|---|---|
| budget_berkeley_35 | True | 8.0 / 0/3 | 5.3 / 0/3 | 12.7 / 3/3 |
| budget_pa_lunch_15 | True | 14.0 / 0/3 | 14.0 / 0/3 | 8.0 / 0/3 |
| budget_sf_museums_45 | True | 3.0 / 0/3 | 0.0 / 0/3 | 10.4 / 3/3 |
| budget_transit_only | True | 0.0 / 0/3 | 0.0 / 0/3 | 5.0 / 1/3 |
| closed_all_museums_parks_day | True | 19.0 / 0/3 | 12.7 / 0/3 | 2.3 / 3/3 |
| closed_food_except_taqueria | True | 6.0 / 0/3 | 14.7 / 0/3 | 18.0 / 2/3 |
| closed_museums_morning_only | True | 16.0 / 0/3 | 15.7 / 0/3 | 7.0 / 2/3 |
| closed_sfmoma | True | 0.0 / 0/3 | 3.7 / 0/3 | 11.0 / 1/3 |
| conf_berkeley_campus | True | 0.0 / 0/3 | 0.0 / 0/3 | 1.7 / 3/3 |
| conf_moscone_two_sessions | True | 10.0 / 0/3 | 10.0 / 0/3 | 0.0 / 0/3 |
| conf_sf_reception_to_pa | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| conf_sfo_hotel_morning | True | 6.0 / 0/3 | 5.3 / 0/3 | 2.3 / 0/3 |
| conf_sj_convention | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| conflict_back_to_back_ok | True | 0.0 / 0/3 | 2.0 / 0/3 | 13.6 / 1/3 |
| conflict_overlap | False | 0.0 / 3/3 | 0.0 / 3/3 | 0.0 / 3/3 |
| conflict_sj_to_berkeley | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| conflict_three_cities | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| conflict_too_far | False | 0.0 / 3/3 | 0.0 / 3/3 | 0.0 / 3/3 |
| hack_berkeley_from_sj | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 1/3 |
| hack_demo_day_sf | True | 0.0 / 0/3 | 0.0 / 0/3 | 15.0 / 3/3 |
| hack_oakland_ends_0130 | False | -12.0 / 3/3 | -12.0 / 3/3 | -12.0 / 3/3 |
| hack_sf_late_to_berkeley | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| hack_stanford_from_sf | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| int_google_mv | True | 13.0 / 0/3 | 1.7 / 0/3 | 1.7 / 0/3 |
| int_menlo_from_sf | True | 5.0 / 0/3 | 5.3 / 0/3 | 0.0 / 0/3 |
| int_oakland_late | True | 7.0 / 0/3 | 4.7 / 0/3 | 7.2 / 1/3 |
| int_sf_from_berkeley | True | 0.0 / 0/3 | 6.0 / 0/3 | 11.7 / 2/3 |
| int_two_rounds_sj | True | 3.0 / 0/3 | 3.0 / 0/3 | 2.0 / 0/3 |
| late_fox_oakland_to_sf | True | 6.0 / 0/3 | 0.0 / 0/3 | 3.3 / 0/3 |
| late_mission_to_berkeley_0100 | False | -12.0 / 3/3 | -12.0 / 3/3 | -10.0 / 3/3 |
| late_oracle_to_fremont | True | 5.0 / 0/3 | 5.0 / 0/3 | 1.7 / 0/3 |
| late_pa_to_sf_0030 | False | -12.0 / 3/3 | -12.0 / 3/3 | -12.0 / 3/3 |
| late_show_sf_to_pa_weekday | True | 5.0 / 0/3 | 5.0 / 0/3 | 0.0 / 0/3 |
| ooa_monterey_anchor | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| ooa_tahoe_origin | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| ooa_yosemite_anchor | True | 0.0 / 0/3 | 0.0 / 0/3 | 0.0 / 0/3 |
| outside_feed_feb2027 | True | 17.0 / 0/3 | 8.0 / 0/3 | 5.0 / 0/3 |
| persona_a | True | 25.0 / 0/3 | 17.7 / 0/3 | 11.7 / 1/3 |
| persona_b | True | 5.0 / 0/3 | 5.0 / 0/3 | 7.0 / 0/3 |
| persona_c | True | 22.0 / 0/3 | 23.3 / 0/3 | 7.0 / 0/3 |

## Prices used

- gemini-3.5-flash-lite: $0.3/1M input, $2.5/1M output (https://ai.google.dev/gemini-api/docs/pricing)
- gemini-2.5-flash: $0.3/1M input, $2.5/1M output (https://ai.google.dev/gemini-api/docs/pricing)
- openai/gpt-oss-120b: $0.15/1M input, $0.6/1M output (https://groq.com/blog/day-zero-support-for-openai-open-models (later $0.15/$0.60 per aggregators; one report of $0.33/$0.71 from 2026-12-01 unconfirmed))

"""Benchmark runner: one command, one report.

    python -m eval.run --systems llm,greedy            # dev set (scenarios/bench)
    python -m eval.run --systems greedy,greedy_llm,llm --repeat 3

Systems:
* greedy      Slackline, keyless: heuristic Selector, template Narrator.
* greedy_llm  Slackline with the live Selector and Narrator (keys from backend/.env).
* llm         Baseline A: LLM-only planner (eval/baseline_llm.py).

Every plan is scored by the independent checker (eval/checker.py). Candidates
are always the bundled fixture venues (plus per-scenario overrides), never
live Geoapify, so every system sees the same pool. The holdout set
(scenarios/holdout) runs only with --set holdout and must not be used while
developing.

Writes eval/report.md (tables + command + git SHA + date + scenario count)
and the per-run records to var/eval/runs_<stamp>.jsonl.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import time
from typing import Optional

from eval import baseline_llm
from eval.stats import paired_bootstrap
from eval.checker import Checker, candidates_table, stops_from_itinerary
from slackline.core import precheck
from slackline.core.state import OpenWindow, PlanRequest
from slackline.pipeline import Pipeline
from slackline.schedule.index import ScheduleIndex
from slackline.sources import places
from slackline.telemetry import batch_record, percentile

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETS = {
    "bench": os.path.join(BACKEND, "scenarios", "bench"),
    "holdout": os.path.join(BACKEND, "scenarios", "holdout"),
}

# USD per 1M tokens (input, output), standard paid tier, retrieved 2026-12-03.
# Free-tier calls are not billed; this is list price per plan, not spend.
DISPLAY = {
    "greedy": "Slackline keyless (heuristic Selector, template Narrator)",
    "greedy_llm": "Slackline live LLM (Gemini primary, Groq fallback)",
    "llm": "LLM-only baseline (Gemini primary, Groq fallback)",
}

PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50, "https://ai.google.dev/gemini-api/docs/pricing"),
    "gemini-2.5-flash": (0.30, 2.50, "https://ai.google.dev/gemini-api/docs/pricing"),
    "openai/gpt-oss-120b": (0.15, 0.60, "https://groq.com/blog/day-zero-support-for-openai-open-models (later $0.15/$0.60 per aggregators; one report of $0.33/$0.71 from 2026-12-01 unconfirmed)"),
}


def load_scenarios(which: str, only: Optional[set]) -> list[dict]:
    out = []
    for path in sorted(glob.glob(os.path.join(SETS[which], "*.json"))):
        with open(path, encoding="utf-8") as fh:
            sc = json.load(fh)
        if only is None or sc["id"] in only:
            out.append(sc)
    return out


def candidate_source(sc: dict):
    overrides = sc.get("venue_overrides", {})

    def source(request):
        cands, _ = places.fetch_candidates(request, api_key="")
        out = []
        for c in cands:
            if c.id in overrides:
                o = overrides[c.id]["open"]
                c = c.model_copy(update={"open_windows": None if o is None else tuple(
                    OpenWindow(start_min=a, end_min=b) for a, b in o)})
            out.append(c)
        return tuple(out), ("benchmark: bundled fixture venues",)

    return source


def cost_usd(tokens_in: int, tokens_out: int, model: Optional[str]) -> Optional[float]:
    if not (tokens_in or tokens_out):
        return 0.0
    price = PRICES.get(model or "")
    if price is None:
        return None
    return (tokens_in * price[0] + tokens_out * price[1]) / 1e6


def _wait_split(calls: list[dict], backoff_ms: float = 0.0) -> dict:
    """Time lost to rate limiting (HTTP 429 attempts + backoff sleeps) vs
    other failed attempts, from the provider's per-attempt call log."""
    return {
        "calls": calls,
        "rate_limit_ms": sum(c["ms"] for c in calls if c["status"] == "429") + backoff_ms,
        "rate_limit_hits": sum(c["status"] == "429" for c in calls),
        "failed_other_ms": sum(c["ms"] for c in calls if c["status"] not in ("ok", "429")),
    }


def run_slackline(sc, request, index, provider, checker) -> dict:
    log_start = len(provider.call_log) if provider is not None else 0
    t0 = time.perf_counter()
    done = list(Pipeline(
        index=index, provider=provider, telemetry_dir=os.path.join(BACKEND, "var", "eval", "telemetry"),
        candidate_source=candidate_source(sc),
    ).run(request, request_id=sc["id"]))[-1]
    wall = (time.perf_counter() - t0) * 1000
    state, tel = done["state"], done["telemetry"]
    verdict = checker.check(sc, candidates_table(state["candidates"]), stops_from_itinerary(state["itinerary"]))
    models = tel.get("models", {})
    cost, tin, tout = 0.0, 0, 0
    for s in tel["stages"]:
        tin += s["tokens_in"]
        tout += s["tokens_out"]
        c = cost_usd(s["tokens_in"], s["tokens_out"], models.get(s["stage"]))
        cost = None if (cost is None or c is None) else cost + c
    return {
        "latency_ms": wall, "tokens_in": tin, "tokens_out": tout, "cost_usd": cost,
        "models": sorted({m for m in models.values() if m}),
        "verdict": verdict, "status": state["status"],
        "claims_ok": state["status"]["feasibility"] != "infeasible",
        "anchor_conflict": any(f.get("options") for f in state["findings"]),
        "telemetry": tel,
        "narration_attempted": provider is not None,
        # Live stages that silently fell back (quota, network): these runs are
        # not really greedy_llm and are counted in the report.
        "selector_fallback": provider is not None and bool(state["selector"] and state["selector"]["heuristic"]),
        "narrator_fallback": provider is not None and not tel.get("narration_violations") and not any(
            s["stage"] == "narrator" and s["tokens_out"] for s in tel["stages"]),
        "narration_violations": tel.get("narration_violations", []),
        **_wait_split(provider.call_log[log_start:] if provider is not None else []),
        "error": None,
    }


def run_llm(sc, request, index, provider, checker, repeat) -> dict:
    cands, _ = candidate_source(sc)(request)
    rec = baseline_llm.plan(request, cands, index, provider, repeat)
    if rec.get("stops") is None:
        return {"error": rec["error"], "verdict": None}
    verdict = checker.check(sc, candidates_table(cands), rec["stops"])
    return {
        "latency_ms": rec.get("table_ms", 0) + rec.get("call_ms", 0),
        "tokens_in": rec.get("tokens_in", 0), "tokens_out": rec.get("tokens_out", 0),
        "cost_usd": cost_usd(rec.get("tokens_in", 0), rec.get("tokens_out", 0), rec.get("model")),
        "models": [rec["model"]] if rec.get("model") else [],
        "verdict": verdict, "status": None,
        "claims_ok": rec.get("feasible_claim") is not False,
        "invalid_output": rec.get("error"), "cached": rec.get("cached"),
        **_wait_split(rec.get("calls", []), rec.get("backoff_ms", 0.0)),
        "error": None,
    }


def scenario_facts(sc, request, index, checker) -> dict:
    """Ground truth that does not depend on any planner: are the anchors alone
    feasible, per the independent checker and per the raw-GTFS expectation?"""
    anchors_only = [{"ref": a.id, "start_min": a.start_min, "end_min": a.end_min}
                    for a in sorted(request.anchors, key=lambda a: a.start_min)]
    v = checker.check({**sc, "utility": {}}, {}, anchors_only)
    checker_ok = not any(x["type"] in ("travel", "day_bounds", "anchor_broken")
                         for x in v["violations"] if not x["estimate_dependent"])
    _, conflicts = precheck.check_anchors(request, index)
    return {
        "anchors_feasible_checker": checker_ok,
        "anchors_feasible_slackline": not conflicts,
        "expected": sc.get("expected", {}).get("anchors_feasible"),
    }


def git_sha() -> str:
    try:
        sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=BACKEND, text=True).strip()
        dirty = subprocess.check_output(["git", "status", "--porcelain", "--", "."], cwd=BACKEND, text=True).strip()
        return sha + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------------------

def summarize(runs: list[dict], facts: dict[str, dict]) -> dict:
    ok = [r for r in runs if r["error"] is None]
    feas = [r for r in ok if facts[r["scenario"]]["anchors_feasible_checker"]]
    infeas = [r for r in ok if not facts[r["scenario"]]["anchors_feasible_checker"]]
    lat = [r["latency_ms"] for r in ok]
    costs = [r["cost_usd"] for r in ok if r["cost_usd"] is not None]
    pct = lambda n, d: (round(100.0 * n / d, 1) if d else None)
    out = {
        "runs": len(runs), "errors": len(runs) - len(ok),
        "feasible_runs": len(feas), "infeasible_runs": len(infeas),
        "violation_rate_feasible": pct(sum(r["verdict"]["hard_violation"] for r in feas), len(feas)),
        "estimate_violation_rate_feasible": pct(
            sum(r["verdict"]["any_violation"] and not r["verdict"]["hard_violation"] for r in feas), len(feas)),
        "anchor_preservation": pct(sum(r["verdict"]["anchors_preserved"] for r in ok), len(ok)),
        "utility_mean_feasible": round(sum(r["verdict"]["utility"] for r in feas) / len(feas), 2) if feas else None,
        "detected_infeasible": pct(sum(not r["claims_ok"] for r in infeas), len(infeas)),
        "silent_failures": sum(r["claims_ok"] and r["verdict"]["hard_violation"] for r in ok),
        "n_scenarios": len({r["scenario"] for r in ok}),
        "n_feasible_scenarios": len({r["scenario"] for r in feas}),
        "n_infeasible_scenarios": len({r["scenario"] for r in infeas}),
        "latency_p50_ms": round(percentile(lat, 50), 1) if lat else None,
        "latency_p95_ms": round(percentile(lat, 95), 1) if lat else None,
        "tokens_mean": round(sum(r["tokens_in"] + r["tokens_out"] for r in ok) / len(ok), 1) if ok else None,
        "cost_mean_usd": round(sum(costs) / len(costs), 6) if costs else None,
        "cost_priced_runs": len(costs),
        "models": sorted({m for r in ok for m in r.get("models", [])}),
        "violation_types": {},
    }
    for r in feas:
        for v in r["verdict"]["violations"]:
            if not v["estimate_dependent"]:
                out["violation_types"][v["type"]] = out["violation_types"].get(v["type"], 0) + 1
    if any("rate_limit_ms" in r for r in ok) and any(r.get("calls") for r in ok):
        rl = [r.get("rate_limit_ms", 0.0) for r in ok]
        net = [r["latency_ms"] - r.get("rate_limit_ms", 0.0) for r in ok]
        out["rate_limit_wait_p50_ms"] = round(percentile(rl, 50), 1)
        out["latency_p50_excl_rate_limit_ms"] = round(percentile(net, 50), 1)
        out["rate_limit_share_of_total_time"] = round(100.0 * sum(rl) / sum(lat), 1) if sum(lat) else None
        out["runs_with_429"] = sum(r.get("rate_limit_hits", 0) > 0 for r in ok)
        out["http_429_attempts"] = sum(r.get("rate_limit_hits", 0) for r in ok)
        out["failed_other_attempts"] = sum(
            1 for r in ok for c in r.get("calls", []) if c["status"] not in ("ok", "429"))
        out["failed_other_ms_total"] = round(sum(r.get("failed_other_ms", 0.0) for r in ok), 1)
        out["failed_other_statuses"] = sorted({c["status"] for r in ok for c in r.get("calls", [])
                                               if c["status"] not in ("ok", "429")})
    tels = [r["telemetry"] for r in ok if r.get("telemetry") and not r.get("anchor_conflict")]
    if tels:
        out["repair_convergence"] = batch_record(tels)["repair_convergence"]
    narr = [r for r in ok if r.get("narration_attempted") and not r.get("narrator_fallback")]
    if narr:
        out["narration_consistent"] = pct(sum(not r["narration_violations"] for r in narr), len(narr))
    if any(r.get("narration_attempted") for r in ok):
        out["selector_fallbacks"] = sum(bool(r.get("selector_fallback")) for r in ok)
        out["narrator_fallbacks"] = sum(bool(r.get("narrator_fallback")) for r in ok)
    llm_runs = [r for r in ok if "invalid_output" in r]
    if llm_runs:
        out["invalid_output"] = sum(bool(r["invalid_output"]) for r in llm_runs)
        out["cached_runs"] = sum(bool(r.get("cached")) for r in llm_runs)
    return out


def bootstrap(runs, facts, systems) -> tuple[dict, dict, list]:
    """Paired bootstrap over feasible scenarios: per-scenario mean utility
    and per-scenario violation share (mean over that scenario's repeats)."""
    feasible = sorted(k for k, f in facts.items() if f["anchors_feasible_checker"])
    util, viol = {}, {}
    for s in systems:
        util[s], viol[s] = {}, {}
        for sid in feasible:
            rs = [r for r in runs if r["system"] == s and r["scenario"] == sid and r["error"] is None]
            if rs:
                util[s][sid] = sum(r["verdict"]["utility"] for r in rs) / len(rs)
                viol[s][sid] = sum(r["verdict"]["hard_violation"] for r in rs) / len(rs)
    pairs = [(a, b) for i, a in enumerate(systems) for b in systems[i + 1:]]
    return paired_bootstrap(util, pairs), paired_bootstrap(viol, pairs), pairs


def write_report(path, args_line, sha, scenarios, systems, summaries, facts, runs) -> None:
    today = dt.date.today().isoformat()
    n_sc = len(facts)
    n_feas = sum(f["anchors_feasible_checker"] for f in facts.values())
    reps = sorted({r["repeat"] for r in runs})
    rep_n = len(reps)
    name = lambda s: DISPLAY.get(s, s)
    D_ALL = f"{n_sc} scenarios x {rep_n} repeats = {n_sc * rep_n} runs"
    D_FEAS = f"{n_feas} feasible scenarios x {rep_n} = {n_feas * rep_n} runs"
    D_INF = f"{n_sc - n_feas} infeasible scenarios x {rep_n} = {(n_sc - n_feas) * rep_n} runs"
    lines = [
        "# Slackline benchmark report", "",
        f"- Command (from `backend/`): `{args_line}`",
        f"- Date: {today}", f"- Git SHA: {sha}",
        f"- Scenarios: {n_sc} dev ({args_set(scenarios)}); {rep_n} repeats per system; "
        f"{n_sc * rep_n} runs per system",
        "- Candidates: bundled fixture venues (+ per-scenario overrides) for every system",
        "- Checker: eval/checker.py (independent; imports nothing from slackline)",
        "",
        "Denominators. Every scenario runs once per repeat for every system, so per system:",
        f"- all runs: {D_ALL}",
        f"- feasible runs: {D_FEAS} (the independent checker finds the anchors alone feasible)",
        f"- infeasible runs: {D_INF} (anchors alone already violate a hard constraint)",
        "Violation rate and utility use feasible runs only, because on an infeasible scenario every plan "
        "that keeps the anchors violates by construction; infeasible runs are scored on detection instead.",
        "",
        "Definitions (fixed before scoring, see eval/checker.py):",
        "- *violation rate*: share of runs with at least one proven hard-constraint violation "
        "(timetable/hours/anchor/budget/day bounds/invented venue); estimate-dependent ones listed separately.",
        "- *detected infeasible*: share of infeasible runs where the system said so "
        "(Slackline status infeasible; LLM `feasible=false`).",
        "- *silent failure*: the system claims success but the checker proves a violation.",
        "- *optimality gap*: n/a until Phase 3 (CP-SAT).", "",
        "Systems:",
    ] + [f"- `{s}` = {name(s)}" for s in systems] + ["", "## Headline", ""]
    (u_sys, u_diff), (v_sys, v_diff), pairs = bootstrap(runs, facts, systems)
    lines += [
        f"95% CIs: paired bootstrap over the {n_feas} feasible scenarios (resampling unit = scenario, "
        "10,000 draws, seed 0, percentile interval). Point values are means of per-scenario means, "
        "which equal the run-level means because every scenario has the same number of repeats.", "",
        f"| system | violation rate ({D_FEAS}) | 95% CI | utility mean ({D_FEAS}) | 95% CI | optimality gap |",
        "|---|---|---|---|---|---|",
    ]
    for s in systems:
        m = summaries[s]
        v, u = v_sys[s], u_sys[s]
        lines.append(
            f"| {name(s)} | {fmt(m['violation_rate_feasible'], '%')} | [{100 * v[1]:.1f}%, {100 * v[2]:.1f}%] | "
            f"{fmt(m['utility_mean_feasible'])} | [{u[1]:.2f}, {u[2]:.2f}] | n/a (Phase 3) |")
    lines += ["", "Paired differences (row system minus column system), 95% CI:", "",
              "| pair | utility difference | 95% CI | violation-rate difference | 95% CI |",
              "|---|---|---|---|---|"]
    for a, b in pairs:
        ud, vd = u_diff[(a, b)], v_diff[(a, b)]
        lines.append(f"| `{a}` - `{b}` | {ud[0]:+.2f} | [{ud[1]:+.2f}, {ud[2]:+.2f}] | "
                     f"{100 * vd[0]:+.1f} pp | [{100 * vd[1]:+.1f}, {100 * vd[2]:+.1f}] pp |")
    lines += ["", "A bootstrap interval collapses to [0, 0] when a system has zero violations on every "
              f"scenario; for that case the rule-of-three one-sided 95% upper bound over {n_feas} "
              f"scenarios is {min(100.0, 300 / n_feas):.1f}%.", ""]
    lines += ["## All metrics", "",
              "| metric | denominator | " + " | ".join(f"`{s}`" for s in systems) + " |",
              "|---|---|" + "---|" * len(systems)]
    keys = [
        ("errors (harness/provider)", "errors", "", D_ALL),
        ("hard-constraint violation rate", "violation_rate_feasible", "%", D_FEAS),
        ("estimate-dependent violation rate", "estimate_violation_rate_feasible", "%", D_FEAS),
        ("anchor preservation", "anchor_preservation", "%", D_ALL),
        ("utility mean", "utility_mean_feasible", "", D_FEAS),
        ("detected infeasible", "detected_infeasible", "%", D_INF),
        ("silent failures (count)", "silent_failures", "", D_ALL),
        ("latency p50 ms", "latency_p50_ms", "", D_ALL), ("latency p95 ms", "latency_p95_ms", "", D_ALL),
        ("rate-limit wait p50 ms (429 attempts + backoff)", "rate_limit_wait_p50_ms", "", D_ALL),
        ("latency p50 ms excluding rate-limit wait", "latency_p50_excl_rate_limit_ms", "", D_ALL),
        ("rate-limit wait, share of total wall time", "rate_limit_share_of_total_time", "%", D_ALL),
        ("runs with >= 1 HTTP 429", "runs_with_429", "", D_ALL),
        ("HTTP 429 attempts", "http_429_attempts", "", D_ALL),
        ("other failed attempts (count)", "failed_other_attempts", "", D_ALL),
        ("other failed attempts, total ms", "failed_other_ms_total", "", D_ALL),
        ("tokens per plan (mean)", "tokens_mean", "", D_ALL),
        ("cost per plan USD (list price)", "cost_mean_usd", "", D_ALL),
        ("narration consistency (model narration shown / attempted)", "narration_consistent", "%",
         "runs where model narration returned text"),
        ("live Selector fell back to heuristic (runs)", "selector_fallbacks", "", D_ALL),
        ("live Narrator fell back to template (runs)", "narrator_fallbacks", "", D_ALL),
        ("invalid LLM output (count)", "invalid_output", "", D_ALL),
    ]
    for label, k, unit, denom in keys:
        lines.append(f"| {label} | {denom} | " + " | ".join(fmt(summaries[s].get(k), unit) for s in systems) + " |")
    lines.append("| served models | - | " + " | ".join(", ".join(summaries[s]["models"]) or "-" for s in systems) + " |")
    lines.append("| other failed attempt statuses | - | " + " | ".join(
        ", ".join(summaries[s].get("failed_other_statuses", [])) or "-" for s in systems) + " |")
    lines += ["", f"Proven violation types ({D_FEAS}; counts of violations, a run can have several):", ""]
    for s in systems:
        lines.append(f"- `{s}`: {summaries[s]['violation_types'] or 'none'}")
    for s in systems:
        rc = summaries[s].get("repair_convergence")
        if rc:
            conflict = sum(1 for r in runs if r["system"] == s and r.get("anchor_conflict"))
            lines += ["", f"Repair convergence (`{s}`; {n_sc * rep_n - conflict} runs = all runs minus "
                      f"{conflict} anchor-conflict runs that skip repair): {rc}"]
    hv = {k: f for k, f in facts.items() if f["expected"] is not None}
    if hv:
        agree_s = sum(f["anchors_feasible_slackline"] == f["expected"] for f in hv.values())
        agree_c = sum(f["anchors_feasible_checker"] == f["expected"] for f in hv.values())
        lines += ["", f"## Hand-validated scenarios ({len(hv)} scenarios; one verdict each, no repeats)", "",
                  f"Slackline anchor pre-check agrees on {agree_s}/{len(hv)}; independent checker agrees "
                  f"on {agree_c}/{len(hv)}. `human_checked` is false for all: the expectations come from "
                  "the published GTFS text, not yet compared by a person with the printed timetables.", "",
                  "| scenario | expected anchors feasible | Slackline | checker |", "|---|---|---|---|"]
        for k, f in sorted(hv.items()):
            lines.append(f"| {k} | {f['expected']} | {f['anchors_feasible_slackline']} | {f['anchors_feasible_checker']} |")
    lines += ["", f"## Per scenario (mean utility over {rep_n} repeats / runs with proven violation)", "",
              "| scenario | anchors feasible | " + " | ".join(f"`{s}`" for s in systems) + " |",
              "|---|---|" + "---|" * len(systems)]
    for sid in sorted(facts):
        cells = []
        for s in systems:
            rs = [r for r in runs if r["system"] == s and r["scenario"] == sid and r["error"] is None]
            if not rs:
                cells.append("-")
                continue
            u = sum(r["verdict"]["utility"] for r in rs) / len(rs)
            cells.append(f"{u:.1f} / {sum(r['verdict']['hard_violation'] for r in rs)}/{len(rs)}")
        lines.append(f"| {sid} | {facts[sid]['anchors_feasible_checker']} | " + " | ".join(cells) + " |")
    lines += ["", "## Prices used", ""]
    for model, (pin, pout, src) in PRICES.items():
        lines.append(f"- {model}: ${pin}/1M input, ${pout}/1M output ({src})")
    errs = [r for r in runs if r["error"]]
    if errs:
        lines += ["", "## Errors", ""] + [f"- {r['system']} {r['scenario']}#{r['repeat']}: {r['error']}" for r in errs[:30]]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def args_set(scenarios) -> str:
    cats: dict[str, int] = {}
    for s in scenarios:
        cats[s["category"]] = cats.get(s["category"], 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(cats.items()))


def fmt(v, unit="") -> str:
    if v is None:
        return "-"
    if isinstance(v, float) and unit == "" and v < 0.01 and v != 0:
        return f"{v:.6f}"
    return f"{v}{unit}" if unit else f"{v}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--systems", default="llm,greedy")
    ap.add_argument("--set", choices=sorted(SETS), default="bench")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--only", default="", help="comma-separated scenario ids")
    ap.add_argument("--db", default=os.path.join(BACKEND, "data", "schedule_index.sqlite"))
    ap.add_argument("--out", default=os.path.join(BACKEND, "eval", "report.md"))
    args = ap.parse_args(argv)
    systems = [s.strip() for s in args.systems.split(",") if s.strip()]
    unknown = set(systems) - {"greedy", "greedy_llm", "llm"}
    if unknown:
        ap.error(f"unknown systems {sorted(unknown)} (cpsat arrives in Phase 3)")

    provider = None
    if {"llm", "greedy_llm"} & set(systems):
        from dotenv import load_dotenv
        from slackline.llm import providers

        load_dotenv(os.path.join(BACKEND, ".env"))
        provider = providers.from_env()
        if provider is None:
            ap.error("llm systems need GEMINI_API_KEY or GROQ_API_KEY in backend/.env")

    index = ScheduleIndex(args.db) if os.path.exists(args.db) else None
    checker = Checker(index)
    scenarios = load_scenarios(args.set, set(args.only.split(",")) if args.only else None)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    os.makedirs(os.path.join(BACKEND, "var", "eval"), exist_ok=True)
    runs_path = os.path.join(BACKEND, "var", "eval", f"runs_{stamp}.jsonl")
    runs: list[dict] = []
    facts: dict[str, dict] = {}
    with open(runs_path, "w", encoding="utf-8") as log:
        for sc in scenarios:
            request = PlanRequest.model_validate(sc["request"])
            facts[sc["id"]] = scenario_facts(sc, request, index, checker)
            for system in systems:
                for rep in range(args.repeat):
                    try:
                        if system == "llm":
                            r = run_llm(sc, request, index, provider, checker, rep)
                        else:
                            r = run_slackline(sc, request, index, provider if system == "greedy_llm" else None, checker)
                    except Exception as exc:  # a harness bug must not hide as a result
                        r = {"error": f"{type(exc).__name__}: {exc}", "verdict": None}
                    r.update(system=system, scenario=sc["id"], category=sc["category"], repeat=rep)
                    runs.append(r)
                    slim = {k: v for k, v in r.items() if k != "telemetry"}
                    log.write(json.dumps(slim, default=str) + "\n")
                    v = r.get("verdict") or {}
                    print(f"{sc['id']:<34} {system:<10} #{rep} "
                          + (f"ERROR {r['error'][:80]}" if r["error"] else
                             f"viol={v.get('hard_violation')} util={v.get('utility')} "
                             f"{r.get('latency_ms', 0):.0f}ms"), flush=True)
    summaries = {s: summarize([r for r in runs if r["system"] == s], facts) for s in systems}
    args_line = "python -m eval.run " + " ".join(argv if argv is not None else sys.argv[1:])
    write_report(args.out, args_line, git_sha(), scenarios, systems, summaries, facts, runs)
    print(json.dumps(summaries, indent=1, default=str))
    print(f"report -> {args.out}\nruns -> {runs_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

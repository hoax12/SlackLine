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


def run_slackline(sc, request, index, provider, checker) -> dict:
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


def write_report(path, args_line, sha, scenarios, systems, summaries, facts, runs) -> None:
    today = dt.date.today().isoformat()
    lines = [
        "# Slackline benchmark report", "",
        f"- Command (from `backend/`): `{args_line}`",
        f"- Date: {today}", f"- Git SHA: {sha}",
        f"- Scenarios: {len(scenarios)} ({args_set(scenarios)}), repeats per system: see runs",
        "- Candidates: bundled fixture venues (+ per-scenario overrides) for every system",
        "- Checker: eval/checker.py (independent; imports nothing from slackline)",
        "",
        "Definitions (fixed before scoring, see eval/checker.py):",
        "- *feasible scenario*: the independent checker finds the anchors alone feasible "
        f"({sum(f['anchors_feasible_checker'] for f in facts.values())} of {len(facts)}). "
        "Violation rate and utility are computed on these only.",
        "- *violation rate*: runs with at least one proven hard-constraint violation "
        "(timetable/hours/anchor/budget/day bounds); estimate-dependent ones are listed separately.",
        "- *detected infeasible*: on infeasible scenarios, the share of runs where the system "
        "said so (Slackline status infeasible; LLM `feasible=false`).",
        "- *silent failure*: the system claims success but the checker proves a violation.",
        "- *optimality gap*: n/a until Phase 3 (CP-SAT).", "",
        "## Headline", "",
        "| system | runs | violation rate (feasible) | utility mean (feasible) | optimality gap |",
        "|---|---|---|---|---|",
    ]
    for s in systems:
        m = summaries[s]
        lines.append(f"| {s} | {m['runs']} | {fmt(m['violation_rate_feasible'], '%')} | "
                     f"{fmt(m['utility_mean_feasible'])} | n/a (Phase 3) |")
    lines += ["", "## All metrics", "",
              "| metric | " + " | ".join(systems) + " |", "|---|" + "---|" * len(systems)]
    keys = [
        ("errors (harness/provider)", "errors", ""), ("runs on feasible scenarios", "feasible_runs", ""),
        ("runs on infeasible scenarios", "infeasible_runs", ""),
        ("hard-constraint violation rate (feasible)", "violation_rate_feasible", "%"),
        ("estimate-dependent violation rate (feasible)", "estimate_violation_rate_feasible", "%"),
        ("anchor preservation (all)", "anchor_preservation", "%"),
        ("utility mean (feasible)", "utility_mean_feasible", ""),
        ("detected infeasible", "detected_infeasible", "%"),
        ("silent failures (count)", "silent_failures", ""),
        ("latency p50 ms", "latency_p50_ms", ""), ("latency p95 ms", "latency_p95_ms", ""),
        ("tokens per plan (mean)", "tokens_mean", ""), ("cost per plan USD (list price)", "cost_mean_usd", ""),
        ("narration consistency (model narration shown / attempted)", "narration_consistent", "%"),
        ("live Selector fell back to heuristic (runs)", "selector_fallbacks", ""),
        ("live Narrator fell back to template (runs)", "narrator_fallbacks", ""), ("invalid LLM output (count)", "invalid_output", ""),
    ]
    for label, k, unit in keys:
        lines.append(f"| {label} | " + " | ".join(fmt(summaries[s].get(k), unit) for s in systems) + " |")
    lines.append("| served models | " + " | ".join(", ".join(summaries[s]["models"]) or "-" for s in systems) + " |")
    lines += ["", "Proven violation types on feasible scenarios:", ""]
    for s in systems:
        lines.append(f"- {s}: {summaries[s]['violation_types'] or 'none'}")
    for s in systems:
        rc = summaries[s].get("repair_convergence")
        if rc:
            lines += ["", f"Repair convergence ({s}, excluding anchor-conflict runs): {rc}"]
    hv = {k: f for k, f in facts.items() if f["expected"] is not None}
    if hv:
        agree_s = sum(f["anchors_feasible_slackline"] == f["expected"] for f in hv.values())
        agree_c = sum(f["anchors_feasible_checker"] == f["expected"] for f in hv.values())
        lines += ["", "## Hand-validated scenarios (expected outcome from raw GTFS)", "",
                  f"Slackline anchor pre-check agrees on {agree_s}/{len(hv)}; independent checker agrees "
                  f"on {agree_c}/{len(hv)}. `human_checked` is false for all: the expectations come from "
                  "the published GTFS text, not yet compared by a person with the printed timetables.", "",
                  "| scenario | expected anchors feasible | Slackline | checker |", "|---|---|---|---|"]
        for k, f in sorted(hv.items()):
            lines.append(f"| {k} | {f['expected']} | {f['anchors_feasible_slackline']} | {f['anchors_feasible_checker']} |")
    lines += ["", "## Per scenario (mean utility / runs with proven violation)", "",
              "| scenario | anchors feasible | " + " | ".join(systems) + " |", "|---|---|" + "---|" * len(systems)]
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

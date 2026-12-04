"""Audit: how much do the hand-assigned utility values overlap with the
keyless heuristic Selector's ranking keys? If they overlap, the benchmark
favours the heuristic by construction.

Heuristic sort key (llm/selector.py heuristic_rank): (1) category in the
request's interests, (2) price bucket of $20 (only under a budget repair
constraint), (3) distance from the origin, (4) candidate id.

    python -m eval.utility_audit          # dev set; prints markdown
"""

from __future__ import annotations

import glob
import json
import os
import statistics

from slackline.core import navigator
from slackline.core.state import LatLng, MaxTotalCost, PlanRequest
from slackline.llm import selector
from slackline.sources import places

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scenarios", "bench")


def main() -> int:
    rows = []
    for path in sorted(glob.glob(os.path.join(BENCH, "*.json"))):
        sc = json.load(open(path, encoding="utf-8"))
        req = PlanRequest.model_validate(sc["request"])
        cands, _ = places.fetch_candidates(req, api_key="")
        util = sc["utility"]
        values = [float(util.get(c.id, 0)) for c in cands]
        plain = {r.candidate_id: r.rank for r in selector.heuristic_rank(req, cands).rankings}
        cons = (MaxTotalCost(amount_usd=req.budget_usd),) if req.budget_usd is not None else ()
        budget = {r.candidate_id: r.rank for r in selector.heuristic_rank(req, cands, cons).rankings}
        # Spearman: higher value should mean better (lower) rank, so negate rank.
        rho = statistics.correlation([-plain[c.id] for c in cands], values, method="ranked")
        rho_b = statistics.correlation([-budget[c.id] for c in cands], values, method="ranked")
        valued = [c for c in cands if util.get(c.id, 0) > 0]
        mass = sum(util.values())
        interest_mass = sum(util[c.id] for c in valued if c.category in req.interests)
        places_of_day = [req.origin] + [a.location for a in req.anchors]
        near = lambda c: min(navigator.haversine_km(p, c.location) for p in places_of_day) <= 15
        near_origin = lambda c: navigator.haversine_km(req.origin, c.location) <= 15
        near_mass = sum(util[c.id] for c in valued if near(c))
        top5 = sorted(cands, key=lambda c: plain[c.id])[:5]
        rows.append({
            "id": sc["id"], "rho": rho, "rho_budget": rho_b,
            "interest_share": interest_mass / mass if mass else 0,
            "near_share": near_mass / mass if mass else 0,
            "near_origin_share": sum(util[c.id] for c in valued if near_origin(c)) / mass if mass else 0,
            "top5_valued": sum(util.get(c.id, 0) > 0 for c in top5),
            "price_corr": (
                statistics.correlation([c.price_usd or 0 for c in valued], [util[c.id] for c in valued], method="ranked")
                if len(valued) > 2 and len({c.price_usd or 0 for c in valued}) > 1 else None
            ),
        })
    med = lambda k: statistics.median(r[k] for r in rows if r[k] is not None)
    print(f"Scenarios: {len(rows)}")
    print(f"Spearman(heuristic rank, utility), no budget key: median {med('rho'):.2f}, "
          f"min {min(r['rho'] for r in rows):.2f}, max {max(r['rho'] for r in rows):.2f}")
    print(f"Spearman with budget key: median {med('rho_budget'):.2f}")
    print(f"Utility mass on interest-matching venues: median {med('interest_share'):.0%}")
    print(f"Utility mass within 15 km of origin or an anchor: median {med('near_share'):.0%}; "
          f"of origin only: median {med('near_origin_share'):.0%}")
    print(f"Heuristic top-5 venues that carry utility > 0: median {med('top5_valued')}/5")
    print(f"Spearman(price, utility) among valued venues: median {med('price_corr'):.2f}")
    print("\n| scenario | rho | rho (budget key) | interest share | near share | top-5 valued |")
    print("|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['id']} | {r['rho']:.2f} | {r['rho_budget']:.2f} | {r['interest_share']:.0%} | "
              f"{r['near_share']:.0%} | {r['top5_valued']}/5 |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

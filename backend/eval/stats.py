"""Paired bootstrap confidence intervals over scenarios. Stdlib only.

The resampling unit is the scenario, not the run: repeats of one scenario
are not independent (keyless Slackline is deterministic, so its 3 repeats
are identical). Each bootstrap sample draws scenarios with replacement and
uses the same draw for every system, so differences are paired.
"""

from __future__ import annotations

import random


def paired_bootstrap(
    per_scenario: dict[str, dict[str, float]],
    pairs: list[tuple[str, str]],
    b: int = 10_000,
    seed: int = 0,
) -> tuple[dict, dict]:
    """per_scenario[system][scenario_id] = value. Returns ({system: (mean,
    lo, hi)}, {(a, b): (mean a-b, lo, hi)}) with 95% percentile intervals."""
    systems = list(per_scenario)
    ids = sorted(set.intersection(*(set(v) for v in per_scenario.values())))
    n = len(ids)
    rng = random.Random(seed)
    draws = {s: [] for s in systems}
    diffs = {p: [] for p in pairs}
    for _ in range(b):
        sample = [ids[rng.randrange(n)] for _ in range(n)]
        means = {s: sum(per_scenario[s][i] for i in sample) / n for s in systems}
        for s in systems:
            draws[s].append(means[s])
        for a, c in pairs:
            diffs[(a, c)].append(means[a] - means[c])

    def ci(values: list[float], point: float) -> tuple[float, float, float]:
        v = sorted(values)
        return (point, v[int(0.025 * len(v))], v[min(len(v) - 1, int(0.975 * len(v)))])

    point = {s: sum(per_scenario[s][i] for i in ids) / n for s in systems}
    return (
        {s: ci(draws[s], point[s]) for s in systems},
        {(a, c): ci(diffs[(a, c)], point[a] - point[c]) for a, c in pairs},
    )


if __name__ == "__main__":
    # Self-check: identical systems give a zero-width difference; a constant
    # shift gives exactly that shift.
    base = {f"s{i}": float(i % 5) for i in range(40)}
    sys_, diff = paired_bootstrap(
        {"a": base, "b": dict(base), "c": {k: v + 2 for k, v in base.items()}},
        [("a", "b"), ("c", "a")], b=2000,
    )
    assert diff[("a", "b")] == (0.0, 0.0, 0.0)
    assert all(abs(x - 2.0) < 1e-9 for x in diff[("c", "a")])
    lo, hi = sys_["a"][1], sys_["a"][2]
    assert lo < sys_["a"][0] < hi
    print("ok", sys_["a"])

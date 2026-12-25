"""Statistics that make a number defensible: bootstrap CIs and paired comparisons."""

from __future__ import annotations

import random


def bootstrap_ci(values: list[float], n_boot: int = 2000, alpha: float = 0.05, seed: int = 7) -> tuple[float, float]:
    if not values:
        return (0.0, 0.0)
    rnd = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(n_boot):
        means.append(sum(values[rnd.randrange(n)] for _ in range(n)) / n)
    means.sort()
    lo = means[int((alpha / 2) * n_boot)]
    hi = means[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return (lo, hi)


def paired_bootstrap(a: list[float], b: list[float], n_boot: int = 2000, seed: int = 7) -> dict:
    """CI of the mean difference b - a, resampling *the same* items."""
    if len(a) != len(b):
        raise ValueError("paired comparison needs equal-length vectors")
    diffs = [y - x for x, y in zip(a, b)]
    rnd = random.Random(seed)
    n = len(diffs)
    boots = sorted(sum(diffs[rnd.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    lo = boots[int(0.025 * n_boot)]
    hi = boots[int(0.975 * n_boot) - 1]
    mean = sum(diffs) / n
    return {"mean_diff": mean, "ci_low": lo, "ci_high": hi,
            "significant": lo > 0 or hi < 0, "n": n}


def bootstrap_mean(values: list[float], seed: int = 7) -> dict:
    lo, hi = bootstrap_ci(values, seed=seed)
    mean = sum(values) / len(values) if values else 0.0
    return {"mean": mean, "ci_low": lo, "ci_high": hi, "n": len(values)}


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]

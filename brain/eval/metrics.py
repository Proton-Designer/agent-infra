"""Ranking metrics and the paired comparison of two search configs. Pure functions."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence

K = 8
RESAMPLES = 10_000
SEED = 217


def _top(ranked: Sequence[str], k: int) -> list[str]:
    return list(dict.fromkeys(ranked))[:k]  # a note returned twice counts once


def ndcg_at_k(ranked: Sequence[str], grades: Mapping[str, float], k: int = K) -> float:
    """DCG = sum of grade / log2(rank + 1) over the top k (rank from 1), divided by the DCG of the best possible order."""

    def dcg(gains: Sequence[float]) -> float:
        return sum(g / math.log2(i + 2) for i, g in enumerate(gains))

    ideal = dcg(sorted((g for g in grades.values() if g > 0), reverse=True)[:k])
    if ideal == 0:
        raise ValueError("no relevant ids")
    return dcg([grades.get(d, 0.0) for d in _top(ranked, k)]) / ideal


def recall_at_k(ranked: Sequence[str], grades: Mapping[str, float], k: int = K) -> float:
    relevant = {d for d, g in grades.items() if g > 0}
    if not relevant:
        raise ValueError("no relevant ids")
    return len(relevant & set(_top(ranked, k))) / len(relevant)


def estimate_tokens(text: str) -> int:
    """About 4 characters per token: good enough to compare two configs, not a billing figure."""
    return math.ceil(len(text) / 4)


def paired_bootstrap(
    a: Sequence[float], b: Sequence[float], *, resamples: int = RESAMPLES, seed: int = SEED
) -> dict[str, float]:
    """Mean of (b - a) over the same questions, with a 95% percentile interval from resampling QUESTIONS (pairs stay together)."""
    if len(a) != len(b) or not a:
        raise ValueError("need the same, non-empty set of questions for both configs")
    diffs = [y - x for x, y in zip(a, b, strict=True)]
    n = len(diffs)
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(resamples))
    return {
        "mean_diff": sum(diffs) / n,
        "ci95_low": means[int(0.025 * (resamples - 1))],
        "ci95_high": means[math.ceil(0.975 * (resamples - 1))],
    }

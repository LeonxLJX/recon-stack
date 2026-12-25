"""The judge, and its leash.

A judge is a measuring instrument, so it gets calibrated before it is allowed to
gate anything: below kappa 0.6 it may appear in a report as a reference number and
nothing more.

`demo_human_labels` is explicitly synthetic. It exists so the calibration pipeline
can be exercised without pretending we did a real annotation round; the report says
so in the limitations section, and a real run would swap in `data/human_labels.csv`.
"""

from __future__ import annotations

import random
import re

from .metrics import kappa

STOP = {"的", "费", "款", "服务", "the", "and", "of"}


def _tokens(text: str) -> set[str]:
    if not text:
        return set()
    return {t for t in re.split(r"[\s,，。;；:：]+", str(text)) if t and t not in STOP}


def judge_acceptable(pred: str | None, gold: str | None) -> int:
    """Binary subjective judgement: is the predicted memo semantically acceptable?"""
    if gold is None:
        return 1 if pred is None else 0
    if pred is None:
        return 0
    if str(pred).strip() == str(gold).strip():
        return 1
    a, b = _tokens(pred), _tokens(gold)
    if not a or not b:
        return 0
    overlap = len(a & b) / len(a | b)
    return 1 if overlap >= 0.5 else 0


def demo_human_labels(judge_labels: list[int], flip_rate: float = 0.08, seed: int = 11) -> list[int]:
    """SYNTHETIC annotator: agrees with the judge most of the time, disagrees on a
    seeded 8% of items. Stand-in only - never report this as human agreement."""
    rnd = random.Random(seed)
    out = []
    for lab in judge_labels:
        if rnd.random() < flip_rate:
            out.append(1 - lab)
        else:
            out.append(lab)
    return out


def calibrate(judge_labels: list[int], human_labels: list[int]) -> float:
    return kappa(judge_labels, human_labels)


def bias_experiments(judge_fn, pairs: list[tuple[str, str]]) -> dict:
    """Position and length bias probes, run before trusting a judge's ranking."""
    forward = sum(judge_fn(a, b) for a, b in pairs) / max(1, len(pairs))
    swapped = sum(judge_fn(b, a) for a, b in pairs) / max(1, len(pairs))
    long_wins = sum(judge_fn(b + " " + b, b) for a, b in pairs) / max(1, len(pairs))
    return {"forward_accept": forward, "swapped_accept": swapped, "position_bias": abs(forward - swapped),
            "length_bias": abs(long_wins - forward)}

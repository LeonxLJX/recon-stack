"""Scoring with an explicit口径字典 (metric dictionary).

Every number here defines its numerator and denominator in code, once. If a metric
cannot state its denominator, it does not belong in a report - including failures
in the denominator, which is how "we only score what parsed" quietly inflates
results.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from .dataset import FIELDS

EXACT, PARTIAL, WRONG, MISS, SPURIOUS, GOLDEN_ABSENT = "exact", "partial", "wrong", "miss", "spurious", "golden_absent"


def normalize(field: str, value) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if field in ("total", "tax"):
        try:
            return f"{Decimal(s.replace(',', '').replace('￥', '').replace('元', '')):.2f}"
        except (InvalidOperation, ValueError):
            return s
    if field in ("issue_date", "due_date"):
        m = re.match(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return s
    if field in ("items", "terms_days"):
        m = re.search(r"\d+", s)
        return m.group(0) if m else s
    if field == "invoice_no":
        return s.upper().replace(" ", "")
    if field == "bank_acct":
        return re.sub(r"\s+", "", s)
    return re.sub(r"\s+", "", s)


def score_field(field: str, pred, golden) -> str:
    p, g = normalize(field, pred), normalize(field, golden)
    if g is None:
        return GOLDEN_ABSENT
    if p is None:
        return MISS
    if p == g:
        return EXACT
    # partial: numeric within 0.5% or one contains the other
    if field in ("total", "tax"):
        try:
            pv, gv = Decimal(p), Decimal(g)
            if gv != 0 and abs(pv - gv) / abs(gv) <= 0.005:
                return PARTIAL
        except InvalidOperation:
            pass
    if len(g) >= 4 and (g in p or p in g):
        return PARTIAL
    return WRONG


def score_sample(sample: dict, pred: dict) -> dict:
    golden = sample["golden"]
    out = {"sample_id": sample["sample_id"], "split": sample["split"], "fields": {}}
    for f in FIELDS:
        out["fields"][f] = score_field(f, (pred.get("fields") or {}).get(f), golden.get(f))
    expected = [f for f in FIELDS if golden.get(f) is not None]
    out["doc_pass"] = all(out["fields"][f] == EXACT for f in expected)
    out["refused"] = bool(pred.get("refused"))
    out["parse_ok"] = pred.get("parse_error") is None
    return out


def aggregate(scores: list[dict]) -> dict:
    """Field-level micro P/R/F1 + document pass rate. The denominator is all samples."""
    fields = {}
    for f in FIELDS:
        tp = sum(1 for s in scores if s["fields"].get(f) == EXACT)
        partial = sum(1 for s in scores if s["fields"].get(f) == PARTIAL)
        predicted = sum(1 for s in scores if s["fields"].get(f) not in (MISS, GOLDEN_ABSENT, None))
        golden = sum(1 for s in scores if s["fields"].get(f) not in (GOLDEN_ABSENT, None))
        if golden == 0:
            continue
        precision = (tp + 0.5 * partial) / predicted if predicted else 0.0
        recall = (tp + 0.5 * partial) / golden if golden else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        fields[f] = {"precision": precision, "recall": recall, "f1": f1,
                     "exact": tp, "partial": partial, "golden": golden, "predicted": predicted}
    macro_f1 = sum(v["f1"] for v in fields.values()) / len(fields) if fields else 0.0
    n = len(scores) or 1
    return {
        "n": len(scores),
        "field_macro_f1": macro_f1,
        "fields": fields,
        "doc_pass_rate": sum(1 for s in scores if s["doc_pass"]) / n,
        "refusal_rate": sum(1 for s in scores if s["refused"]) / n,
        "parse_ok_rate": sum(1 for s in scores if s["parse_ok"]) / n,
    }


def per_split_metrics(scores: list[dict]) -> dict:
    splits = sorted({s["split"] for s in scores})
    out = {}
    for sp in splits:
        rows = [s for s in scores if s["split"] == sp]
        agg = aggregate(rows)
        out[sp] = {"n": agg["n"], "field_macro_f1": agg["field_macro_f1"],
                   "doc_pass_rate": agg["doc_pass_rate"], "refusal_rate": agg["refusal_rate"]}
    return out


def confusion(truths: list[str], preds: list[str], labels: list[str]) -> dict:
    m = {t: {p: 0 for p in labels} for t in labels}
    for t, p in zip(truths, preds):
        m.setdefault(t, {l: 0 for l in labels})
        m[t][p] = m[t].get(p, 0) + 1
    return m


def kappa(a: list, b: list) -> float:
    """Cohen's kappa between two label sequences."""
    if len(a) != len(b) or not a:
        return 0.0
    cats = sorted(set(a) | set(b))
    n = len(a)
    po = sum(1 for x, y in zip(a, b) if x == y) / n
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in cats)
    if pe == 1:
        return 1.0
    return (po - pe) / (1 - pe)

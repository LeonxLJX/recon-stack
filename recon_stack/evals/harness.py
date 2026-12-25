"""The harness: freeze the environment, run, score, compare, gate.

Two tasks share one spine:
  * `run_extraction` - field extraction over 500 stratified samples (project B's own task)
  * `run_attribution` - the investigation agent scored against 160 labeled diffs (B scores A)
"""

from __future__ import annotations

import platform
import statistics
import subprocess
import sys
import time

from ..common import digest, new_id, now_iso
from . import metrics as M
from . import stats as S
from .adapters import get_adapter
from .dataset import FIELDS, SPLITS, load_dataset
from .judge import calibrate, judge_acceptable


def env_fingerprint() -> dict:
    def git_commit() -> str:
        try:
            out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
            return out.stdout.strip() or "nogit"
        except Exception:
            return "nogit"

    return {"python": sys.version.split()[0], "platform": platform.platform(), "machine": platform.machine(),
            "git_commit": git_commit(), "cwd_timestamp": now_iso()}


def run_extraction(adapter_name: str, splits: list[str] | None = None, repeat: int = 3, seed: int = 7) -> dict:
    samples, dataset_hash = load_dataset()
    if splits:
        samples = [s for s in samples if s["split"] in splits]
    adapter = get_adapter(adapter_name)
    run_id = new_id("run")
    per_sample, latencies, tokens = [], [], []

    for s in samples:
        preds = []
        for _ in range(repeat):
            t0 = time.perf_counter()
            pred = adapter.extract(s["text"])
            latencies.append((time.perf_counter() - t0) * 1000)
            preds.append(pred)
            tokens.append(len(s["text"]) / 4 + len(pred.get("raw") or "") / 4)
        scored = M.score_sample(s, preds[0])
        # self-consistency: do repeats agree with each other, field by field?
        keys = [{k: M.normalize(k, v) for k, v in (p.get("fields") or {}).items()} for p in preds]
        scored["self_consistent"] = all(k == keys[0] for k in keys[1:])
        scored["all_repeats_correct"] = all(
            M.score_sample(s, p)["doc_pass"] for p in preds
        )
        scored["latency_ms"] = statistics.fmean(latencies[-repeat:])
        scored["tokens"] = tokens[-repeat]
        scored["pred_fields"] = preds[0].get("fields") or {}
        per_sample.append(scored)

    agg = M.aggregate(per_sample)
    f1s = [v["f1"] for v in agg["fields"].values()]
    doc_pass = [1.0 if s["doc_pass"] else 0.0 for s in per_sample]
    run = {
        "run_id": run_id, "kind": "extraction", "adapter": adapter.name,
        "dataset_hash": dataset_hash, "env": env_fingerprint(), "repeat": repeat, "seed": seed,
        "metrics": {
            "n": agg["n"],
            "field_macro_f1": agg["field_macro_f1"],
            "field_macro_f1_ci": S.bootstrap_ci(f1s),
            "doc_pass_rate": agg["doc_pass_rate"],
            "doc_pass_rate_ci": S.bootstrap_ci(doc_pass),
            "self_consistency": sum(1 for s in per_sample if s["self_consistent"]) / max(1, len(per_sample)),
            "all_repeats_correct": sum(1 for s in per_sample if s["all_repeats_correct"]) / max(1, len(per_sample)),
            "refusal_rate": agg["refusal_rate"],
            "parse_ok_rate": agg["parse_ok_rate"],
            "latency_p50_ms": S.percentile(latencies, 50),
            "latency_p95_ms": S.percentile(latencies, 95),
            "tokens_per_sample": statistics.fmean(tokens) if tokens else 0.0,
            "cost_usd": 0.0,  # local adapters; a model adapter would report real usage here
            "cost_note": "local deterministic adapters: no API spend",
        },
        "fields": agg["fields"],
        "per_split": M.per_split_metrics(per_sample),
        "per_sample": per_sample,
        "generated_at": now_iso(),
    }
    return run


def run_attribution(per_class: int = 20, budget: dict | None = None, stress: bool = False) -> dict:
    from ..agent import Investigator
    from .cases import build_cases, build_stress_cases

    cases = build_stress_cases(per_class) if stress else build_cases(per_class)
    rows = []
    t0 = time.perf_counter()
    for c in cases:
        inv = Investigator(c["ledger"], c["exchange"], budget=budget, persist=False,
                           broken_tools=c.get("broken_tools"))
        out = inv.investigate(c["diff"])
        v = out["verdict"]
        rows.append({
            "case_id": c["case_id"], "truth": c["truth"], "pred": v["root_cause"],
            "confidence": v["confidence"], "action": v["action"], "needs_human": v["needs_human"],
            "valid": v["valid"], "rule": v["rule"], "tokens": out["tokens"],
            "cost_usd": out["cost_usd"], "steps": len(out["steps"]), "elapsed_ms": out["elapsed_ms"],
            "distortion": c.get("distortion"), "given_kind": c.get("given_kind"),
            "correct": v["root_cause"] == c["truth"],
        })
    labels = sorted({r["truth"] for r in rows} | {r["pred"] for r in rows})
    correct = [1.0 if r["correct"] else 0.0 for r in rows]
    high_conf_wrong = [r for r in rows if not r["correct"] and r["confidence"] == "high"]
    silent_wrong = [r for r in rows if not r["correct"] and not r["needs_human"]]
    abstained = [r for r in rows if r["confidence"] == "low"]  # a real abstention, not an approval request
    by_class = {}
    for lab in labels:
        rows_l = [r for r in rows if r["truth"] == lab]
        by_class[lab] = {
            "n": len(rows_l),
            "accuracy": sum(1 for r in rows_l if r["correct"]) / max(1, len(rows_l)),
            "abstain_rate": sum(1 for r in rows_l if r["confidence"] == "low") / max(1, len(rows_l)),
        }
    by_distortion = {}
    if stress:
        for d in sorted({r["distortion"] for r in rows if r.get("distortion")}):
            rows_d = [r for r in rows if r.get("distortion") == d]
            by_distortion[d] = {
                "n": len(rows_d),
                "accuracy": sum(1 for r in rows_d if r["correct"]) / len(rows_d),
                "abstain_rate": sum(1 for r in rows_d if r["confidence"] == "low") / len(rows_d),
                "silent_error_rate": sum(1 for r in rows_d if not r["correct"] and not r["needs_human"]) / len(rows_d),
            }
    return {
        "run_id": new_id("run"), "kind": "attribution", "stress": stress, "n": len(rows),
        "accuracy": sum(correct) / max(1, len(correct)),
        "accuracy_ci": S.bootstrap_ci(correct),
        "high_confidence_error_rate": len(high_conf_wrong) / max(1, len(rows)),
        "silent_error_rate": len(silent_wrong) / max(1, len(rows)),
        "abstain_rate": len(abstained) / max(1, len(rows)),
        "requires_approval_rate": sum(1 for r in rows if r["needs_human"]) / max(1, len(rows)),
        "abstain_precision": (sum(1 for r in abstained if not r["correct"]) / len(abstained)) if abstained else None,
        "avg_steps": statistics.fmean([r["steps"] for r in rows]) if rows else 0.0,
        "avg_tokens": statistics.fmean([r["tokens"] for r in rows]) if rows else 0.0,
        "cost_per_diff_usd": statistics.fmean([r["cost_usd"] for r in rows]) if rows else 0.0,
        "elapsed_s": time.perf_counter() - t0,
        "confusion": M.confusion([r["truth"] for r in rows], [r["pred"] for r in rows], labels),
        "labels": labels, "by_class": by_class, "by_distortion": by_distortion, "rows": rows,
        "env": env_fingerprint(), "generated_at": now_iso(),
    }


def compare_runs(base: dict, cand: dict) -> dict:
    bmap = {s["sample_id"]: s for s in base["per_sample"]}
    pairs = [(bmap[s["sample_id"]], s) for s in cand["per_sample"] if s["sample_id"] in bmap]
    a = [1.0 if x["doc_pass"] else 0.0 for x, _ in pairs]
    b = [1.0 if y["doc_pass"] else 0.0 for _, y in pairs]
    return {"base": base["run_id"], "cand": cand["run_id"], "doc_pass": S.paired_bootstrap(a, b),
            "base_macro_f1": base["metrics"]["field_macro_f1"],
            "cand_macro_f1": cand["metrics"]["field_macro_f1"]}


def gate(cand: dict, base: dict, max_f1_drop: float = 0.02, max_cost_increase: float = 0.20) -> dict:
    """Three gate metrics only. More than three and nobody looks at any of them."""
    f1_delta = cand["metrics"]["field_macro_f1"] - base["metrics"]["field_macro_f1"]
    base_cost = base["metrics"]["cost_usd"] + 1e-9
    cost_delta = (cand["metrics"]["cost_usd"] - base["metrics"]["cost_usd"]) / base_cost
    checks = {
        "macro_f1": {"delta": f1_delta, "threshold": -max_f1_drop, "pass": f1_delta >= -max_f1_drop},
        "cost": {"delta_pct": cost_delta, "threshold": max_cost_increase, "pass": cost_delta <= max_cost_increase},
        "parse_ok_rate": {"value": cand["metrics"]["parse_ok_rate"], "threshold": 0.99,
                          "pass": cand["metrics"]["parse_ok_rate"] >= 0.99},
    }
    return {"pass": all(c["pass"] for c in checks.values()), "checks": checks}


def judge_report(run: dict) -> dict:
    """Calibrate the judge on the memo field before letting it gate anything.

    Demo labels are synthetic (see judge.demo_human_labels), so kappa here proves
    the pipeline works, not that the judge is good.
    """
    from .judge import demo_human_labels, judge_acceptable

    samples, _ = load_dataset()
    gold = {s["sample_id"]: s["golden"]["memo"] for s in samples}
    judged, used = [], 0
    for row in run["per_sample"]:
        memo_pred = (row.get("pred_fields") or {}).get("memo")
        judged.append(judge_acceptable(memo_pred, gold.get(row["sample_id"])))
        used += 1
    humans = demo_human_labels(judged)
    k = calibrate(judged, humans)
    return {"kappa": k, "n": used, "usable_as_gate": k >= 0.6,
            "note": "human labels are SYNTHETIC demo labels; kappa validates the pipeline, not the judge"}

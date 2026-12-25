"""Harness guarantees: deterministic dataset, explicit metrics, honest gating."""

import unittest

from recon_stack.evals import harness
from recon_stack.evals.adapters import get_adapter
from recon_stack.evals.dataset import SPLITS, load_dataset
from recon_stack.evals.judge import calibrate, judge_acceptable
from recon_stack.evals.metrics import aggregate, kappa, score_field, score_sample
from recon_stack.evals.stats import bootstrap_ci, paired_bootstrap


class DatasetProperties(unittest.TestCase):
    def test_size_and_strata(self):
        samples, h = load_dataset()
        self.assertEqual(len(samples), sum(SPLITS.values()))
        self.assertEqual(len(h), 64)
        counts = {}
        for s in samples:
            counts[s["split"]] = counts.get(s["split"], 0) + 1
        self.assertEqual(counts, SPLITS)

    def test_generation_is_deterministic(self):
        from recon_stack.evals.dataset import _sample

        a, ha = load_dataset()
        b = _sample("easy", 3)
        self.assertEqual(b["text"], a[3]["text"])
        self.assertEqual(ha, load_dataset()[1])


class MetricDefinitions(unittest.TestCase):
    def test_numeric_and_date_normalization(self):
        self.assertEqual(score_field("total", "1,234.50", "1234.50"), "exact")
        self.assertEqual(score_field("issue_date", "2026/3/5", "2026-03-05"), "exact")
        self.assertEqual(score_field("items", "3 行", "3"), "exact")
        self.assertEqual(score_field("seller", "Shanghai", "Shanghai Ridge Trading Co., Ltd"), "partial")
        self.assertEqual(score_field("seller", None, "Shanghai Ridge"), "miss")
        self.assertEqual(score_field("bank_acct", "123", None), "golden_absent")

    def test_aggregate_counts_failures_in_the_denominator(self):
        scores = [
            {"sample_id": "a", "split": "easy", "fields": {"seller": "exact"}, "doc_pass": True,
             "refused": False, "parse_ok": True},
            {"sample_id": "b", "split": "easy", "fields": {"seller": "miss"}, "doc_pass": False,
             "refused": True, "parse_ok": False},
        ]
        agg = aggregate(scores)
        self.assertEqual(agg["n"], 2)
        self.assertAlmostEqual(agg["doc_pass_rate"], 0.5)
        self.assertAlmostEqual(agg["refusal_rate"], 0.5)
        self.assertAlmostEqual(agg["parse_ok_rate"], 0.5)

    def test_kappa_edges(self):
        self.assertAlmostEqual(kappa([1, 0, 1, 0], [1, 0, 1, 0]), 1.0)
        self.assertLess(kappa([1, 1, 0, 0], [0, 0, 1, 1]), 0.0)


class Stats(unittest.TestCase):
    def test_bootstrap_ci_brackets_mean(self):
        vals = [1.0] * 80 + [0.0] * 20
        lo, hi = bootstrap_ci(vals)
        self.assertLess(lo, 0.8)
        self.assertGreater(hi, 0.8)

    def test_paired_bootstrap_detects_clear_win(self):
        a = [0.0] * 100
        b = [1.0] * 100
        out = paired_bootstrap(a, b)
        self.assertTrue(out["significant"])
        self.assertGreater(out["mean_diff"], 0.9)


class GateBehaviour(unittest.TestCase):
    def test_gate_blocks_a_regression(self):
        base = harness.run_extraction("v2_normalized", splits=["hard"], repeat=1)
        cand = harness.run_extraction("v1_naive", splits=["hard"], repeat=1)
        result = harness.gate(cand, base)
        self.assertFalse(result["pass"])
        self.assertFalse(result["checks"]["macro_f1"]["pass"])


class JudgeCalibration(unittest.TestCase):
    def test_judge_and_kappa(self):
        self.assertEqual(judge_acceptable("货款", "货款"), 1)
        self.assertEqual(judge_acceptable("完全无关的说明", "货款"), 0)
        self.assertAlmostEqual(calibrate([1, 0, 1], [1, 0, 1]), 1.0)


class Adapters(unittest.TestCase):
    def test_v2_beats_v1_on_noisy_stratum(self):
        v1 = harness.run_extraction("v1_naive", splits=["hard"], repeat=1)
        v2 = harness.run_extraction("v2_normalized", splits=["hard"], repeat=1)
        self.assertGreater(v2["metrics"]["field_macro_f1"], v1["metrics"]["field_macro_f1"])

    def test_adapter_contract(self):
        pred = get_adapter("v2_normalized").extract("发票号: INV-1\n开票日期: 2026-01-02\n销售方: X\n价税合计: 1.00\n")
        self.assertIn("fields", pred)
        self.assertIn("refused", pred)


if __name__ == "__main__":
    unittest.main()

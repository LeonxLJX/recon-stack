"""Concurrency and crash tests. Slow (~seconds) because they use real processes."""

import json
import unittest

from recon_stack.ledger.durability import run_durability_checks


class Durability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_durability_checks(workers=6)

    def test_six_pollers_credit_a_deposit_once(self):
        block = self.report["concurrent_credit"]
        self.assertEqual(block["errors"], [])
        self.assertEqual(block["journals_for_deposit"], 1)
        self.assertEqual(block["workers_reporting_created"], 1)
        self.assertEqual(block["alice_usdt_net"], block["expected_net"])

    def test_six_matchers_settle_a_fill_once(self):
        block = self.report["concurrent_match"]
        self.assertEqual(block["errors"], [])
        self.assertEqual(block["trades"], 1)
        self.assertLessEqual(block["filled_total"], block["order_qty_total"])
        self.assertEqual(block["unbalanced_journals"], 0)

    def test_hard_kill_inside_a_transaction_leaves_nothing(self):
        block = self.report["crash_mid_transaction"]
        self.assertEqual(block["exit_code"], 9)  # died on purpose, no cleanup ran
        self.assertFalse(block["ghost_journal_survived"])
        self.assertFalse(block["ghost_entry_survived"])
        self.assertEqual(block["journals_committed"], block["journals_expected"])
        self.assertTrue(block["integrity"]["ok"])
        self.assertEqual(block["unbalanced_journals"], 0)
        self.assertTrue(block["projection_rebuilt_matches"])

    def test_everything_passed(self):
        self.assertTrue(self.report["all_passed"], json.dumps(self.report, indent=2))


if __name__ == "__main__":
    unittest.main()

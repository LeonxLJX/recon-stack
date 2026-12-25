"""Real counterparty traffic: the fixture is real chain data, so assert on it as data."""

import json
import unittest

from recon_stack.chain import flow
from recon_stack.ledger.core import Ledger
from recon_stack.ledger.exchange import Exchange
from recon_stack.ledger.recon import Reconciler

AS_OF = "2026-12-26T00:00:00+00:00"


def _fixture_available() -> bool:
    try:
        flow.load_flow()
        return True
    except FileNotFoundError:
        return False


@unittest.skipUnless(_fixture_available(), "run scripts/real_flow_check.py --live once to record the fixture")
class RealFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = flow.load_flow()
        cls.views = flow.to_views(cls.payload)

    def test_fixture_is_a_real_distribution_not_a_point(self):
        self.assertGreater(len(self.views), 100)
        heights = [v.block_height for v in self.views]
        self.assertGreater(max(heights) - min(heights), 1000)  # spans more than a few blocks
        values = [o["value_sat"] for v in self.views for o in v.outputs]
        self.assertTrue(all(isinstance(v, int) and v > 0 for v in values))
        self.assertGreater(len(set(values)), 50)              # real value variety, not one canned amount

    def test_every_booked_deposit_reconciles_to_zero_diffs(self):
        ledger = Ledger(":memory:")
        ex = Exchange(ledger)
        ex.bootstrap()
        ex.create_user("alice")
        info = flow.ingest_views(ledger, ex, self.views)
        self.assertGreater(info["booked"], 100)
        rec = Reconciler(ledger, ex)
        self.assertEqual(rec.recon_l2(as_of=AS_OF), [])
        self.assertEqual(rec.recon_l3(as_of=AS_OF), [])
        self.assertEqual(ledger.verify_balanced(), [])
        self.assertEqual(ledger.user_balance("alice", "BTC")["net"], info["total_sat"])

    def test_one_satoshi_booking_error_is_found(self):
        ledger = Ledger(":memory:")
        ex = Exchange(ledger)
        ex.bootstrap()
        ex.create_user("alice")
        flow.ingest_views(ledger, ex, self.views)
        rec = Reconciler(ledger, ex)
        victim = ledger.one("SELECT tx_hash FROM chain_tx WHERE status='confirmed' ORDER BY amount DESC LIMIT 1")
        with ledger.tx():
            ledger.conn.execute("UPDATE chain_tx SET amount = amount + 1 WHERE tx_hash = ?", (victim["tx_hash"],))
        diffs = [d for d in rec.recon_l2(as_of=AS_OF) if d.kind == "amount_mismatch"]
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].amount_delta, -1)

    def test_report_file_matches_its_claims(self):
        import os

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "reports", "real_flow.json")
        if not os.path.exists(path):
            self.skipTest("run scripts/real_flow_check.py first")
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertTrue(report["ok"])
        self.assertEqual(report["clean_run"]["l2_diffs"], 0)
        self.assertTrue(report["injected_defect"]["detected"])


if __name__ == "__main__":
    unittest.main()

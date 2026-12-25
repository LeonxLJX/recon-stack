"""Real chain data path: parsing, confirmation math, ingestion, reorg rollback.

These tests never touch the network: they replay the recorded blockstream
response in fixtures/btc/. `scripts/chain_check.py --live` is the online twin.
"""

import json
import unittest
from pathlib import Path
from unittest import mock

from recon_stack.chain import BlockstreamClient, ChainUnavailable, ingest_deposit, refresh_from_chain
from recon_stack.common import from_atomic, to_atomic
from recon_stack.ledger.core import Ledger
from recon_stack.ledger.exchange import Exchange
from recon_stack.ledger.recon import Reconciler

TXID = "9a90ce7a3af9bad79ffa5c12d4aad401aaa6fa7550e5d18b66657714ad40d6d0"
ADDR = "34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "btc" / f"{TXID}.json"


class ChainParsing(unittest.TestCase):
    def setUp(self):
        self.client = BlockstreamClient(offline=True)
        self.view = self.client.get_tx(TXID)

    def test_fixture_carries_provenance(self):
        meta = json.loads(FIXTURE.read_text(encoding="utf-8"))["meta"]
        for key in ("api", "fetched_at", "tip_height", "address"):
            self.assertIn(key, meta)

    def test_confirmations_are_counted_from_the_tip(self):
        # confirmations = tip - block_height + 1: the block itself counts
        self.assertEqual(self.view.confirmations, self.client.tip_height() - self.view.block_height + 1)
        self.assertGreater(self.view.confirmations, 2)

    def test_unconfirmed_tx_has_zero_confirmations(self):
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))["tx"]
        raw = dict(raw, status={"confirmed": False})
        view = BlockstreamClient.parse(raw, tip=981578)
        self.assertEqual(view.confirmations, 0)
        self.assertIsNone(view.block_height)

    def test_offline_mode_never_opens_a_socket(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            view = BlockstreamClient(offline=True).get_tx(TXID)
        # 981578 - 980575 + 1, from the fixture's own meta.tip_height
        self.assertEqual(view.confirmations, 1004)

    def test_missing_fixture_is_an_error_not_a_silent_zero(self):
        with self.assertRaises(ChainUnavailable):
            BlockstreamClient(offline=True).get_tx("00" * 32)


class ChainIngestion(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.ex = Exchange(self.ledger)
        self.ex.bootstrap()
        self.ex.create_user("carol")
        self.client = BlockstreamClient(offline=True)
        self.view = self.client.get_tx(TXID)
        self.rec = Reconciler(self.ledger, self.ex)

    def test_btc_amount_is_satoshi_not_six_decimals(self):
        out = self.view.output_for(ADDR)
        # the point of per-currency scale: 3000 sat is 0.00003 BTC, not 0.003
        self.assertEqual(to_atomic("0.00003", "BTC"), out["value_sat"])
        self.assertNotEqual(to_atomic("0.00003", "USDT"), out["value_sat"])
        with self.assertRaises(ValueError):
            to_atomic("0.000000001", "BTC")  # finer than a satoshi is rejected, not rounded

    def test_ingest_credits_real_tx_once_and_reconciles_clean(self):
        out = ingest_deposit(self.ledger, self.ex, "carol", self.view, ADDR)
        self.assertEqual(out["amount_sat"], 3000)
        self.assertEqual(self.ledger.user_balance("carol", "BTC")["net_human"], "0.00003000")
        self.assertEqual([d.to_dict() for d in self.rec.recon_l2()], [])
        # replaying the same tx must not book a second journal
        self.assertEqual(self.ledger.scalar("SELECT COUNT(*) FROM journal WHERE biz_type='deposit'"), 1)

    def test_amount_tampering_is_caught_by_l2(self):
        out = ingest_deposit(self.ledger, self.ex, "carol", self.view, ADDR)
        with self.ledger.tx():
            self.ledger.conn.execute("UPDATE chain_tx SET amount = 2900 WHERE id = ?", (out["chain_tx_id"],))
        diffs = [d.to_dict() for d in self.rec.recon_l2()]
        self.assertEqual([d["kind"] for d in diffs], ["amount_mismatch"])
        self.assertEqual(diffs[0]["amount_delta"], 100)

    def test_reorg_rolls_back_and_leaves_nothing_open(self):
        ingest_deposit(self.ledger, self.ex, "carol", self.view, ADDR)
        result = refresh_from_chain(self.ledger, self.ex, self.client, tip=self.view.block_height - 1)
        self.assertEqual(result["reorged"], 1)
        self.assertEqual(self.ledger.user_balance("carol", "BTC")["net_human"], "0.00000000")
        self.assertEqual([d.to_dict() for d in self.rec.recon_l2()], [])
        self.assertEqual(self.ledger.scalar("SELECT COUNT(*) FROM diff_ticket WHERE kind='reorg_not_reverted'"), 1)
        self.assertTrue(self.ledger.verify_audit_chain()[0])

    def test_refresh_is_idempotent(self):
        ingest_deposit(self.ledger, self.ex, "carol", self.view, ADDR)
        first = refresh_from_chain(self.ledger, self.ex, self.client, tip=self.view.block_height + 5)
        second = refresh_from_chain(self.ledger, self.ex, self.client, tip=self.view.block_height + 5)
        self.assertEqual(first["credited"], 0)  # already credited at ingest
        self.assertEqual(second["credited"], 0)
        self.assertEqual(self.ledger.scalar("SELECT COUNT(*) FROM journal WHERE biz_type='deposit'"), 1)
        self.assertEqual(from_atomic(self.ledger.user_balance("carol", "BTC")["net"], "BTC"), "0.00003000")


if __name__ == "__main__":
    unittest.main()

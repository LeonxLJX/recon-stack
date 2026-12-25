"""Ledger invariants: the things that must never be true."""

import unittest

from recon_stack.common import to_atomic
from recon_stack.ledger.core import Ledger, UnbalancedJournal
from recon_stack.ledger.faults import build_base


class LedgerInvariants(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.ledger.create_account(None, "USDT", "hot_wallet")
        self.ledger.create_account("alice", "USDT", "user")
        self.hot = self.ledger.account_type_id("USDT", "hot_wallet")
        self.alice = self.ledger.account_id("alice", "USDT", "user")

    def test_unbalanced_journal_is_rejected(self):
        with self.assertRaises(UnbalancedJournal):
            self.ledger.post("deposit", "x", "k1", [
                {"account": self.hot, "direction": "D", "amount": 100, "currency": "USDT"},
                {"account": self.alice, "direction": "C", "amount": 99, "currency": "USDT"},
            ])
        self.assertEqual(self.ledger.entry_seq(), 0)

    def test_idempotency_is_the_unique_index_not_a_lookup(self):
        lines = [
            {"account": self.hot, "direction": "D", "amount": 100, "currency": "USDT"},
            {"account": self.alice, "direction": "C", "amount": 100, "currency": "USDT"},
        ]
        j1, created1 = self.ledger.post("deposit", "tx1", "chain:tx1", lines)
        j2, created2 = self.ledger.post("deposit", "tx1", "chain:tx1", lines)
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(j1, j2)
        self.assertEqual(self.ledger.scalar("SELECT COUNT(*) FROM journal"), 1)
        self.assertEqual(self.ledger.balance(self.alice)["net"], 100)

    def test_entries_are_append_only(self):
        jid, _ = self.ledger.post("deposit", "tx1", "chain:tx1", [
            {"account": self.hot, "direction": "D", "amount": 100, "currency": "USDT"},
            {"account": self.alice, "direction": "C", "amount": 100, "currency": "USDT"},
        ])
        with self.assertRaises(Exception):
            self.ledger.conn.execute("UPDATE entry SET amount = 1 WHERE journal_id = ?", (jid,))
        with self.assertRaises(Exception):
            self.ledger.conn.execute("DELETE FROM entry WHERE journal_id = ?", (jid,))

    def test_rebuild_matches_incremental_projection(self):
        for i in range(20):
            self.ledger.post("deposit", f"tx{i}", f"chain:tx{i}", [
                {"account": self.hot, "direction": "D", "amount": 1000 + i, "currency": "USDT"},
                {"account": self.alice, "direction": "C", "amount": 1000 + i, "currency": "USDT"},
            ])
        before = {k: (v["net"], v["frozen"]) for k, v in self.ledger.view_rows().items()}
        self.ledger.rebuild_view()
        after = {k: (v["net"], v["frozen"]) for k, v in self.ledger.view_rows().items()}
        self.assertEqual(before, after)

    def test_audit_chain_detects_tampering(self):
        self.ledger.post("deposit", "tx1", "chain:tx1", [
            {"account": self.hot, "direction": "D", "amount": 100, "currency": "USDT"},
            {"account": self.alice, "direction": "C", "amount": 100, "currency": "USDT"},
        ])
        ok, _ = self.ledger.verify_audit_chain()
        self.assertTrue(ok)
        self.ledger.conn.execute("UPDATE audit_log SET actor = 'mallory' WHERE seq = 1")
        ok, msg = self.ledger.verify_audit_chain()
        self.assertFalse(ok)

    def test_holds_carve_out_available_not_net(self):
        self.ledger.post("deposit", "tx1", "chain:tx1", [
            {"account": self.hot, "direction": "D", "amount": to_atomic("100"), "currency": "USDT"},
            {"account": self.alice, "direction": "C", "amount": to_atomic("100"), "currency": "USDT"},
        ])
        hid = self.ledger.hold(self.alice, to_atomic("40"), "ord1")
        bal = self.ledger.balance(self.alice)
        self.assertEqual(bal["net"], to_atomic("100"))
        self.assertEqual(bal["available"], to_atomic("60"))
        self.ledger.release_hold(hid)
        self.assertEqual(self.ledger.balance(self.alice)["available"], to_atomic("100"))

    def test_base_book_is_balanced(self):
        ledger, _, _ = build_base()
        self.assertEqual(ledger.verify_balanced(), [])
        self.assertTrue(ledger.verify_audit_chain()[0])


if __name__ == "__main__":
    unittest.main()

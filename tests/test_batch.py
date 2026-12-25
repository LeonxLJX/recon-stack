"""Group commit must produce exactly the book that one-journal-at-a-time produces."""

import unittest

from recon_stack.common import to_atomic
from recon_stack.ledger.batch import BatchWriter
from recon_stack.ledger.core import Ledger, UnbalancedJournal


def _setup():
    ledger = Ledger(":memory:")
    ledger.create_account(None, "USDT", "hot_wallet")
    ledger.create_account("alice", "USDT", "user")
    ledger.create_account("bob", "USDT", "user")
    return ledger


def _lines(ledger, user, amount="1"):
    amt = to_atomic(amount, "USDT")
    return [
        {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "D", "amount": amt, "currency": "USDT"},
        {"account": ledger.account_id(user, "USDT", "user"), "direction": "C", "amount": amt, "currency": "USDT"},
    ]


class GroupCommit(unittest.TestCase):
    def test_batched_book_equals_sequential_book(self):
        seq = _setup()
        for i in range(60):
            seq.post("transfer", f"t{i}", f"t:{i}", _lines(seq, "alice" if i % 2 else "bob"), actor="test")

        bat = _setup()
        with BatchWriter(bat, batch_size=7) as bw:
            for i in range(60):
                bw.add("transfer", f"t{i}", f"t:{i}", _lines(bat, "alice" if i % 2 else "bob"))

        # entry ids and timestamps differ by construction, so compare the money, not the bytes
        def money(ledger):
            return sorted((row["currency"], row["type"], row["net"]) for row in ledger.q(
                "SELECT a.currency, a.type, v.net FROM balance_view v JOIN account a ON a.id = v.account_id"))

        self.assertEqual(money(seq), money(bat))
        self.assertEqual(int(bat.scalar("SELECT COUNT(*) FROM journal")), 60)
        self.assertEqual(int(bat.scalar("SELECT COUNT(*) FROM entry")), 120)
        self.assertEqual(bat.entry_seq(), 120)
        self.assertEqual(bat.verify_balanced(), [])
        self.assertTrue(bat.check_integrity()["ok"])

    def test_duplicate_idempotency_key_in_one_batch_creates_one_journal(self):
        ledger = _setup()
        with BatchWriter(ledger, batch_size=10) as bw:
            for _ in range(5):
                bw.add("transfer", "same", "dup:key", _lines(ledger, "alice"))
            stats = bw.flush()
        self.assertEqual(int(ledger.scalar("SELECT COUNT(*) FROM journal")), 1)
        self.assertEqual(stats["duplicates"], 4)
        self.assertEqual(ledger.user_balance("alice", "USDT")["available"], to_atomic("1", "USDT"))

    def test_unbalanced_journal_is_rejected_before_it_is_buffered(self):
        ledger = _setup()
        bw = BatchWriter(ledger, batch_size=10)
        bad = [{"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "D",
                "amount": 5, "currency": "USDT"}]
        with self.assertRaises(UnbalancedJournal):
            bw.add("transfer", "bad", "bad:1", bad)
        self.assertEqual(bw.flush()["journals"], 0)
        self.assertEqual(int(ledger.scalar("SELECT COUNT(*) FROM journal")), 0)

    def test_partial_batch_is_flushed_on_context_exit(self):
        ledger = _setup()
        with BatchWriter(ledger, batch_size=100) as bw:
            for i in range(3):
                bw.add("transfer", f"x{i}", f"x:{i}", _lines(ledger, "alice"))
        self.assertEqual(int(ledger.scalar("SELECT COUNT(*) FROM journal")), 3)

    def test_balances_are_a_projection_not_a_running_total(self):
        ledger = _setup()
        with BatchWriter(ledger, batch_size=50) as bw:
            for i in range(40):
                bw.add("transfer", f"p{i}", f"p:{i}", _lines(ledger, "alice"))
        before = ledger.user_balance("alice", "USDT")["available"]
        # wipe the projection and rebuild it from entries: same number, or the
        # batch was accumulating a delta in Python instead of deriving it
        ledger.conn.execute("UPDATE balance_view SET net = 0, available = 0")
        ledger.rebuild_view()
        self.assertEqual(ledger.user_balance("alice", "USDT")["available"], before)
        self.assertEqual(before, to_atomic("40", "USDT"))


if __name__ == "__main__":
    unittest.main()

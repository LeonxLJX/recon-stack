"""Fence tests: two writers must not both be able to write, and a stale one must be refused."""

import multiprocessing as mp
import os
import time
import unittest

from recon_stack.common import to_atomic
from recon_stack.ledger.core import Ledger
from recon_stack.ops import fencing


def _race(args):
    """Child: try to acquire the lease on a file database."""
    path, holder, result_path = args
    ledger = Ledger(path)
    try:
        with ledger.tx():
            info = fencing.acquire(ledger, holder, ttl_s=120)
        with open(result_path, "a", encoding="utf-8") as fh:
            fh.write(f"{holder}:won:{info['epoch']}\n")
    except fencing.FencedOut:
        with open(result_path, "a", encoding="utf-8") as fh:
            fh.write(f"{holder}:lost:0\n")
    finally:
        ledger.close()
    return 0


class Lease(unittest.TestCase):
    def test_second_holder_is_refused_while_lease_is_live(self):
        ledger = Ledger(":memory:")
        first = fencing.acquire(ledger, "primary-a", ttl_s=60, now=1000.0)
        self.assertEqual(first["epoch"], 1)
        with self.assertRaises(fencing.FencedOut):
            fencing.acquire(ledger, "replica-b", ttl_s=60, now=1001.0)
        # after expiry the book can change hands, and the epoch moves forward
        second = fencing.acquire(ledger, "replica-b", ttl_s=60, now=1100.0)
        self.assertEqual(second["epoch"], 2)
        self.assertEqual(second["previous_holder"], "primary-a")

    def test_expired_holder_cannot_write(self):
        ledger = Ledger(":memory:")
        fencing.acquire(ledger, "primary-a", ttl_s=10, now=1000.0)
        fencing.assert_writable(ledger, "primary-a", now=1005.0)
        with self.assertRaises(fencing.FencedOut):
            fencing.assert_writable(ledger, "primary-a", now=1011.0)

    def test_fenced_ledger_refuses_after_promotion(self):
        ledger = Ledger(":memory:")
        ledger.create_account(None, "USDT", "hot_wallet")
        ledger.create_account("alice", "USDT", "user")
        info = fencing.acquire(ledger, "primary-a", ttl_s=600)
        fenced = fencing.FencedLedger(ledger, "primary-a", info["epoch"])

        def lines():
            return [
                {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "D",
                 "amount": to_atomic("1", "USDT"), "currency": "USDT"},
                {"account": ledger.account_id("alice", "USDT", "user"), "direction": "C",
                 "amount": to_atomic("1", "USDT"), "currency": "USDT"},
            ]

        fenced.post("adjustment", "ok", "fence:ok", lines(), actor="t")
        journals_before = int(ledger.scalar("SELECT COUNT(*) FROM journal"))

        # promotion happens elsewhere: the old lease is revoked and replica-b takes the book
        with ledger.tx():
            ledger.conn.execute("UPDATE lease SET expires_at = 0")
        fencing.acquire(ledger, "replica-b", ttl_s=600)
        with self.assertRaises(fencing.FencedOut):
            fenced.post("adjustment", "late", "fence:late", lines(), actor="t")
        self.assertEqual(int(ledger.scalar("SELECT COUNT(*) FROM journal")), journals_before)

    def test_batch_writer_is_fenced_too(self):
        ledger = Ledger(":memory:")
        ledger.create_account(None, "USDT", "hot_wallet")
        ledger.create_account("alice", "USDT", "user")
        info = fencing.acquire(ledger, "primary-a", ttl_s=600)
        fenced = fencing.FencedLedger(ledger, "primary-a", info["epoch"])
        writer = fenced.batch(batch_size=5)
        # let the lease lapse, then try to flush anyway
        with ledger.tx():
            ledger.conn.execute("UPDATE lease SET expires_at = 1")
        writer.add("adjustment", "x", "fence:batch", [
            {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "D",
             "amount": to_atomic("1", "USDT"), "currency": "USDT"},
            {"account": ledger.account_id("alice", "USDT", "user"), "direction": "C",
             "amount": to_atomic("1", "USDT"), "currency": "USDT"},
        ])
        with self.assertRaises(fencing.FencedOut):
            writer.flush()

    def test_six_processes_race_for_the_lease_and_exactly_one_wins(self):
        workdir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")
        os.makedirs(workdir, exist_ok=True)
        db = os.path.join(workdir, "_fence_race.db")
        result = os.path.join(workdir, "_fence_race.txt")
        for path in (db, result):
            if os.path.exists(path):
                os.remove(path)
        ledger = Ledger(db)
        ledger.close()
        try:
            with mp.Pool(6) as pool:
                pool.map(_race, [(db, f"w{i}", result) for i in range(6)])
            with open(result, encoding="utf-8") as fh:
                outcomes = [ln.strip().split(":") for ln in fh if ln.strip()]
            wins = [o for o in outcomes if o[1] == "won"]
            self.assertEqual(len(wins), 1, outcomes)
            self.assertEqual(len(outcomes), 6, outcomes)
            ledger = Ledger(db)
            self.assertEqual(int(ledger.scalar("SELECT epoch FROM lease")), 1)
            ledger.close()
        finally:
            for path in (db, result):
                if os.path.exists(path):
                    os.remove(path)


if __name__ == "__main__":
    unittest.main()

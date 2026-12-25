"""Reconciliation, fault injections, and proof of reserves."""

import unittest

from recon_stack.common import to_atomic
from recon_stack.ledger.faults import build_base, run_all
from recon_stack.ledger.recon import Reconciler


class FaultAcceptance(unittest.TestCase):
    def test_all_eight_faults_detected_or_healed(self):
        result = run_all()
        failed = [r for r in result["results"] if not r["passed"]]
        self.assertEqual(failed, [], f"faults failed: {failed}")
        self.assertEqual(result["faults_passed"], 8)
        self.assertTrue(result["balanced_after_all_faults"])
        self.assertTrue(result["audit_chain_ok"])


class ReconBehaviour(unittest.TestCase):
    def setUp(self):
        self.ledger, self.ex, _ = build_base()
        self.rec = Reconciler(self.ledger, self.ex)

    def test_clean_book_has_no_diffs(self):
        out = self.rec.run(level=0)
        self.assertEqual(out["diffs"], [], f"unexpected diffs: {out['diffs']}")

    def test_rerun_is_idempotent_and_hash_stable(self):
        a = self.rec.run(level=0, as_of="2026-12-26T00:00:00+00:00")
        b = self.rec.run(level=0, as_of="2026-12-26T00:00:00+00:00")
        self.assertEqual(a["result_hash"], b["result_hash"])
        self.assertTrue(b["idempotent_replay"])

    def test_single_sided_withdrawal_is_detected(self):
        wid = "wd_manual"
        amt = to_atomic("10")
        with self.ledger.conn:
            self.ledger.conn.execute(
                "INSERT INTO withdrawal(id, user_id, currency, amount, addr, state, tx_hash, retries, idem_key,"
                " created_at, history) VALUES (?,?,?,?,?,'broadcast',?,0,?,datetime('now'),'[]')",
                (wid, "bob", "USDT", amt, "0xX", "0xMANUAL", "wd:manual"),
            )
            self.ledger.conn.execute(
                "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
                " confirmations, status, block_height, reorged, ref_id)"
                " VALUES ('ctx_manual','0xMANUAL','withdrawal','bob','0xHOT','0xX','USDT',?,12,'confirmed',1,0,?)",
                (amt, wid),
            )
        diffs = self.rec.recon_l2()
        self.assertTrue(any(d.kind == "single_sided" and d.external_ref == "0xMANUAL" for d in diffs))

    def test_reserve_proof_verifies_and_forgery_fails(self):
        proof = self.rec.reserve_proof("alice", "USDT")
        self.assertTrue(proof["ok"])
        self.assertTrue(self.rec.verify_proof(proof))
        self.assertFalse(self.rec.verify_forged("alice", "USDT", "999999"))

    def test_level3_catches_treasury_gap(self):
        # move value out of hot wallet without a chain event: L3 must see the gap
        hot = self.ledger.account_type_id("USDT", "hot_wallet")
        ins = self.ledger.account_type_id("USDT", "insurance")
        self.ledger.post("manual_leak", "leak1", "leak:1", [
            {"account": hot, "direction": "D", "amount": to_atomic("500"), "currency": "USDT"},
            {"account": ins, "direction": "C", "amount": to_atomic("500"), "currency": "USDT"},
        ])
        diffs = self.rec.recon_l3()
        self.assertTrue(any(d.kind == "amount_mismatch" and d.internal_ref == "treasury" for d in diffs))


if __name__ == "__main__":
    unittest.main()

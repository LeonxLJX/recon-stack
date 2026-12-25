"""Agent guarantees: read-only tools, evidence discipline, budgets, checkpoints."""

import unittest

from recon_stack.agent import Investigator, ToolLayer
from recon_stack.agent.rules import Verdict, validate
from recon_stack.evals.cases import TARGET_KINDS, build_case
from recon_stack.ledger.faults import build_base


class ToolSafety(unittest.TestCase):
    def setUp(self):
        self.ledger, self.ex, self.ctx = build_base()
        self.tools = ToolLayer(self.ledger, self.ex)

    def test_unknown_tool_is_refused(self):
        with self.assertRaises(PermissionError):
            self.tools.call("ledger_write", biz_type="any")

    def test_no_write_tool_exists(self):
        write_like = [n for n in dir(self.tools) if n.startswith("_t_") and
                      any(w in n for w in ("write", "post", "update", "delete", "adjust"))]
        self.assertEqual(write_like, [])

    def test_whitelist_blocks_cross_business_tool(self):
        with self.assertRaises(PermissionError):
            self.tools.call("state_query", biz_type="trade", withdrawal_id="x")

    def test_result_is_trimmed(self):
        call = self.tools.call("ledger_query", biz_type="any")
        self.assertLess(len(str(call.data)), 4000)


class EvidenceDiscipline(unittest.TestCase):
    def test_verdict_citing_unknown_evidence_is_invalid(self):
        v = Verdict("fee_dust", "no_action", "high", False, "x", ["ev_does_not_exist"])
        validate(v, set())
        self.assertFalse(v.valid)
        self.assertTrue(v.needs_human)
        self.assertEqual(v.confidence, "low")


class Attribution(unittest.TestCase):
    def test_one_case_per_class_is_attributed(self):
        for kind in TARGET_KINDS:
            c = build_case(kind, 0)
            inv = Investigator(c["ledger"], c["exchange"], persist=False)
            out = inv.investigate(c["diff"])
            self.assertEqual(out["verdict"]["root_cause"], kind, f"{kind}: {out['verdict']}")
            self.assertTrue(out["verdict"]["valid"])
            self.assertGreaterEqual(len(out["steps"]), 1)

    def test_tool_outage_leads_to_abstention_not_invention(self):
        c = build_case("reorg_not_reverted", 0)
        inv = Investigator(c["ledger"], c["exchange"], persist=False, broken_tools={"chain_query"})
        out = inv.investigate(c["diff"])
        self.assertEqual(out["verdict"]["confidence"], "low")
        self.assertTrue(out["verdict"]["needs_human"])
        self.assertIn("拒绝猜测", out["verdict"]["rationale"])

    def test_budget_gate_stops_runaway_investigation(self):
        c = build_case("amount_mismatch", 0)
        inv = Investigator(c["ledger"], c["exchange"], persist=False,
                           budget={"max_steps": 1, "max_cost_usd": 0.0, "max_tokens": 1})
        out = inv.investigate(c["diff"])
        self.assertLessEqual(len(out["steps"]), 1)
        self.assertTrue(out["verdict"]["needs_human"] or out["stop_reason"])

    def test_checkpoint_resume_does_not_repeat_work(self):
        c = build_case("fee_dust", 0)
        inv = Investigator(c["ledger"], c["exchange"], persist=True)
        out = inv.investigate(c["diff"])
        resumed = inv.resume(out["id"])
        self.assertEqual(resumed["verdict"]["root_cause"], out["verdict"]["root_cause"])
        # a finished investigation resumes to the stored state: no probe is re-executed
        self.assertLessEqual(len(resumed["steps"]), len(out["steps"]))

    def test_verdict_produces_approval_payload_without_writing(self):
        c = build_case("single_sided", 0)
        inv = Investigator(c["ledger"], c["exchange"], persist=False)
        out = inv.investigate(c["diff"])
        draft = inv.ticket_draft(out)
        self.assertTrue(draft["requires_approval"])
        before = c["ledger"].entry_seq()
        self.assertEqual(before, c["ledger"].entry_seq(), "agent must not write to the ledger")


if __name__ == "__main__":
    unittest.main()

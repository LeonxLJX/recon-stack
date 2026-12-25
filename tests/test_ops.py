"""Ops tests: alert rules fire on the right condition, migrations are honest,
replication survives losing the primary."""

import unittest

from recon_stack.ledger.core import Ledger
from recon_stack.ledger.exchange import Exchange
from recon_stack.ops import alerts, migrations
from recon_stack.ops.replication import Replica, run_failover_check


def _ledger_with_book():
    ledger = Ledger(":memory:")
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("alice")
    ex.fund_platform("USDT", "10000", "0xALERT_GENESIS")
    ex.sim_deposit("alice", "USDT", "500", "0xALERT_DEP")
    ex.sim_confirm("0xALERT_DEP", 12)
    return ledger, ex


class Alerts(unittest.TestCase):
    def test_healthy_book_has_no_critical_alerts(self):
        ledger, _ = _ledger_with_book()
        found = alerts.evaluate(ledger)
        self.assertEqual([a for a in found if a["severity"] == alerts.CRITICAL], [])

    def test_default_por_salt_is_flagged(self):
        ledger, _ = _ledger_with_book()
        rules = {a["rule"] for a in alerts.evaluate(ledger)}
        self.assertIn("por_salt_default", rules)

    def test_insolvency_is_critical_and_quantified(self):
        ledger, ex = _ledger_with_book()
        # credit a user against an account that is not in the custody set:
        # liabilities go up, hot+cold does not, so we are short on paper
        ex.ledger.post("adjustment", "bad", "adj:bad", [
            {"account": ex.ledger.account_type_id("USDT", "insurance"), "direction": "D", "amount": 20000 * 10**6,
             "currency": "USDT"},
            {"account": ex.ledger.account_id("alice", "USDT", "user"), "direction": "C", "amount": 20000 * 10**6,
             "currency": "USDT"},
        ])
        found = alerts.evaluate(ledger)
        critical = [a for a in found if a["rule"] == "solvency_negative"]
        self.assertEqual(len(critical), 1)
        self.assertGreater(critical[0]["detail"]["shortfall"], 0)

    def test_aged_open_diff_escalates(self):
        ledger, ex = _ledger_with_book()
        ex.open_ticket(2, "single_sided", internal_ref="x", amount_delta=1, currency="USDT")
        with ledger.tx():
            ledger.conn.execute("UPDATE diff_ticket SET opened_at = '2026-01-01T00:00:00+00:00'")
        found = alerts.evaluate(ledger)
        self.assertEqual([a["severity"] for a in found if a["rule"] == "open_diff_aged"], [alerts.CRITICAL])

    def test_stale_chain_and_lag_rules(self):
        ledger, _ = _ledger_with_book()
        found = alerts.evaluate(ledger, chain_age_s=7200)
        self.assertIn("chain_data_stale", {a["rule"]: a["severity"] for a in found})
        self.assertEqual([a["severity"] for a in found if a["rule"] == "chain_data_stale"], [alerts.CRITICAL])


class Migrations(unittest.TestCase):
    def test_fresh_database_reaches_target_and_is_idempotent(self):
        ledger = Ledger(":memory:")
        first = migrations.migrate(ledger)
        self.assertTrue(first["up_to_date"])
        second = migrations.migrate(ledger)
        self.assertEqual(second["applied"], [])
        self.assertTrue(migrations.verify(ledger)[0])

    def test_editing_an_applied_migration_is_detected(self):
        ledger = Ledger(":memory:")
        migrations.migrate(ledger)
        original = migrations.MIGRATIONS[0]
        migrations.MIGRATIONS[0] = (original[0], original[1], original[2] + " -- sneaky edit")
        try:
            with self.assertRaises(RuntimeError):
                migrations.migrate(ledger)
        finally:
            migrations.MIGRATIONS[0] = original


class Replication(unittest.TestCase):
    def test_replica_catches_up_and_digest_matches(self):
        primary = Ledger(":memory:")
        ex = Exchange(primary)
        ex.bootstrap()
        ex.create_user("bob")
        ex.fund_platform("USDT", "1000", "0xREPL_GENESIS")
        for i in range(5):
            ex.sim_deposit("bob", "USDT", str(10 + i), f"0xREPL{i}")
            ex.sim_confirm(f"0xREPL{i}", 12)
        replica = Replica(":memory:")
        info = replica.sync_from(primary)
        self.assertEqual(info["lag"], 0)
        self.assertEqual(replica.state_digest(), Replica.state_digest_of(primary))
        ex.sim_deposit("bob", "USDT", "7", "0xREPL_AFTER")
        ex.sim_confirm("0xREPL_AFTER", 12)
        self.assertGreater(replica.lag(primary), 0)
        replica.sync_from(primary)
        self.assertEqual(replica.state_digest(), Replica.state_digest_of(primary))

    def test_failover_kills_the_primary_and_promotes(self):
        report = run_failover_check(seed_journals=5, flooded=8, die_after=4)
        self.assertEqual(report["failover"]["primary_died_with_exit_code"], 9)
        self.assertEqual(report["failover"]["final_lag"], 0)
        self.assertTrue(report["failover"]["digest_equal"])
        self.assertTrue(report["failover"]["promoted_checks"]["ok"])
        self.assertTrue(report["failover"]["post_promotion_checks"]["ok"])
        self.assertTrue(report["ok"], report)


if __name__ == "__main__":
    unittest.main()

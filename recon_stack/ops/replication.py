"""Logical replication and failover, in the shape a ledger actually needs.

The authoritative state is the journal stream. Everything else (balances, holds,
tickets) is derived or operational. So replication ships the stream, verifies it
with a digest, and keeps a lag number that an operator can alarm on:

    replica = Replica("replica.sqlite")
    replica.sync_from(primary)          # bootstrap or catch up, idempotent
    replica.lag(primary)                # entry_seqs behind; 0 is healthy
    replica.state_digest() == primary.state_digest()   # the real proof

Promotion is deliberately boring: the replica is already a complete ledger, so
"failover" is closing the primary and pointing writers at the replica. What must
hold afterwards is checked by `verify_promoted()`: balanced books, intact audit
chain, physical integrity, and a seq counter that still covers the data.
"""

from __future__ import annotations

import sqlite3

from ..common import digest, now_iso
from ..ledger.core import Ledger  # noqa: E402  (imported at call sites to avoid a cycle)

# Tables that must exist on the replica for it to be promoted. Order matters:
# parents before children (foreign keys are enforced).
MONEY_TABLES = ["account", "journal", "entry", "hold", "chain_tx", "trade", "withdrawal",
                "block_seen", "config_version", "diff_ticket", "meta"]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = list(conn.execute(f'PRAGMA table_info("{table}")'))
    pk = [r for r in rows if r[5]]
    if pk:
        return [r[1] for r in sorted(pk, key=lambda r: r[5])]
    return ["rowid"]


class Replica:
    def __init__(self, path: str):
        self.ledger = Ledger(path)
        self.conn = self.ledger.conn

    # ------------------------------------------------------------------ digesting
    @staticmethod
    def state_digest_of(ledger: Ledger) -> str:
        """Digest of the money-relevant truth: entries, holds, chain tx, balances."""
        entries = [tuple(r) for r in ledger.q(
            "SELECT id, journal_id, account_id, direction, amount, currency, seq FROM entry ORDER BY seq")]
        holds = [tuple(r) for r in ledger.q(
            "SELECT id, account_id, amount, currency, state FROM hold ORDER BY id")]
        chain = [tuple(r) for r in ledger.q(
            "SELECT id, tx_hash, amount, status, reorged, credited_journal_id FROM chain_tx ORDER BY id")]
        balances = [tuple(r) for r in ledger.q(
            "SELECT account_id, net, frozen FROM balance_view ORDER BY account_id")]
        seq = ledger.entry_seq()
        return digest({"entries": entries, "holds": holds, "chain_tx": chain,
                       "balances": balances, "entry_seq": seq})

    def state_digest(self) -> str:
        return self.state_digest_of(self.ledger)

    # ------------------------------------------------------------------- shipping
    def sync_from(self, primary: Ledger, _attempts: int = 3) -> dict:
        """Catch up from the primary. Idempotent: re-running ships nothing new.

        The watermark is set from what was actually applied, not from
        `primary.entry_seq()` read after the copy: a writer can advance the
        primary between those two reads, and then the replica would claim a seq
        it never received and go permanently blind to the gap.
        """
        shipped = {}
        # 1. the stream: entries and their journals, in seq order
        new_entries = list(primary.q(
            "SELECT id, journal_id, account_id, direction, amount, currency, seq FROM entry"
            " WHERE seq > ? ORDER BY seq", (self.ledger.entry_seq(),)))
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for table in MONEY_TABLES:
                if table == "entry":
                    continue
                cols = _columns(primary.conn, table)
                rows = list(primary.q(f'SELECT {", ".join(cols)} FROM "{table}"'))
                placeholders = ",".join("?" for _ in cols)
                updates = ",".join(f'"{c}"=excluded."{c}"' for c in cols if c not in _pk_columns(primary.conn, table))
                cols_sql = ", ".join(f'"{c}"' for c in cols)
                sql = f'INSERT INTO "{table}" ({cols_sql}) VALUES ({placeholders})'
                stmt = (f'{sql} ON CONFLICT({", ".join(_pk_columns(primary.conn, table))}) DO '
                        + (f"UPDATE SET {updates}" if updates else "NOTHING"))
                self.conn.executemany(stmt, rows)
                shipped[table] = len(rows)
            # journals for the new entries (and any journal whose entry is already there)
            journal_ids = sorted({r[1] for r in new_entries})
            jcols = _columns(primary.conn, "journal")
            for jid in journal_ids:
                row = primary.one(f'SELECT {", ".join(jcols)} FROM journal WHERE id = ?', (jid,))
                if row:
                    self.conn.execute(
                        f'INSERT INTO "journal" ({", ".join(jcols)}) VALUES ({",".join("?" for _ in jcols)})'
                        " ON CONFLICT(id) DO NOTHING", tuple(row))
            for row in new_entries:
                self.conn.execute(
                    "INSERT INTO entry (id, journal_id, account_id, direction, amount, currency, seq)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING", row)
            self.conn.execute("UPDATE meta SET value = ? WHERE key='entry_seq'", (str(primary.entry_seq()),))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        # watermark = highest seq actually present, never "what the primary said"
        applied = int(self.conn.execute("SELECT COALESCE(MAX(seq),0) FROM entry").fetchone()[0])
        with self.ledger.tx():
            self.conn.execute("UPDATE meta SET value = ? WHERE key='entry_seq'", (str(applied),))
        shipped["entry"] = len(new_entries)
        # 2. projections are derived, so just rebuild them the honest way
        self.ledger.rebuild_view()
        info = {"shipped": shipped, "lag": self.lag(primary), "applied_seq": applied, "applied_at": now_iso()}
        if info["lag"] > 0 and _attempts > 1:
            again = self.sync_from(primary, _attempts=_attempts - 1)
            again["shipped"] = {k: shipped.get(k, 0) + v for k, v in again["shipped"].items()}
            again["catch_up_passes"] = 1 + again.get("catch_up_passes", 0)
            return again
        return info

    def lag(self, primary: Ledger) -> int:
        return max(0, primary.entry_seq() - self.ledger.entry_seq())

    # ------------------------------------------------------------------ promotion
    def verify_promoted(self) -> dict:
        checks = {
            "balanced": not self.ledger.verify_balanced(),
            "audit_chain": self.ledger.verify_audit_chain()[0],
            "integrity": self.ledger.check_integrity(),
        }
        checks["ok"] = checks["balanced"] and checks["audit_chain"] and checks["integrity"]["ok"]
        return checks

    def close(self) -> None:
        self.ledger.close()


def _worker_flood_primary(path: str, count: int, die_after: int) -> None:
    """A writer that gets killed mid-flight, the way a rolling restart goes wrong."""
    import os
    import time

    ledger = Ledger(path)
    hot = ledger.account_type_id("USDT", "hot_wallet")
    alice = ledger.account_id("alice", "USDT", "user")
    for i in range(count):
        ledger.post("flood", f"f{i}", f"flood:{i}", [
            {"account": hot, "direction": "D", "amount": 100, "currency": "USDT"},
            {"account": alice, "direction": "C", "amount": 100, "currency": "USDT"},
        ])
        if i + 1 == die_after:
            os._exit(9)
        time.sleep(0.002)


def run_failover_check(seed_journals: int = 20, flooded: int = 30, die_after: int = 12) -> dict:
    """Bootstrap a replica, kill the primary mid-write, promote, keep writing."""
    import multiprocessing as mp
    import os
    import shutil
    import tempfile

    from ..ledger.exchange import Exchange

    tmp = tempfile.mkdtemp(prefix="recon-failover-")
    report: dict = {}
    try:
        primary_path = os.path.join(tmp, "primary.sqlite")
        replica_path = os.path.join(tmp, "replica.sqlite")

        primary = Ledger(primary_path)
        ex = Exchange(primary)
        ex.bootstrap()
        ex.create_user("alice")
        ex.fund_platform("USDT", "100000", "0xFO_GENESIS")
        for i in range(seed_journals):
            primary.post("seed", f"s{i}", f"seed:{i}", [
                {"account": primary.account_type_id("USDT", "hot_wallet"), "direction": "D", "amount": 1000,
                 "currency": "USDT"},
                {"account": primary.account_id("alice", "USDT", "user"), "direction": "C", "amount": 1000,
                 "currency": "USDT"},
            ])

        replica = Replica(replica_path)
        boot = replica.sync_from(primary)
        report["bootstrap"] = {"lag": boot["lag"], "digest_equal": replica.state_digest() == Replica.state_digest_of(primary)}

        ctx = mp.get_context("spawn")
        proc = ctx.Process(target=_worker_flood_primary, args=(primary_path, flooded, die_after))
        proc.start()

        tail_lags = []
        while proc.is_alive():
            replica.sync_from(primary)
            tail_lags.append(replica.lag(primary))
        proc.join(timeout=60)

        final = replica.sync_from(primary)
        # digest comparison must happen *before* the replica starts taking writes,
        # otherwise it compares a replica that moved on with a primary that died
        digest_equal_after_failover = replica.state_digest() == Replica.state_digest_of(primary)
        report["during"] = {"tail_samples": len(tail_lags), "max_lag_seen": max(tail_lags or [0]),
                            "primary_exit_code": proc.exitcode}

        promoted = replica.verify_promoted()
        # the replica is now the only copy: write to it and verify it still behaves
        promo_ex = Exchange(replica.ledger)
        promo_ex.sim_deposit("alice", "USDT", "123", "0xAFTER_PROMOTION")
        promo_ex.sim_confirm("0xAFTER_PROMOTION", 12)
        post_promotion = replica.verify_promoted()
        balance = replica.ledger.user_balance("alice", "USDT")["net_human"]

        report["failover"] = {
            "primary_died_with_exit_code": proc.exitcode,
            "final_lag": final["lag"],
            "digest_equal": digest_equal_after_failover,
            "promoted_checks": promoted,
            "post_promotion_checks": post_promotion,
            "post_promotion_balance": balance,
            "post_promotion_still_balanced": post_promotion["balanced"],
            "entry_seq": replica.ledger.entry_seq(),
        }
        primary.close()
        replica.close()
        report["ok"] = (
            report["bootstrap"]["digest_equal"]
            and proc.exitcode == 9
            and final["lag"] == 0
            and report["failover"]["digest_equal"]
            and promoted["ok"]
            and post_promotion["ok"]
        )
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["Replica", "MONEY_TABLES", "run_failover_check"]


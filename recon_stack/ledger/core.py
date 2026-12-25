"""Ledger core: accounts, journals (double entry), holds, projections, audit chain."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..common import chain_hash, digest, from_atomic, new_id, notional, now_iso, to_atomic
from ..ops import metrics

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

DIRECTIONS = ("D", "C")

# How long a writer waits for the write lock before giving up, and how many times
# the application retries on top of that. SQLite serialises writers; a ledger has
# no business being surprised by that.
BUSY_TIMEOUT_MS = 5000
LOCK_RETRIES = 6


class LedgerError(Exception):
    pass


class UnbalancedJournal(LedgerError):
    pass


class Ledger:
    """Thin, explicit wrapper over SQLite. One writer, many readers."""

    def __init__(self, path: str = ":memory:", busy_timeout_ms: int = BUSY_TIMEOUT_MS,
                 check_same_thread: bool = True):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=busy_timeout_ms / 1000.0,
                                    check_same_thread=check_same_thread)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        if path != ":memory:":
            # WAL: readers never block the writer; synchronous=FULL: a committed
            # journal survives a hard kill, not just a clean shutdown.
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = FULL")
        else:
            self.conn.execute("PRAGMA journal_mode = MEMORY")
        self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        with self.tx():
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('entry_seq', '0')")

    # ------------------------------------------------------------------ helpers
    def close(self) -> None:
        self.conn.close()

    def _retry(self, fn):
        """Retry on SQLite lock contention. The barrier is real; make waiting explicit."""
        last: Exception | None = None
        for attempt in range(LOCK_RETRIES):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "locked" not in msg and "busy" not in msg:
                    raise
                last = exc
                time.sleep(0.02 * (2**attempt))
        raise last  # type: ignore[misc]

    @contextmanager
    def tx(self):
        """Write transaction. Nested calls join the outer one instead of committing it."""
        started = not self.conn.in_transaction
        if started:
            self._retry(lambda: self.conn.execute("BEGIN IMMEDIATE"))
        try:
            yield self.conn
        except BaseException:
            if started and self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        else:
            if started and self.conn.in_transaction:
                self._retry(lambda: self.conn.execute("COMMIT"))

    def check_integrity(self) -> dict:
        """Durability check: physical integrity, foreign keys, and the seq counter."""
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk = list(self.conn.execute("PRAGMA foreign_key_check"))
        max_seq = int(self.scalar("SELECT COALESCE(MAX(seq),0) FROM entry", default=0))
        counter = self.entry_seq()
        return {
            "integrity": integrity,
            "foreign_key_violations": len(fk),
            "entry_max_seq": max_seq,
            "entry_seq_counter": counter,
            "counter_ahead_of_data": counter >= max_seq,
            "ok": integrity == "ok" and not fk and counter >= max_seq,
        }

    def q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params: tuple = (), default=0):
        row = self.conn.execute(sql, params).fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]

    # ----------------------------------------------------------------- accounts
    def create_account(self, user_id: str | None, currency: str, type_: str = "user") -> str:
        existing = self.one(
            "SELECT id FROM account WHERE user_id IS ? AND currency = ? AND type = ?",
            (user_id, currency, type_),
        )
        if existing:
            return existing["id"]
        acc = new_id("acc")
        with self.tx():
            self.conn.execute(
                "INSERT INTO account(id, user_id, currency, type, created_at) VALUES (?,?,?,?,?)",
                (acc, user_id, currency, type_, now_iso()),
            )
            self.conn.execute(
                "INSERT INTO balance_view(account_id, net, frozen, available, version) VALUES (?,0,0,0,0)",
                (acc,),
            )
        return acc

    def account_id(self, user_id: str, currency: str, type_: str = "user") -> str:
        row = self.one(
            "SELECT id FROM account WHERE user_id IS ? AND currency = ? AND type = ?",
            (user_id, currency, type_),
        )
        if not row:
            raise LedgerError(f"no account for user={user_id} currency={currency} type={type_}")
        return row["id"]

    def account_type_id(self, currency: str, type_: str) -> str:
        return self.account_id(None, currency, type_)

    # ----------------------------------------------------------------- journals
    def post(
        self,
        biz_type: str,
        biz_id: str,
        idem_key: str,
        lines: list[dict],
        actor: str = "system",
        ts: str | None = None,
    ) -> tuple[str, bool]:
        """Post one balanced journal.

        lines: [{"account": <account_id>, "direction": "D"|"C", "amount": int_atomic, "currency": "USDT"}]

        Returns (journal_id, created). Re-posting the same idem_key returns the
        original journal and creates nothing: the UNIQUE index is the guarantee,
        not a check-then-insert in application code.
        """
        if not lines:
            raise UnbalancedJournal("journal must have at least one entry")
        per_ccy: dict[str, int] = {}
        for ln in lines:
            if ln["direction"] not in DIRECTIONS:
                raise UnbalancedJournal(f"bad direction {ln['direction']!r}")
            amount = int(ln["amount"])
            if amount <= 0:
                raise UnbalancedJournal(f"entry amount must be > 0, got {amount}")
            sign = 1 if ln["direction"] == "D" else -1
            per_ccy[ln["currency"]] = per_ccy.get(ln["currency"], 0) + sign * amount
        bad = {c: v for c, v in per_ccy.items() if v != 0}
        if bad:
            raise UnbalancedJournal(
                "debits must equal credits per currency; imbalance " + ", ".join(f"{c}:{v}" for c, v in bad.items())
            )
        ts = ts or now_iso()
        jid = new_id("jrnl")
        started = time.perf_counter()
        with self.tx():
            row = self.conn.execute("SELECT id FROM journal WHERE idem_key = ?", (idem_key,)).fetchone()
            if row:
                return row["id"], False
            self.conn.execute(
                "INSERT INTO journal(id, biz_type, biz_id, idem_key, status, created_at) VALUES (?,?,?,?,'sealed',?)",
                (jid, biz_type, biz_id, idem_key, ts),
            )
            seq = int(self.scalar("SELECT value FROM meta WHERE key='entry_seq'", default=0))
            for ln in lines:
                seq += 1
                self.conn.execute(
                    "INSERT INTO entry(id, journal_id, account_id, direction, amount, currency, seq)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (new_id("ent"), jid, ln["account"], ln["direction"], int(ln["amount"]), ln["currency"], seq),
                )
            self.conn.execute("UPDATE meta SET value = ? WHERE key='entry_seq'", (str(seq),))
            # projection and entries commit together: a crash can never leave a
            # journal on disk with a stale balance view next to it
            for acc in {ln["account"] for ln in lines}:
                self._refresh_view(acc)
        self.audit(actor, "journal.post", jid, {"biz_type": biz_type, "biz_id": biz_id, "lines": lines})
        metrics.observe("ledger_post_seconds", time.perf_counter() - started, biz_type=biz_type)
        metrics.inc("ledger_journal_posted_total", biz_type=biz_type)
        metrics.inc("ledger_entry_posted_total", len(lines))
        return jid, True

    def verify_balanced(self) -> list[dict]:
        """Re-derive balance for every journal straight from entries."""
        rows = self.q(
            "SELECT journal_id, currency,"
            " SUM(CASE WHEN direction='D' THEN amount ELSE -amount END) AS delta"
            " FROM entry GROUP BY journal_id, currency HAVING delta != 0"
        )
        return [dict(r) for r in rows]

    def entry_seq(self) -> int:
        return int(self.scalar("SELECT value FROM meta WHERE key='entry_seq'", default=0))

    def journals(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM journal ORDER BY created_at, id")

    def journal_with_lines(self, jid: str) -> dict:
        j = self.one("SELECT * FROM journal WHERE id = ?", (jid,))
        if not j:
            raise LedgerError(f"no journal {jid}")
        lines = self.q("SELECT * FROM entry WHERE journal_id = ? ORDER BY seq", (jid,))
        return {"journal": dict(j), "entries": [dict(r) for r in lines]}

    # -------------------------------------------------------------------- holds
    def hold(self, account_id: str, amount: int, biz_id: str, currency: str | None = None) -> str:
        ccy = currency or self.one("SELECT currency FROM account WHERE id = ?", (account_id,))["currency"]
        if amount <= 0:
            raise LedgerError("hold amount must be > 0")
        hid = new_id("hold")
        ts = now_iso()
        with self.tx():
            self.conn.execute(
                "INSERT INTO hold(id, account_id, amount, currency, biz_id, state, created_at, updated_at)"
                " VALUES (?,?,?,?,?,'held',?,?)",
                (hid, account_id, int(amount), ccy, biz_id, ts, ts),
            )
        self._refresh_view(account_id)
        return hid

    def _close_hold(self, hold_id: str, state: str) -> sqlite3.Row:
        row = self.one("SELECT * FROM hold WHERE id = ?", (hold_id,))
        if not row:
            raise LedgerError(f"no hold {hold_id}")
        if row["state"] != "held":
            return row  # idempotent: closing twice is a no-op
        with self.tx():
            self.conn.execute("UPDATE hold SET state = ?, updated_at = ? WHERE id = ?", (state, now_iso(), hold_id))
        self._refresh_view(row["account_id"])
        return self.one("SELECT * FROM hold WHERE id = ?", (hold_id,))

    def release_hold(self, hold_id: str) -> sqlite3.Row:
        return self._close_hold(hold_id, "released")

    def capture_hold(self, hold_id: str) -> sqlite3.Row:
        return self._close_hold(hold_id, "captured")

    def dangling_holds(self, older_than_seconds: int = 1800, now_ts: str | None = None) -> list[sqlite3.Row]:
        from datetime import datetime, timedelta, timezone

        now_dt = datetime.fromisoformat(now_ts) if now_ts else datetime.now(timezone.utc)
        cutoff = (now_dt - timedelta(seconds=older_than_seconds)).replace(microsecond=0).isoformat()
        return self.q("SELECT * FROM hold WHERE state='held' AND created_at <= ?", (cutoff,))

    # -------------------------------------------------------------- projections
    def _net(self, account_id: str) -> int:
        return int(
            self.scalar(
                "SELECT COALESCE(SUM(CASE WHEN direction='C' THEN amount ELSE -amount END),0)"
                " FROM entry WHERE account_id = ?",
                (account_id,),
                0,
            )
        )

    def _frozen(self, account_id: str) -> int:
        return int(
            self.scalar(
                "SELECT COALESCE(SUM(amount),0) FROM hold WHERE account_id = ? AND state='held'",
                (account_id,),
                0,
            )
        )

    def _refresh_view(self, account_id: str) -> None:
        net = self._net(account_id)
        frozen = self._frozen(account_id)
        with self.tx():
            row = self.one("SELECT version FROM balance_view WHERE account_id = ?", (account_id,))
            version = (row["version"] + 1) if row else 1
            self.conn.execute(
                "INSERT INTO balance_view(account_id, net, frozen, available, version) VALUES (?,?,?,?,?)"
                " ON CONFLICT(account_id) DO UPDATE SET net=excluded.net, frozen=excluded.frozen,"
                " available=excluded.available, version=excluded.version",
                (account_id, net, frozen, net - frozen, version),
            )

    def rebuild_view(self) -> int:
        """Recompute the projection from entries + holds. Never reads the old view."""
        accounts = [r["id"] for r in self.q("SELECT id FROM account")]
        with self.tx():
            self.conn.execute("DELETE FROM balance_view")
        for acc in accounts:
            self._refresh_view(acc)
        return len(accounts)

    def view_rows(self) -> dict[str, dict]:
        return {r["account_id"]: dict(r) for r in self.q("SELECT * FROM balance_view")}

    def balance(self, account_id: str) -> dict:
        row = self.one(
            "SELECT v.*, a.currency FROM balance_view v JOIN account a ON a.id = v.account_id WHERE v.account_id = ?",
            (account_id,),
        )
        if not row:
            raise LedgerError(f"no view for account {account_id}")
        ccy = row["currency"]
        return {
            "account_id": account_id,
            "currency": ccy,
            "net": row["net"],
            "frozen": row["frozen"],
            "available": row["available"],
            "net_human": from_atomic(row["net"], ccy),
            "available_human": from_atomic(row["available"], ccy),
        }

    def user_balance(self, user_id: str, currency: str) -> dict:
        return self.balance(self.account_id(user_id, currency))

    # -------------------------------------------------------------------- audit
    def audit(self, actor: str, action: str, target: str, payload) -> str:
        prev = self.scalar("SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1", default="")
        payload_digest = digest(payload)
        h = chain_hash(prev, {"actor": actor, "action": action, "target": target, "payload_digest": payload_digest})
        with self.tx():
            self.conn.execute(
                "INSERT INTO audit_log(actor, action, target, payload_digest, prev_hash, hash, ts)"
                " VALUES (?,?,?,?,?,?,?)",
                (actor, action, target, payload_digest, prev, h, now_iso()),
            )
        return h

    def verify_audit_chain(self) -> tuple[bool, str]:
        prev = ""
        for row in self.q("SELECT * FROM audit_log ORDER BY seq"):
            if row["prev_hash"] != prev:
                return False, f"broken link at seq={row['seq']}"
            expected = chain_hash(
                prev,
                {
                    "actor": row["actor"],
                    "action": row["action"],
                    "target": row["target"],
                    "payload_digest": row["payload_digest"],
                },
            )
            if expected != row["hash"]:
                return False, f"payload tampered at seq={row['seq']}"
            prev = row["hash"]
        return True, "ok"

    # ------------------------------------------------------------------- config
    def set_config(self, name: str, version: int, value, effective_from: str) -> None:
        import json

        with self.tx():
            self.conn.execute(
                "INSERT OR REPLACE INTO config_version(id, name, version, value, effective_from) VALUES (?,?,?,?,?)",
                (new_id("cfg"), name, version, json.dumps(value), effective_from),
            )

    def config_at(self, name: str, ts: str):
        """Historical config, not current config: this is the classic reconciliation trap."""
        import json

        row = self.one(
            "SELECT * FROM config_version WHERE name = ? AND effective_from <= ? ORDER BY version DESC LIMIT 1",
            (name, ts),
        )
        return json.loads(row["value"]) if row else None

    def config_current(self, name: str):
        import json

        row = self.one("SELECT * FROM config_version WHERE name = ? ORDER BY version DESC LIMIT 1", (name,))
        return json.loads(row["value"]) if row else None


__all__ = ["Ledger", "LedgerError", "UnbalancedJournal", "to_atomic", "from_atomic", "notional"]

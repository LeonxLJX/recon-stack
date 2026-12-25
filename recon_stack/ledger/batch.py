"""Group-commit writer: one fsync per batch instead of one per journal.

Why this exists and what it does not change
-------------------------------------------
`synchronous=FULL` means one durable flush per commit, which is why a single
writer tops out near 220 journals/s on a spinning-laptop SSD. A real book does
not care about the flush count; it cares that **no committed journal is lost**.
Group commit keeps that guarantee and only changes the batching:

    with BatchWriter(ledger, batch_size=250) as bw:
        for item in stream:            # validated one by one, exactly like post()
            bw.add(...)
    # at the end: bw.flush() -> every accepted journal is durable, or none is

Rules this module refuses to break, because "faster" is not a reason:

  * A batch is all-or-nothing. A crash mid-batch loses the whole batch, never a
    prefix of it — the entries and the projection still commit together.
  * Idempotency is unchanged: the UNIQUE index on `idem_key` still decides, and a
    duplicate inside a batch returns the original journal id instead of a second
    one.
  * Validation happens per journal *before* it is buffered, so a malformed
    journal raises at `add()` and never reaches the batch.
  * Balances are refreshed once per touched account per batch, not once per
    journal — the projection is still derived from entries, never from a delta
    accumulated in Python.
"""

from __future__ import annotations

import time

from ..common import new_id, now_iso
from ..ops import metrics
from .core import DIRECTIONS, Ledger, UnbalancedJournal

DEFAULT_BATCH = 250


class BatchWriter:
    def __init__(self, ledger: Ledger, batch_size: int = DEFAULT_BATCH, actor: str = "batch"):
        self.ledger = ledger
        self.batch_size = max(1, int(batch_size))
        self.actor = actor
        self._pending: list[dict] = []
        self._durability_flushes = 0
        self._journals_written = 0

    # ------------------------------------------------------------------ context
    def __enter__(self) -> "BatchWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.flush()
        self._pending.clear()

    # -------------------------------------------------------------------- input
    def add(self, biz_type: str, biz_id: str, idem_key: str, lines: list[dict],
            ts: str | None = None) -> int:
        """Validate and buffer one journal. Returns how many are pending."""
        self._validate(lines)
        self._pending.append({"biz_type": biz_type, "biz_id": biz_id, "idem_key": idem_key,
                              "lines": lines, "ts": ts or now_iso()})
        if len(self._pending) >= self.batch_size:
            self.flush()
        return len(self._pending)

    # ------------------------------------------------------------------- output
    def flush(self) -> dict:
        if not self._pending:
            return {"journals": 0, "created": 0, "duplicates": 0, "entries": 0, "elapsed_s": 0.0}
        started = time.perf_counter()
        pending, self._pending = self._pending, []
        conn = self.ledger.conn
        created = 0
        duplicates = 0
        entries = 0
        touched: set[str] = set()

        with self.ledger.tx():                      # one BEGIN IMMEDIATE, one fsync
            seq = int(self.ledger.scalar("SELECT value FROM meta WHERE key='entry_seq'", default=0))
            for item in pending:
                row = conn.execute("SELECT id FROM journal WHERE idem_key = ?",
                                   (item["idem_key"],)).fetchone()
                if row:
                    duplicates += 1
                    continue
                jid = new_id("jrnl")
                conn.execute(
                    "INSERT INTO journal(id, biz_type, biz_id, idem_key, status, created_at)"
                    " VALUES (?,?,?,?,'sealed',?)",
                    (jid, item["biz_type"], item["biz_id"], item["idem_key"], item["ts"]),
                )
                for ln in item["lines"]:
                    seq += 1
                    conn.execute(
                        "INSERT INTO entry(id, journal_id, account_id, direction, amount, currency, seq)"
                        " VALUES (?,?,?,?,?,?,?)",
                        (new_id("ent"), jid, ln["account"], ln["direction"], int(ln["amount"]),
                         ln["currency"], seq),
                    )
                    touched.add(ln["account"])
                created += 1
                entries += len(item["lines"])
            conn.execute("UPDATE meta SET value = ? WHERE key='entry_seq'", (str(seq),))
            for acc in touched:
                self.ledger._refresh_view(acc)      # projection read from entries, not from a delta

        elapsed = time.perf_counter() - started
        self._durability_flushes += 1
        self._journals_written += created
        metrics.observe("ledger_batch_seconds", elapsed, batch=str(len(pending)))
        metrics.inc("ledger_batch_flushes_total")
        metrics.inc("ledger_journal_posted_total", created, biz_type="batch")
        return {"journals": len(pending), "created": created, "duplicates": duplicates,
                "entries": entries, "elapsed_s": round(elapsed, 6)}

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _validate(lines: list[dict]) -> None:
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
                "debits must equal credits per currency; imbalance "
                + ", ".join(f"{c}:{v}" for c, v in bad.items()))


__all__ = ["BatchWriter", "DEFAULT_BATCH"]

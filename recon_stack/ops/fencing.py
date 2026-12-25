"""Single-writer lease with fencing, so a promoted replica and an old primary
cannot both write.

Why a lease and not just "promote and hope"
-------------------------------------------
After failover there is a window where the old primary is alive, believes it is
the primary, and has no idea it was replaced. If it keeps writing, you get two
histories of the same money. Every write therefore carries a **fence**: the
writer must hold an unexpired lease on the book, and the lease check happens
inside the same transaction as the write.

What this guarantees, precisely
-------------------------------
* Two writers cannot both hold the lease: acquiring is `BEGIN IMMEDIATE`, so the
  race is serialised by the database, not by timing luck.
* A writer that lost the lease (expired, or superseded) is refused **before** it
  inserts anything, so the refusal is cheap and cannot half-apply.
* The window is bounded by the TTL: worst case, an old primary can write for at
  most `ttl_s` after its lease should have expired.

What it does not guarantee: if the fence row lives in a database only the old
primary can see, the old primary is judging itself. Hard fencing needs the lease
row in shared, witness-visible storage (or the ingress refusing its traffic).
That is stated in `docs/runbook.md` rather than implied by code.
"""

from __future__ import annotations

import time

from ..common import now_iso
from ..ledger.core import Ledger, LedgerError

LEASE_TABLE = """
CREATE TABLE IF NOT EXISTS lease (
  book        TEXT PRIMARY KEY,
  holder      TEXT NOT NULL,
  epoch       INTEGER NOT NULL,
  acquired_at REAL NOT NULL,
  expires_at  REAL NOT NULL
);
"""


class FencedOut(LedgerError):
    """This writer no longer has the right to write."""


def _ensure_table(ledger: Ledger) -> None:
    ledger.conn.executescript(LEASE_TABLE)


def current(ledger: Ledger, book: str = "main") -> dict | None:
    _ensure_table(ledger)
    row = ledger.one("SELECT * FROM lease WHERE book = ?", (book,))
    return dict(row) if row else None


def acquire(ledger: Ledger, holder: str, ttl_s: float = 60.0, book: str = "main",
            now: float | None = None) -> dict:
    """Take the lease, or raise. Returns {epoch, expires_at, previous_holder}."""
    now = time.time() if now is None else now
    _ensure_table(ledger)
    with ledger.tx():                       # BEGIN IMMEDIATE: the race is serialised here
        row = ledger.one("SELECT * FROM lease WHERE book = ?", (book,))
        if row and row["expires_at"] > now and row["holder"] != holder:
            raise FencedOut(
                f"book {book} is leased to {row['holder']} until {row['expires_at']:.0f} "
                f"(epoch {row['epoch']}); refusing to hand it to {holder}")
        epoch = (int(row["epoch"]) + 1) if row else 1
        ledger.conn.execute(
            "INSERT INTO lease(book, holder, epoch, acquired_at, expires_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(book) DO UPDATE SET holder=excluded.holder, epoch=excluded.epoch,"
            " acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
            (book, holder, epoch, now, now + ttl_s),
        )
    return {"book": book, "holder": holder, "epoch": epoch, "expires_at": now + ttl_s,
            "previous_holder": row["holder"] if row else None}


def assert_writable(ledger: Ledger, holder: str, epoch: int | None = None, book: str = "main",
                    now: float | None = None) -> dict:
    """Raise unless `holder` still holds an unexpired lease of at least `epoch`."""
    now = time.time() if now is None else now
    row = current(ledger, book)
    if not row:
        raise FencedOut(f"book {book} has no lease; acquire one before writing")
    if row["holder"] != holder:
        raise FencedOut(f"book {book} is leased to {row['holder']}, not {holder}")
    if row["expires_at"] <= now:
        raise FencedOut(f"lease for {holder} expired at {row['expires_at']:.0f}")
    if epoch is not None and int(row["epoch"]) < int(epoch):
        raise FencedOut(f"stale fence: holder epoch {row['epoch']} < required {epoch}")
    return row


class FencedLedger:
    """Ledger wrapper: the fence is checked inside the write transaction itself."""

    def __init__(self, ledger: Ledger, holder: str, epoch: int, book: str = "main"):
        self.ledger = ledger
        self.holder = holder
        self.epoch = epoch
        self.book = book
        self.refused = 0

    def post(self, *args, **kwargs):
        with self.ledger.tx():              # nested: post() joins this transaction
            assert_writable(self.ledger, self.holder, self.epoch, self.book)
            return self.ledger.post(*args, **kwargs)

    def batch(self, batch_size: int = 250):
        from ..ledger.batch import BatchWriter

        writer = BatchWriter(self.ledger, batch_size=batch_size, actor=f"fenced:{self.holder}")
        original_flush = writer.flush

        def fenced_flush():
            with self.ledger.tx():
                assert_writable(self.ledger, self.holder, self.epoch, self.book)
                return original_flush()

        writer.flush = fenced_flush  # type: ignore[method-assign]
        return writer

    def audit(self, *args, **kwargs):
        with self.ledger.tx():
            assert_writable(self.ledger, self.holder, self.epoch, self.book)
            return self.ledger.audit(*args, **kwargs)


__all__ = ["acquire", "assert_writable", "current", "FencedLedger", "FencedOut", "LEASE_TABLE"]

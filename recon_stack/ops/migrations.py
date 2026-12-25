"""Schema migrations with checksums, because "the schema just changed" is how
a ledger loses a column at 03:00.

Every applied migration is recorded with the sha256 of its own SQL. Re-running is
a no-op; editing an *already applied* migration is an error, not a silent drift.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from ..common import now_iso

if TYPE_CHECKING:  # ledger.core imports ops.metrics, so keep this out of the runtime graph
    from ..ledger.core import Ledger

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migration (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  checksum   TEXT NOT NULL,
  applied_at TEXT NOT NULL
);
"""

# Ordered. Each statement must be safe to run twice: production databases are
# never at exactly the version you assume.
MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "block_seen_for_reorg_detection",
     "CREATE TABLE IF NOT EXISTS block_seen (height INTEGER NOT NULL, block_hash TEXT NOT NULL,"
     " provider TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (height, block_hash, provider));"),
    (2, "chain_tx_block_hash_column",
     "ALTER TABLE chain_tx ADD COLUMN block_hash TEXT;"),
    (3, "chain_tx_provider_column",
     "ALTER TABLE chain_tx ADD COLUMN provider TEXT;"),
]


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.strip().encode("utf-8")).hexdigest()


def migrate(ledger: Ledger) -> dict:
    conn = ledger.conn
    conn.executescript(BASE_SCHEMA)
    applied: list[int] = []
    skipped: list[dict] = []
    for version, name, sql in MIGRATIONS:
        row = ledger.one("SELECT * FROM schema_migration WHERE version = ?", (version,))
        checksum = _checksum(sql)
        if row:
            if row["checksum"] != checksum:
                raise RuntimeError(
                    f"migration {version} ({name}) was edited after being applied: "
                    f"recorded {row['checksum'][:12]}, now {checksum[:12]}")
            continue
        try:
            with ledger.tx():
                conn.execute(sql)
        except Exception as exc:  # noqa: BLE001 - duplicate column = already there
            if "duplicate column" not in str(exc).lower():
                raise
            skipped.append({"version": version, "reason": "column already present"})
        with ledger.tx():
            conn.execute(
                "INSERT INTO schema_migration(version, name, checksum, applied_at) VALUES (?,?,?,?)",
                (version, name, checksum, now_iso()),
            )
        applied.append(version)
    current = int(ledger.scalar("SELECT COALESCE(MAX(version),0) FROM schema_migration", default=0))
    return {"applied": applied, "skipped": skipped, "current_version": current,
            "target_version": MIGRATIONS[-1][0], "up_to_date": current == MIGRATIONS[-1][0]}


def verify(ledger: Ledger) -> tuple[bool, str]:
    for version, name, sql in MIGRATIONS:
        row = ledger.one("SELECT * FROM schema_migration WHERE version = ?", (version,))
        if not row:
            return False, f"migration {version} ({name}) not applied"
        if row["checksum"] != _checksum(sql):
            return False, f"migration {version} ({name}) checksum mismatch"
    return True, "ok"


__all__ = ["migrate", "verify", "MIGRATIONS"]

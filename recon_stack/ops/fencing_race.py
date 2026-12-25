"""Race worker for the lease: must live in the package, not in a test module.

On Windows, `multiprocessing` spawns a fresh interpreter and re-imports the
target function by name. A function defined inside `tests/` is not importable
from the child, which is exactly how "works on my machine" dies in CI.
"""

from __future__ import annotations

import sys

from ..ledger.core import Ledger
from .fencing import FencedOut, acquire


def race_acquire(args) -> tuple[str, bool, int]:
    """Try to take the lease. Returns (holder, won, epoch)."""
    path, holder, result_path = args
    ledger = Ledger(path)
    try:
        with ledger.tx():
            info = acquire(ledger, holder, ttl_s=120)
        won, epoch = True, int(info["epoch"])
    except FencedOut:
        won, epoch = False, 0
    finally:
        ledger.close()
    if result_path:
        with open(result_path, "a", encoding="utf-8") as fh:
            fh.write(f"{holder}:{'won' if won else 'lost'}:{epoch}\n")
    return holder, won, epoch


__all__ = ["race_acquire"]

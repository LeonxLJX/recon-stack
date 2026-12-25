"""Shared primitives: integer money, ids, canonical hashing, hash chain.

Money is stored as integer "atomic" units (1 USDT = 10**6 atomic) so that every
sum is exact. Floats never touch the ledger.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

SCALE = 6
UNIT = 10**SCALE


def to_atomic(value) -> int:
    """Decimal-ish input -> integer atomic units. Rejects sub-atomic precision."""
    if isinstance(value, int):
        return value * UNIT
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid amount: {value!r}") from exc
    scaled = d * UNIT
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount {value!r} has more than {SCALE} decimals")
    return int(scaled)


def from_atomic(atomic: int) -> str:
    """Integer atomic units -> fixed-point decimal string."""
    sign = "-" if atomic < 0 else ""
    atomic = abs(int(atomic))
    return f"{sign}{atomic // UNIT}.{atomic % UNIT:06d}"


def notional(price_atomic: int, qty_atomic: int) -> int:
    """price(6dp) * qty(6dp) -> quote amount in 6dp atomic units, floored once."""
    return price_atomic * qty_atomic // UNIT


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(obj) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def chain_hash(prev_hash: str, payload) -> str:
    """Audit-log link: H(prev_hash + canonical(payload))."""
    h = hashlib.sha256()
    h.update(prev_hash.encode("utf-8"))
    h.update(canonical(payload))
    return h.hexdigest()


def merkle_root(leaves: list[str]) -> str:
    if not leaves:
        return hashlib.sha256(b"").hexdigest()
    level = list(leaves)
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            nxt.append(hashlib.sha256((left + right).encode()).hexdigest())
        level = nxt
    return level[0]


def merkle_path(leaves: list[str], index: int) -> list[dict]:
    """Sibling path for a leaf, root-first-agnostic; each step records side."""
    path: list[dict] = []
    level = list(leaves)
    idx = index
    while len(level) > 1:
        if len(level) % 2 == 1:
            level = level + [level[-1]]
        sibling_idx = idx ^ 1
        path.append({"side": "left" if sibling_idx < idx else "right", "hash": level[sibling_idx]})
        nxt = []
        for i in range(0, len(level), 2):
            nxt.append(hashlib.sha256((level[i] + level[i + 1]).encode()).hexdigest())
        level = nxt
        idx //= 2
    return path


def verify_merkle_path(leaf: str, path: list[dict], root: str) -> bool:
    cur = leaf
    for step in path:
        if step["side"] == "left":
            cur = hashlib.sha256((step["hash"] + cur).encode()).hexdigest()
        else:
            cur = hashlib.sha256((cur + step["hash"]).encode()).hexdigest()
    return cur == root

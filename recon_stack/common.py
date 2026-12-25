"""Shared primitives: integer money, ids, canonical hashing, hash chain.

Money is stored as integer "atomic" units so that every sum is exact. Floats
never touch the ledger.

Each currency carries its own scale, because a currency's precision is a
property of the currency, not of the system:

    USDT/USDC 6 (1 USDT = 10**6 atomic)   -- matches ERC-20 / TRC-20 decimals
    BTC       8 (1 BTC   = 10**8 atomic)   -- satoshi
    ETH      18

Getting this wrong is a classic production bug: an earlier version of this
repo used 6dp for everything, which quietly turned a 2 BTC deposit into
0.02 BTC. `to_atomic`/`from_atomic` now require the currency; the default
(USDT-like 6dp) only exists for tests and for call sites that already know the
currency is a 6dp stablecoin.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

CURRENCY_SCALE = {"USDT": 6, "USDC": 6, "BTC": 8, "ETH": 18}
DEFAULT_SCALE = 6
SCALE = DEFAULT_SCALE  # legacy alias
UNIT = 10**DEFAULT_SCALE  # legacy alias, 6dp


def scale_of(currency: str | None) -> int:
    if not currency:
        return DEFAULT_SCALE
    return CURRENCY_SCALE.get(str(currency).upper(), DEFAULT_SCALE)


def unit_of(currency: str | None) -> int:
    return 10 ** scale_of(currency)


def to_atomic(value, currency: str | None = None) -> int:
    """Decimal-ish input -> integer atomic units for that currency.

    Rejects sub-atomic precision instead of rounding: silently truncating is how
    a ledger ends up with dust that nobody can explain.
    """
    unit = unit_of(currency)
    scale = scale_of(currency)
    if isinstance(value, int):
        return value * unit
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid amount: {value!r}") from exc
    scaled = d * unit
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount {value!r} has more than {scale} decimals for {currency or 'default'}")
    return int(scaled)


def from_atomic(atomic: int, currency: str | None = None) -> str:
    """Integer atomic units -> fixed-point decimal string at the currency's scale."""
    unit = unit_of(currency)
    scale = scale_of(currency)
    sign = "-" if atomic < 0 else ""
    atomic = abs(int(atomic))
    return f"{sign}{atomic // unit}.{atomic % unit:0{scale}d}"


def notional(price_atomic: int, qty_atomic: int, base_currency: str | None = None) -> int:
    """price(quote, 6dp) x qty(base, base scale) -> quote amount, floored once.

    The division is by the *base* currency unit: 30000.00 USDT x 0.5 BTC is
    30000e6 * 0.5e8 / 1e8 = 15000e6 quote atomic.
    """
    return price_atomic * qty_atomic // unit_of(base_currency)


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

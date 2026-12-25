"""Real counterparty traffic: hundreds of real transactions to one real address.

The earlier chain demo used a single hand-picked transaction. One transaction
proves an adapter; it says nothing about volume, mixed confirmation states, or
whether the reconciler still finds zero diffs when the data is a distribution
instead of a point.

This module pulls the real transaction history of a real exchange wallet, books
every output paid to that address as a deposit, and reconciles it. It refuses to
pretend:

  * Scope is **deposits to one address**, not "a real exchange's books". The
    liability side is still our own double-entry book.
  * The fixture is the provider's verbatim JSON with fetch metadata, so an
    offline run reproduces exactly what the live run saw.
  * A deliberate discrepancy is injected (one deposit booked 1 satoshi short)
    and must be **found** (L2 diff = 1 sat) before it is corrected. A run that can
    only ever report zero diffs is not evidence of anything.
"""

from __future__ import annotations

import json
import os

from ..common import from_atomic, now_iso
from .blockstream import API, FIXTURE_DIR, BlockstreamClient, TxView

# Binance's largest cold wallet address (public chain data).
BINANCE_COLD = "34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo"


def fixture_path(address: str = BINANCE_COLD) -> str:
    return str(FIXTURE_DIR / f"flow_{address[:10]}.json")


def fetch_flow(address: str = BINANCE_COLD, pages: int = 8, api_base: str = API) -> dict:
    """Page through /address/:addr/txs/chain and keep the provider's raw JSON."""
    client = BlockstreamClient(api_base=api_base)
    txs: list[dict] = []
    last = None
    for _ in range(pages):
        path = f"/address/{address}/txs/chain" + (f"/{last}" if last else "")
        page = json.loads(client._get(path))
        if not page:
            break
        txs.extend(page)
        last = page[-1]["txid"]
        if len(page) < 25:
            break
    payload = {
        "meta": {"address": address, "api": api_base, "fetched_at": now_iso(),
                 "tip_height": client.tip_height(), "pages_requested": pages, "tx_count": len(txs)},
        "txs": txs,
    }
    os.makedirs(FIXTURE_DIR, exist_ok=True)
    with open(fixture_path(address), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return payload


def load_flow(address: str = BINANCE_COLD) -> dict:
    with open(fixture_path(address), encoding="utf-8") as fh:
        return json.load(fh)


def to_views(payload: dict, address: str | None = None) -> list[TxView]:
    """Provider payload -> TxView, using the same parser as the live path."""
    addr = address or payload["meta"]["address"]
    tip = int(payload["meta"]["tip_height"])
    tested = int(payload["meta"].get("tip_height_tested_at") or tip)
    source = f"fixture ({payload['meta'].get('api', API)} fetched {payload['meta'].get('fetched_at')})"
    views = []
    for raw in payload["txs"]:
        view = BlockstreamClient.parse(raw, tested, source=source)
        view.outputs = [o for o in view.outputs if o["address"] == addr]
        if view.outputs and view.block_height is not None:
            views.append(view)
    views.sort(key=lambda v: (v.block_height or 0, v.txid))
    return views


def ingest_views(ledger, ex, views: list[TxView], address: str = BINANCE_COLD,
                 user: str = "alice", currency: str = "BTC", block_hashes: dict | None = None) -> dict:
    """Book each real confirmed output as a deposit. Idempotent per (txid, vout)."""
    from .ingest import ingest_deposit

    booked = credited = pending = 0
    total_sat = 0
    for view in views:
        block_hash = (block_hashes or {}).get(view.block_height)
        if view.confirmations < 2:
            pending += 1
            continue
        info = ingest_deposit(ledger, ex, user, view, address, currency=currency,
                              credit=True, block_hash=block_hash, provider="blockstream")
        booked += 1
        total_sat += info["amount_sat"]
        if info["credited"] and info["credited"]["created"]:
            credited += 1
    return {"booked": booked, "credited": credited, "pending": pending,
            "total_sat": total_sat, "total_btc": from_atomic(total_sat, "BTC")}


__all__ = ["BINANCE_COLD", "fetch_flow", "load_flow", "to_views", "ingest_views", "fixture_path"]

"""Bridge real chain data into the ledger, and keep it in sync.

`ingest_deposit`    : a real tx from blockstream becomes a chain_tx row.
`refresh_from_chain`: poll the tip, recompute confirmations for everything we
                      know about, credit what crossed the threshold, and roll
                      back what the chain took away.

The second one is the part that a fixture-based demo usually skips: production
ledgers are not "loaded once", they are polled forever, and the chain can change
its mind. Reorg handling here is driven by the tip height moving backwards
relative to a recorded block, which is what a real indexer does.
"""

from __future__ import annotations

from ..common import new_id, now_iso
from ..ledger.core import Ledger
from ..ledger.exchange import PLATFORM_ADDR, Exchange
from .blockstream import BlockstreamClient, TxView


def ingest_deposit(
    ledger: Ledger,
    ex: Exchange,
    user_id: str,
    view: TxView,
    address: str,
    currency: str = "BTC",
    credit: bool = True,
) -> dict:
    """Record a real transaction output as a pending/confirmed deposit.

    `amount` is the raw satoshi count, which *is* the atomic amount for BTC at
    scale 8. That equality is the whole reason per-currency scale matters: with
    a single 6dp scale, 3000 sat would silently book as 0.003 BTC instead of
    0.00003 BTC.
    """
    out = view.output_for(address)
    if out is None:
        raise ValueError(f"tx {view.txid} has no output to {address}")
    threshold = (ledger.config_at("confirmations", now_iso()) or {}).get(currency, 12)
    status = "confirmed" if view.confirmations >= threshold else "pending"
    tx_id = new_id("ctx")
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
            " confirmations, status, block_height, reorged, ref_id)"
            " VALUES (?,?,'deposit',?,?,?,?,?,?,?,?,0,?)",
            (tx_id, view.txid, user_id, f"unknown:vin-of-{view.txid}", address, currency,
             out["value_sat"], view.confirmations, status, view.block_height, f"vout:{out['vout']}"),
        )
    credited = None
    if credit and status == "confirmed":
        jid, created = ex._credit_deposit(tx_id)
        credited = {"journal_id": jid, "created": created}
    return {
        "chain_tx_id": tx_id,
        "tx_hash": view.txid,
        "vout": out["vout"],
        "address": address,
        "amount_sat": out["value_sat"],
        "confirmations": view.confirmations,
        "block_height": view.block_height,
        "status": status,
        "credited": credited,
        "source": view.source,
    }


def refresh_from_chain(ledger: Ledger, ex: Exchange, client: BlockstreamClient, tip: int | None = None) -> dict:
    """Poll the chain and reconcile local state against it. Idempotent."""
    tip = client.tip_height() if tip is None else int(tip)
    checked = credited = reorged = 0
    events = []
    for tx in ledger.q("SELECT * FROM chain_tx WHERE block_height IS NOT NULL ORDER BY tx_hash"):
        checked += 1
        conf = tip - int(tx["block_height"]) + 1
        if conf <= 0 and not tx["reorged"]:
            out = ex.sim_reorg(tx["tx_hash"], actor="chain_poller")
            reorged += 1
            events.append({"tx_hash": tx["tx_hash"], "event": "reorg_detected", "tip": tip,
                           "block_height": tx["block_height"], "reversal_journal": out["reversal_journal_id"],
                           "ticket": out["ticket_id"]})
            continue
        if tx["reorged"]:
            continue
        threshold = (ledger.config_at("confirmations", now_iso()) or {}).get(tx["currency"], 12)
        status = "confirmed" if conf >= threshold else "pending"
        with ledger.tx():
            ledger.conn.execute(
                "UPDATE chain_tx SET confirmations = ?, status = ? WHERE id = ?", (conf, status, tx["id"])
            )
        if status == "confirmed" and tx["direction"] == "deposit" and not tx["credited_journal_id"]:
            jid, created = ex._credit_deposit(tx["id"])
            if created:
                credited += 1
                events.append({"tx_hash": tx["tx_hash"], "event": "credited", "confirmations": conf,
                               "journal": jid})
    return {"tip": tip, "checked": checked, "reorged": reorged, "credited": credited, "events": events}


__all__ = ["ingest_deposit", "refresh_from_chain", "PLATFORM_ADDR"]

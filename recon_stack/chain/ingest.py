"""Bridge real chain data into the ledger, and keep it in sync.

`ingest_deposit`    : a real tx from a provider becomes a chain_tx row, with the
                      block hash and the provider name recorded.
`refresh_from_chain`: poll the tip, recompute confirmations, credit what crossed
                      the threshold, and roll back what the chain took away —
                      including a *same-height* reorg, which only the block hash
                      can reveal.

The second one is what a fixture-based demo skips: production ledgers are polled
forever, and the chain can change its mind without changing its length.
"""

from __future__ import annotations

from ..common import new_id, now_iso
from ..ledger.core import Ledger
from ..ledger.exchange import PLATFORM_ADDR, Exchange
from .blockstream import BlockstreamClient, TxView
from .providers import ChainConsensus


def ingest_deposit(
    ledger: Ledger,
    ex: Exchange,
    user_id: str,
    view: TxView,
    address: str,
    currency: str = "BTC",
    credit: bool = True,
    block_hash: str | None = None,
    provider: str | None = None,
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
    provider = provider or (view.source.split(" ")[0] if view.source else None)
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
            " confirmations, status, block_height, reorged, ref_id, block_hash, provider)"
            " VALUES (?,?,'deposit',?,?,?,?,?,?,?,?,0,?,?,?)",
            (tx_id, view.txid, user_id, f"unknown:vin-of-{view.txid}", address, currency,
             out["value_sat"], view.confirmations, status, view.block_height, f"vout:{out['vout']}",
             block_hash, provider),
        )
        if block_hash and view.block_height is not None:
            ledger.conn.execute(
                "INSERT OR IGNORE INTO block_seen(height, block_hash, provider, seen_at) VALUES (?,?,?,?)",
                (int(view.block_height), block_hash, provider or "unknown", now_iso()),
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
        "block_hash": block_hash,
        "status": status,
        "credited": credited,
        "source": view.source,
    }


def refresh_from_chain(
    ledger: Ledger,
    ex: Exchange,
    client: BlockstreamClient | ChainConsensus,
    tip: int | None = None,
) -> dict:
    """Poll the chain and reconcile local state against it. Idempotent.

    Accepts a single provider or a `ChainConsensus`. With a consensus, a
    disagreement on any block hash is *not* resolved silently: the affected txs
    are quarantined into a ticket and nothing is rolled back until a human looks.
    """
    consensus = client if isinstance(client, ChainConsensus) else None
    single = None if consensus else client

    def tip_of() -> int:
        if tip is not None:
            return int(tip)
        if consensus:
            result = consensus.tip_height()
            if not result.agree:
                raise RuntimeError(f"providers disagree on tip: {result.to_dict()}")
            return int(result.value)
        return int(single.tip_height())

    current_tip = tip_of()
    checked = credited = reorged = quarantined = 0
    events = []
    for tx in ledger.q("SELECT * FROM chain_tx WHERE block_height IS NOT NULL ORDER BY tx_hash"):
        checked += 1
        conf = current_tip - int(tx["block_height"]) + 1

        # ---- same-height reorg: the length is unchanged, the history is not
        hash_changed = False
        if tx["block_hash"] and tx["reorged"] == 0:
            try:
                if consensus:
                    answer = consensus.block_hash(int(tx["block_height"]))
                    if not answer.agree:
                        quarantined += 1
                        ticket = ex.open_ticket(
                            2, "state_mismatch", internal_ref=tx["tx_hash"], external_ref=tx["tx_hash"],
                            amount_delta=tx["amount"], currency=tx["currency"], state="open",
                            root_cause="state_mismatch",
                            detail={"why": "providers disagree on block hash", "consensus": answer.to_dict(),
                                    "height": tx["block_height"], "quarantined": True},
                            dedupe_key=tx["tx_hash"],
                        )
                        events.append({"tx_hash": tx["tx_hash"], "event": "quarantined",
                                       "provider_answers": answer.to_dict()["answers"], "ticket": ticket})
                        continue
                    now_hash = answer.value
                else:
                    now_hash = single.get_block_hash(int(tx["block_height"]))
            except Exception as exc:  # noqa: BLE001 - provider trouble is an event, not a crash
                events.append({"tx_hash": tx["tx_hash"], "event": "provider_unavailable",
                               "error": f"{type(exc).__name__}: {exc}"})
                continue
            if now_hash and now_hash != tx["block_hash"]:
                hash_changed = True
                events.append({"tx_hash": tx["tx_hash"], "event": "block_hash_changed",
                               "height": tx["block_height"], "was": tx["block_hash"], "now": now_hash})

        if (conf <= 0 or hash_changed) and not tx["reorged"]:
            out = ex.sim_reorg(tx["tx_hash"], actor="chain_poller")
            reorged += 1
            events.append({"tx_hash": tx["tx_hash"], "event": "reorg_detected", "tip": current_tip,
                           "block_height": tx["block_height"], "same_height": hash_changed,
                           "reversal_journal": out["reversal_journal_id"], "ticket": out["ticket_id"]})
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
    return {"tip": current_tip, "checked": checked, "reorged": reorged, "credited": credited,
            "quarantined": quarantined, "events": events}


__all__ = ["ingest_deposit", "refresh_from_chain", "PLATFORM_ADDR"]

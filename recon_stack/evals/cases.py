"""Labeled reconciliation cases: one injected fault -> one diff with a known cause.

These are the ground truth the agent is scored against (project B scores project A).
Each case is built from an independent in-memory ledger, so cases cannot leak into
each other, and every amount is derived from the case seed rather than hard-coded
so that "the model remembers the number" cannot be mistaken for reasoning.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

from ..common import new_id, notional, now_iso, to_atomic
from ..ledger.core import Ledger
from ..ledger.exchange import Exchange
from ..ledger.faults import build_base
from ..ledger.recon import Reconciler

TARGET_KINDS = [
    "amount_mismatch",
    "state_mismatch",
    "single_sided",
    "in_flight",
    "fee_dust",
    "duplicate_entry",
    "reorg_not_reverted",
    "config_drift",
]


def _fresh(seed: int) -> tuple[Ledger, Exchange, dict]:
    ledger, ex, ctx = build_base(":memory:")
    return ledger, ex, ctx


def _trade_like(ledger: Ledger, ex: Exchange, ctx: dict, fee_override: int | None) -> str:
    trade = ledger.one("SELECT * FROM trade LIMIT 1")
    quote = trade["symbol"].split("/")[1]
    gross = notional(trade["price"], trade["qty"], trade["symbol"].split("/")[0])
    fee = trade["fee_atomic"] + (fee_override or 0)
    tid = new_id("trd")
    jid, _ = ledger.post(
        "trade", tid, f"trade:{tid}",
        [
            {"account": ledger.account_id("alice", quote, "user"), "direction": "D", "amount": gross, "currency": quote},
            {"account": ledger.account_id("bob", quote, "user"), "direction": "C", "amount": gross - fee,
             "currency": quote},
            {"account": ledger.account_type_id(quote, "fee"), "direction": "C", "amount": fee, "currency": quote},
            {"account": ledger.account_id("bob", "BTC", "user"), "direction": "D", "amount": trade["qty"],
             "currency": "BTC"},
            {"account": ledger.account_id("alice", "BTC", "user"), "direction": "C", "amount": trade["qty"],
             "currency": "BTC"},
        ],
    )
    with ledger.conn:
        ledger.conn.execute(
            "INSERT INTO trade(id, symbol, buy_order, sell_order, buyer_id, seller_id, price, qty, fee_atomic,"
            " journal_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, trade["symbol"], ctx["buy_order"], ctx["sell_order"], "alice", "bob", trade["price"], trade["qty"],
             fee, jid, now_iso()),
        )
    return tid


def build_case(kind: str, idx: int) -> dict:
    rnd = random.Random(f"{kind}:{idx}")
    ledger, ex, ctx = _fresh(idx)
    rec = Reconciler(ledger, ex)
    target = None

    if kind == "fee_dust":
        tid = _trade_like(ledger, ex, ctx, fee_override=-1)
        target = next(d for d in rec.recon_l1() if d.internal_ref == tid and d.kind == "fee_dust")

    elif kind == "amount_mismatch":
        off = to_atomic(rnd.choice(["0.5", "1.25", "2"]))  # well above dust threshold
        tid = _trade_like(ledger, ex, ctx, fee_override=off)
        target = next(d for d in rec.recon_l1() if d.internal_ref == tid and d.kind == "amount_mismatch")

    elif kind == "config_drift":
        old_rate, new_rate = 10, rnd.choice([25, 30, 40])
        ledger.set_config("fee_rate_bps", 2, new_rate, "2026-01-01T00:00:00+00:00")
        trade = ledger.one("SELECT * FROM trade LIMIT 1")
        gross = notional(trade["price"], trade["qty"], trade["symbol"].split("/")[0])
        booked_fee = gross * old_rate // 10000
        tid = _trade_like(ledger, ex, ctx, fee_override=booked_fee - trade["fee_atomic"])
        target = next(d for d in rec.recon_l1() if d.internal_ref == tid and d.kind == "amount_mismatch")

    elif kind == "duplicate_entry":
        trade = ledger.one("SELECT * FROM trade LIMIT 1")
        gross = notional(trade["price"], trade["qty"], trade["symbol"].split("/")[0])
        fee = trade["fee_atomic"]
        jid2, _ = ledger.post(
            "trade", trade["id"], f"trade:{trade['id']}:dup",
            [
                {"account": ledger.account_id("alice", "USDT", "user"), "direction": "D", "amount": gross,
                 "currency": "USDT"},
                {"account": ledger.account_id("bob", "USDT", "user"), "direction": "C", "amount": gross - fee,
                 "currency": "USDT"},
                {"account": ledger.account_type_id("USDT", "fee"), "direction": "C", "amount": fee,
                 "currency": "USDT"},
            ],
        )
        target = next(d for d in rec.recon_l1() if d.kind == "duplicate_entry" and d.internal_ref == trade["id"])

    elif kind == "reorg_not_reverted":
        d = ex.sim_deposit("bob", "USDT", str(rnd.randint(100, 900)), f"0xREORG{idx}")
        ex.sim_confirm(d["tx_hash"], 20)
        with ledger.conn:  # reorg arrives, reversal never posted (the bug)
            ledger.conn.execute("UPDATE chain_tx SET reorged=1, status='reorged', confirmations=0 WHERE tx_hash=?",
                                (d["tx_hash"],))
        target = next(x for x in rec.recon_l2() if x.kind == "reorg_not_reverted")

    elif kind == "single_sided":
        wid = new_id("wd")
        amt = to_atomic(str(rnd.randint(50, 500)))
        tx_hash = f"0xLEAK{idx}"
        with ledger.conn:
            ledger.conn.execute(
                "INSERT INTO withdrawal(id, user_id, currency, amount, addr, state, tx_hash, retries, idem_key,"
                " created_at, history) VALUES (?,?,?,?,?,'broadcast',?,0,?,?,?)",
                (wid, "bob", "USDT", amt, "0xBOB", tx_hash, f"wd:{wid}", now_iso(), json.dumps(["created"])),
            )
            ledger.conn.execute(
                "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
                " confirmations, status, block_height, reorged, ref_id)"
                " VALUES (?,?,?,?,?,?,?,?,12,'confirmed',3000,0,?)",
                (new_id("ctx"), tx_hash, "withdrawal", "bob", "0xHOT", "0xBOB", "USDT", amt, wid),
            )
        target = next(x for x in rec.recon_l2() if x.kind == "single_sided" and x.external_ref == tx_hash)

    elif kind == "state_mismatch":
        wid = new_id("wd")
        amt = to_atomic(str(rnd.randint(20, 200)))
        tx_hash = f"0xSTATE{idx}"
        ledger.post(
            "withdrawal", wid, f"withdraw:{wid}",
            [
                {"account": ledger.account_id("bob", "USDT", "user"), "direction": "D", "amount": amt,
                 "currency": "USDT"},
                {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "C", "amount": amt,
                 "currency": "USDT"},
            ],
        )
        with ledger.conn:
            ledger.conn.execute(
                "INSERT INTO withdrawal(id, user_id, currency, amount, addr, state, tx_hash, retries, idem_key,"
                " created_at, history) VALUES (?,?,?,?,?,'settled',?,0,?,?,?)",
                (wid, "bob", "USDT", amt, "0xBOB", tx_hash, f"wd:{wid}", now_iso(), json.dumps(["created"])),
            )
            ledger.conn.execute(
                "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
                " confirmations, status, block_height, reorged, ref_id)"
                " VALUES (?,?,?,?,?,?,?,?,3,'pending',3000,0,?)",
                (new_id("ctx"), tx_hash, "withdrawal", "bob", "0xHOT", "0xBOB", "USDT", amt, wid),
            )
        jid = ledger.one("SELECT id FROM journal WHERE biz_type='withdrawal' AND biz_id = ?", (wid,))["id"]
        target = next(x for x in rec.recon_l2() if x.kind == "state_mismatch" and x.internal_ref == jid)

    elif kind == "in_flight":
        amt = to_atomic(str(rnd.randint(30, 300)))
        w = ex.withdraw("bob", "USDT", str(amt / 10**6), f"0xBOB{idx}", f"wd:inflight:{idx}")
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
        with ledger.conn:
            ledger.conn.execute("UPDATE withdrawal SET created_at=? WHERE id=?", (old, w["withdrawal_id"]))
        target = next(x for x in rec.recon_l2() if x.kind == "in_flight" and x.internal_ref == w["withdrawal_id"])

    else:
        raise ValueError(f"unknown kind {kind}")

    return {"case_id": f"{kind}-{idx}", "truth": kind, "ledger": ledger, "exchange": ex,
            "diff": target.to_dict(), "recon_kind": target.kind}


def build_cases(per_class: int = 20) -> list[dict]:
    cases = []
    for kind in TARGET_KINDS:
        for i in range(per_class):
            try:
                cases.append(build_case(kind, i))
            except Exception as exc:  # pragma: no cover - surfaces a broken generator loudly
                raise RuntimeError(f"failed to build case {kind}-{i}: {exc}") from exc
    return cases


# A plausible upstream mislabel: the reconciler said X, the business cause was Y.
MISLABEL = {
    "amount_mismatch": "state_mismatch",
    "config_drift": "fee_dust",
    "state_mismatch": "single_sided",
    "single_sided": "amount_mismatch",
}


def build_stress_cases(per_class: int = 15) -> list[dict]:
    """Same 8 causes, but with the things that actually break an agent in production:
    a tool outage, an upstream misclassification, or a distractor that looks related.

    The rule table was written against the clean 8 classes, so a drop here is the
    honest measure of how much the agent leans on its inputs being well-behaved.
    """
    cases = []
    for kind in TARGET_KINDS:
        for i in range(per_class):
            c = build_case(kind, i + 100)
            distortion = ["tool_outage", "mislabelled_kind", "distractor"][i % 3]
            c["distortion"] = distortion
            if distortion == "tool_outage":
                c["broken_tools"] = {"chain_query"}
            elif distortion == "mislabelled_kind" and kind in MISLABEL:
                c["diff"]["kind"] = MISLABEL[kind]
                c["given_kind"] = MISLABEL[kind]
            else:  # distractor: an unrelated phantom ticket in the same book
                c["exchange"].open_ticket(1, "amount_mismatch", internal_ref="trd_ghost", amount_delta=12345,
                                          currency="USDT", detail={"why": "unrelated open ticket from yesterday"})
            cases.append(c)
    return cases

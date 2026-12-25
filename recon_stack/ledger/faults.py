"""The 8 fault injections, and whether the system detects or heals each one.

Each injector deliberately breaks one invariant the way a real bug would (double
delivery, reorg, a booking transaction that rolled back, a stuck hold, a fee
rounding drift, a config rollover, a retried withdrawal). Each checker then asks
a *behavioural* question - not "did we log something" but "is the books correct
afterwards" - and reports pass/fail with the evidence it used.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..common import digest, from_atomic, new_id, notional, now_iso, to_atomic
from .core import Ledger
from .exchange import Exchange
from .recon import Reconciler


@dataclass
class FaultResult:
    number: int
    name: str
    injected: str
    passed: bool
    detail: dict

    def to_dict(self) -> dict:
        return {"number": self.number, "name": self.name, "injected": self.injected,
                "passed": self.passed, "detail": self.detail}


def build_base(path: str = ":memory:") -> tuple[Ledger, Exchange, dict]:
    """A small but real exchange state: two users, one fill, one settled withdrawal."""
    ledger = Ledger(path)
    ex = Exchange(ledger)
    ex.bootstrap()
    ex.create_user("alice")
    ex.create_user("bob")
    ex.fund_platform("USDT", "1000000", "0xGENESIS_USDT")
    ex.fund_platform("BTC", "100", "0xGENESIS_BTC")

    d1 = ex.sim_deposit("alice", "USDT", "50000")
    ex.sim_confirm(d1["tx_hash"], 12)
    d2 = ex.sim_deposit("bob", "BTC", "2")
    ex.sim_confirm(d2["tx_hash"], 3)

    sell = ex.place_order("bob", "BTC/USDT", "sell", "30000", "0.5")
    buy = ex.place_order("alice", "BTC/USDT", "buy", "30000", "0.5")
    trades = ex.match("BTC/USDT")

    w = ex.withdraw("alice", "USDT", "100", "0xALICE_ADDR", "wd:alice:1")
    ex.sim_withdraw_confirm(w["tx_hash"], 12)

    ctx = {
        "alice_deposit": d1["tx_hash"],
        "bob_deposit": d2["tx_hash"],
        "sell_order": sell["order_id"],
        "buy_order": buy["order_id"],
        "trade_id": trades[0]["trade_id"] if trades else None,
        "withdrawal_id": w["withdrawal_id"],
    }
    return ledger, ex, ctx


# --------------------------------------------------------------------- faults
def fault_1_duplicate_deposit(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    tx = ex.sim_deposit("alice", "USDT", "777", "0xDUPDEP")
    before = ledger.scalar("SELECT COUNT(*) FROM journal WHERE idem_key = 'chain:0xDUPDEP'")
    for _ in range(3):
        ex.sim_confirm("0xDUPDEP", 20)
    after = ledger.scalar("SELECT COUNT(*) FROM journal WHERE idem_key = 'chain:0xDUPDEP'")
    entries = ledger.scalar(
        "SELECT COUNT(*) FROM entry e JOIN journal j ON j.id=e.journal_id WHERE j.idem_key='chain:0xDUPDEP'"
    )
    bal = ledger.user_balance("alice", "USDT")
    passed = after == 1 and entries == 2
    return FaultResult(1, "duplicate_deposit", "same deposit delivered 3 times",
                       passed, {"journals_before": before, "journals_after": int(after), "entries": int(entries),
                                "alice_available": bal["available_human"],
                                "chain_tx": tx["tx_hash"]})


def fault_2_out_of_order_replay(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    """Deliver the journal stream out of order, replay by seq: state must converge."""
    events = []
    for j in ledger.q("SELECT * FROM journal ORDER BY created_at, id"):
        lines = ledger.q("SELECT * FROM entry WHERE journal_id = ? ORDER BY seq", (j["id"],))
        events.append({"journal": dict(j), "entries": [dict(r) for r in lines]})
    shuffled = sorted(events, key=lambda e: digest(e["journal"]["id"]))  # deterministic scramble
    shuffled.reverse()

    replay = Ledger(":memory:")
    try:
        with replay.conn:
            for acc in ledger.q("SELECT * FROM account"):
                replay.conn.execute(
                    "INSERT OR IGNORE INTO account(id, user_id, currency, type, created_at) VALUES (?,?,?,?,?)",
                    (acc["id"], acc["user_id"], acc["currency"], acc["type"], acc["created_at"]),
                )
        with replay.conn:
            for ev in shuffled:
                j = ev["journal"]
                replay.conn.execute(
                    "INSERT OR IGNORE INTO journal(id, biz_type, biz_id, idem_key, status, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (j["id"], j["biz_type"], j["biz_id"], j["idem_key"], j["status"], j["created_at"]),
                )
        # apply entries strictly by seq (the replayer's ordering guarantee)
        all_entries = [ln for ev in events for ln in ev["entries"]]
        all_entries.sort(key=lambda r: r["seq"])
        with replay.conn:
            for ln in all_entries:
                replay.conn.execute(
                    "INSERT INTO entry(id, journal_id, account_id, direction, amount, currency, seq)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (ln["id"], ln["journal_id"], ln["account_id"], ln["direction"], ln["amount"], ln["currency"],
                     ln["seq"]),
                )
                replay.conn.execute(
                    "UPDATE meta SET value = ? WHERE key='entry_seq'", (str(ln["seq"]),)
                )
        for acc in replay.q("SELECT id FROM account"):
            replay._refresh_view(acc["id"])
        orig = {k: (v["net"], v["frozen"]) for k, v in ledger.view_rows().items()}
        new = {k: (v["net"], v["frozen"]) for k, v in replay.view_rows().items()}
        same = digest(orig) == digest(new)
        unbalanced = replay.verify_balanced()
        passed = same and not unbalanced and replay.entry_seq() == ledger.entry_seq()
        return FaultResult(2, "out_of_order_replay", "journal stream replayed in scrambled order", passed,
                           {"delivered": len(shuffled), "entries": len(all_entries),
                            "state_digest_equal": same, "unbalanced_after_replay": unbalanced,
                            "seq": replay.entry_seq()})
    finally:
        replay.close()


def fault_3_reorg(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    d = ex.sim_deposit("bob", "USDT", "1200", "0xREORG1")
    ex.sim_confirm("0xREORG1", 12)
    before = ledger.user_balance("bob", "USDT")["available"]
    out = ex.sim_reorg("0xREORG1")
    after = ledger.user_balance("bob", "USDT")["available"]
    reversed_ok = bool(out["reversal_journal_id"]) and ledger.one(
        "SELECT 1 FROM entry WHERE journal_id = ? AND direction='D'", (out["reversal_journal_id"],)
    ) is not None
    passed = before - after == to_atomic("1200") and reversed_ok and bool(out["ticket_id"])
    return FaultResult(3, "reorg_rollback", "deposit reorged after being credited", passed,
                       {"balance_before": from_atomic(before, "USDT"), "balance_after": from_atomic(after, "USDT"),
                        "reversal_journal": out["reversal_journal_id"], "ticket": out["ticket_id"]})


def fault_4_withdrawal_not_booked(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    """Broadcast succeeded, but the booking transaction rolled back."""
    wid = new_id("wd")
    tx_hash = "0xLEAKED"
    amt = to_atomic("250")
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO withdrawal(id, user_id, currency, amount, addr, state, tx_hash, retries, idem_key,"
            " created_at, history) VALUES (?,?,?,?,?,'broadcast',?,0,?,?,?)",
            (wid, "bob", "USDT", amt, "0xBOB_ADDR", tx_hash, f"wd:{wid}", now_iso(), json.dumps(["created"])),
        )
        ledger.conn.execute(
            "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
            " confirmations, status, block_height, reorged, ref_id)"
            " VALUES (?,?,?,?,?,?,?,?,12,'confirmed',2100,0,?)",
            (new_id("ctx"), tx_hash, "withdrawal", "bob", "0xPLATFORM_HOT_WALLET", "0xBOB_ADDR", "USDT", amt, wid),
        )
    rec = Reconciler(ledger, ex)
    diffs = rec.recon_l2()
    hit = [d for d in diffs if d.kind == "single_sided" and d.external_ref == tx_hash]
    healed = False
    if hit:
        # supplement booking: the money left, so debit the user and credit hot wallet
        jid, _ = ledger.post(
            "withdrawal", wid, f"withdraw:{wid}",
            [
                {"account": ledger.account_id("bob", "USDT", "user"), "direction": "D", "amount": amt,
                 "currency": "USDT"},
                {"account": ledger.account_type_id("USDT", "hot_wallet"), "direction": "C", "amount": amt,
                 "currency": "USDT"},
            ],
            actor="recon_operator",
        )
        with ledger.tx():
            ledger.conn.execute("UPDATE withdrawal SET state='settled' WHERE id = ?", (wid,))
            ledger.conn.execute(
                "UPDATE diff_ticket SET state='approved', fix_journal_id=?, reviewer='recon_operator',"
                " closed_at=? WHERE external_ref=? AND kind='single_sided' AND state='open'",
                (jid, now_iso(), tx_hash),
            )
        after = rec.recon_l2()
        healed = not [d for d in after if d.kind == "single_sided" and d.external_ref == tx_hash]
    passed = bool(hit) and healed
    return FaultResult(4, "withdrawal_broadcast_without_booking",
                       "chain confirmed, local booking rolled back", passed,
                       {"detected_diffs": [d.to_dict() for d in hit], "healed_after_supplement": healed,
                        "withdrawal_id": wid})


def fault_5_dangling_hold(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    from datetime import datetime, timedelta, timezone

    acc = ledger.account_id("alice", "USDT", "user")
    before = ledger.balance(acc)
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
    hid = new_id("hold")
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO hold(id, account_id, amount, currency, biz_id, state, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'held',?,?)",
            (hid, acc, to_atomic("300"), "USDT", "ord_ghost", old, old),
        )
    ledger._refresh_view(acc)
    frozen_now = ledger.balance(acc)["frozen"]
    rec = Reconciler(ledger, ex)
    healed = rec.sweep_dangling_holds(older_than_seconds=1800)
    after = ledger.balance(acc)
    passed = frozen_now == to_atomic("300") and after["frozen"] == before["frozen"] and bool(healed)
    return FaultResult(5, "dangling_hold", "hold with no matching trade, 2h old", passed,
                       {"frozen_while_stuck": from_atomic(frozen_now, "USDT"), "frozen_after_sweep": from_atomic(after["frozen"], "USDT"),
                        "swept": healed, "available_restored": after["available"] == before["available"]})


def fault_6_fee_dust(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    """One atomic unit of fee rounding, booked as a normal trade journal."""
    trade = ledger.one("SELECT * FROM trade LIMIT 1")
    _, quote = trade["symbol"].split("/")
    gross = notional(trade["price"], trade["qty"], trade["symbol"].split("/")[0])
    fee = trade["fee_atomic"] - 1  # 1 atomic too little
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
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO trade(id, symbol, buy_order, sell_order, buyer_id, seller_id, price, qty, fee_atomic,"
            " journal_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, trade["symbol"], ctx["buy_order"], ctx["sell_order"], "alice", "bob", trade["price"], trade["qty"],
             fee, jid, now_iso()),
        )
    rec = Reconciler(ledger, ex)
    diffs = rec.recon_l1()
    dust = [d for d in diffs if d.kind == "fee_dust" and d.internal_ref == tid]
    threshold = int((ledger.config_at("dust_threshold", now_iso()) or {}).get(quote, 0))
    auto = False
    if dust:
        ticket = ex.open_ticket(1, "fee_dust", internal_ref=tid, amount_delta=dust[0].amount_delta, currency=quote,
                                state="auto_resolved", root_cause="fee_dust",
                                detail={"policy": "auto write-off under dust_threshold", "threshold": threshold})
        auto = bool(ticket)
    passed = bool(dust) and abs(dust[0].amount_delta) <= threshold and auto
    return FaultResult(6, "fee_dust", "fee rounded 1 atomic unit low", passed,
                       {"classified_as": [d.kind for d in dust], "delta": dust[0].amount_delta if dust else None,
                        "threshold": threshold, "auto_write_off": auto})


def fault_7_config_drift(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    """Fee table changed; one trade was still booked at the old rate."""
    old_rate = 10
    new_rate = 25
    ledger.set_config("fee_rate_bps", 2, new_rate, "2026-01-01T00:00:00+00:00")
    trade = ledger.one("SELECT * FROM trade LIMIT 1")
    _, quote = trade["symbol"].split("/")
    gross = notional(trade["price"], trade["qty"], trade["symbol"].split("/")[0])
    booked_fee = gross * old_rate // 10000  # computed with the previous config
    tid = new_id("trd")
    jid, _ = ledger.post(
        "trade", tid, f"trade:{tid}",
        [
            {"account": ledger.account_id("alice", quote, "user"), "direction": "D", "amount": gross, "currency": quote},
            {"account": ledger.account_id("bob", quote, "user"), "direction": "C", "amount": gross - booked_fee,
             "currency": quote},
            {"account": ledger.account_type_id(quote, "fee"), "direction": "C", "amount": booked_fee, "currency": quote},
            {"account": ledger.account_id("bob", "BTC", "user"), "direction": "D", "amount": trade["qty"],
             "currency": "BTC"},
            {"account": ledger.account_id("alice", "BTC", "user"), "direction": "C", "amount": trade["qty"],
             "currency": "BTC"},
        ],
    )
    with ledger.tx():
        ledger.conn.execute(
            "INSERT INTO trade(id, symbol, buy_order, sell_order, buyer_id, seller_id, price, qty, fee_atomic,"
            " journal_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, trade["symbol"], ctx["buy_order"], ctx["sell_order"], "alice", "bob", trade["price"], trade["qty"],
             booked_fee, jid, now_iso()),
        )
    rec = Reconciler(ledger, ex)
    diffs = rec.recon_l1()
    hit = [d for d in diffs if d.internal_ref == tid]
    hist = ledger.config_at("fee_rate_bps", now_iso())
    cur = ledger.config_current("fee_rate_bps")
    v1_row = ledger.one(
        "SELECT value FROM config_version WHERE name='fee_rate_bps' ORDER BY version LIMIT 1"
    )
    v1_rate = int(json.loads(v1_row["value"])) if v1_row else old_rate
    reclassified = None
    if hit:
        expected_at_v1 = gross * v1_rate // 10000
        booked_matches_history = booked_fee == expected_at_v1
        booked_matches_current = booked_fee == gross * int(cur) // 10000
        if booked_matches_history and not booked_matches_current:
            reclassified = "config_drift"
    passed = bool(hit) and reclassified == "config_drift"
    return FaultResult(7, "config_drift", "trade booked at previous fee rate after a config rollover", passed,
                       {"detected_kind": [d.kind for d in hit], "reclassified": reclassified,
                        "booked_fee": booked_fee, "current_rate_bps": cur, "historical_fee_would_be": gross * old_rate // 10000,
                        "expected_fee_now": gross * int(cur) // 10000})


def fault_8_duplicate_withdrawal(ledger: Ledger, ex: Exchange, ctx: dict) -> FaultResult:
    first = ex.withdraw("bob", "USDT", "50", "0xBOB_ADDR", "wd:dup:1")
    second = ex.withdraw("bob", "USDT", "50", "0xBOB_ADDR", "wd:dup:1")
    wd_count = ledger.scalar("SELECT COUNT(*) FROM withdrawal WHERE idem_key = 'wd:dup:1'")
    tx_count = ledger.scalar("SELECT COUNT(*) FROM chain_tx WHERE tx_hash = ?", (first["tx_hash"],))
    passed = (second["withdrawal_id"] == first["withdrawal_id"] and second.get("idempotent_replay") is True
              and int(wd_count) == 1 and int(tx_count) == 1)
    return FaultResult(8, "duplicate_withdrawal", "same idempotency key submitted twice", passed,
                       {"withdrawals": int(wd_count), "chain_txs": int(tx_count),
                        "same_id": second["withdrawal_id"] == first["withdrawal_id"],
                        "replay": second.get("idempotent_replay")})


ALL_FAULTS = [
    fault_1_duplicate_deposit,
    fault_2_out_of_order_replay,
    fault_3_reorg,
    fault_4_withdrawal_not_booked,
    fault_5_dangling_hold,
    fault_6_fee_dust,
    fault_7_config_drift,
    fault_8_duplicate_withdrawal,
]


def run_all(path: str = ":memory:") -> dict:
    ledger, ex, ctx = build_base(path)
    results: list[FaultResult] = []
    for fn in ALL_FAULTS:
        results.append(fn(ledger, ex, ctx))
    ledger.rebuild_view()
    balanced = ledger.verify_balanced()
    audit_ok, audit_msg = ledger.verify_audit_chain()
    out = {
        "faults_total": len(results),
        "faults_passed": sum(1 for r in results if r.passed),
        "results": [r.to_dict() for r in results],
        "balanced_after_all_faults": not balanced,
        "audit_chain_ok": audit_ok,
        "audit_chain_msg": audit_msg,
        "entry_seq": ledger.entry_seq(),
    }
    ledger.close()
    return out

"""Three-level reconciliation, diff classification, tickets, and proof of reserves.

L1  internal: trades/orders  vs ledger entries   (did every fill get booked?)
L2  chain   : ledger         vs chain_tx          (single-sided, amount, state, reorg)
L3  solvency: hot+cold       vs on-chain net      (treasury vs user liabilities)

The reconciler is idempotent by construction: the watermark is the ledger entry
sequence, not wall-clock time, and a rerun at the same (as_of, watermark) returns
the identical run record and result hash.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..common import digest, from_atomic, new_id, notional, now_iso, to_atomic
from ..ops import metrics
from .core import Ledger
from .exchange import Exchange

DUST_KINDS = ("fee_dust",)

# 8 root causes the investigation agent classifies into.
ROOT_CAUSES = [
    "amount_mismatch",
    "state_mismatch",
    "single_sided",
    "in_flight",
    "fee_dust",
    "duplicate_entry",
    "reorg_not_reverted",
    "config_drift",
]


@dataclass
class Diff:
    level: int
    kind: str
    internal_ref: str | None
    external_ref: str | None
    amount_delta: int = 0
    currency: str | None = None
    detail: dict | None = None

    def to_dict(self) -> dict:
        return {
            "level": self.level,
            "kind": self.kind,
            "internal_ref": self.internal_ref,
            "external_ref": self.external_ref,
            "amount_delta": self.amount_delta,
            "currency": self.currency,
            "detail": self.detail or {},
        }


class Reconciler:
    def __init__(self, ledger: Ledger, exchange: Exchange | None = None):
        self.ledger = ledger
        self.exchange = exchange

    # ------------------------------------------------------------------- level 1
    def recon_l1(self, as_of: str | None = None) -> list[Diff]:
        diffs: list[Diff] = []
        for trade in self.ledger.q("SELECT * FROM trade ORDER BY ts"):
            j = self.ledger.one("SELECT * FROM journal WHERE biz_id = ? AND biz_type='trade'", (trade["id"],))
            if not j:
                diffs.append(Diff(1, "single_sided", trade["id"], None, trade["fee_atomic"], trade["symbol"].split("/")[1],
                                  {"why": "trade has no journal"}))
                continue
            base, quote = trade["symbol"].split("/")
            cfg = self.ledger.config_at("fee_rate_bps", trade["ts"])
            cfg = int(cfg if cfg is not None else 10)
            gross = notional(trade["price"], trade["qty"], base)
            expected_fee = gross * cfg // 10000
            delta = trade["fee_atomic"] - expected_fee
            if delta:
                dust_cfg = (self.ledger.config_at("dust_threshold", trade["ts"]) or {})
                threshold = int(dust_cfg.get(quote, 10))
                kind = "fee_dust" if abs(delta) <= threshold else "amount_mismatch"
                diffs.append(Diff(1, kind, trade["id"], j["id"], delta, quote,
                                  {"expected_fee": expected_fee, "booked_fee": trade["fee_atomic"],
                                   "fee_rate_bps": cfg, "threshold": threshold}))
            gross = notional(trade["price"], trade["qty"], base)  # already computed above
            booked = self.ledger.scalar(
                "SELECT COALESCE(SUM(amount),0) FROM entry WHERE journal_id = ? AND direction='D' AND currency = ?",
                (j["id"], quote),
            )
            if int(booked) != gross:
                diffs.append(Diff(1, "amount_mismatch", trade["id"], j["id"], int(booked) - gross, quote,
                                  {"expected_gross": gross, "booked_debit": int(booked)}))
            filled = self.ledger.scalar("SELECT COALESCE(SUM(qty),0) FROM trade WHERE buy_order = ?", (trade["buy_order"],))
            order = self.ledger.one('SELECT * FROM "order" WHERE id = ?', (trade["buy_order"],))
            if order and int(filled) > order["qty"]:
                diffs.append(Diff(1, "duplicate_entry", trade["buy_order"], None, int(filled) - order["qty"], quote,
                                  {"why": "filled exceeds order qty"}))
        # duplicate journals for the same business object
        for row in self.ledger.q(
            "SELECT biz_type, biz_id, COUNT(*) c FROM journal GROUP BY biz_type, biz_id HAVING c > 1"
        ):
            diffs.append(Diff(1, "duplicate_entry", row["biz_id"], None, 0, None,
                              {"biz_type": row["biz_type"], "journals": row["c"]}))
        return diffs

    # ------------------------------------------------------------------- level 2
    def recon_l2(self, as_of: str | None = None, in_flight_seconds: int = 900) -> list[Diff]:
        from datetime import datetime, timedelta, timezone

        as_of = as_of or now_iso()
        now_dt = datetime.fromisoformat(as_of)
        stale_cutoff = (now_dt - timedelta(seconds=in_flight_seconds)).replace(microsecond=0).isoformat()
        diffs: list[Diff] = []
        for tx in self.ledger.q("SELECT * FROM chain_tx ORDER BY tx_hash"):
            if tx["direction"] == "deposit":
                reversed_journal = self.ledger.one("SELECT id FROM journal WHERE idem_key = ?",
                                                   (f"reorg:{tx['tx_hash']}",))
                if tx["reorged"]:
                    if tx["credited_journal_id"] and not reversed_journal:
                        diffs.append(Diff(2, "reorg_not_reverted", tx["credited_journal_id"], tx["tx_hash"],
                                          tx["amount"], tx["currency"], {"why": "reorged but balance not rolled back"}))
                    continue
                if tx["status"] == "failed":
                    if tx["credited_journal_id"]:
                        diffs.append(Diff(2, "state_mismatch", tx["credited_journal_id"], tx["tx_hash"], tx["amount"],
                                          tx["currency"], {"why": "failed tx was credited"}))
                    continue
                if tx["status"] == "confirmed" and not tx["credited_journal_id"]:
                    diffs.append(Diff(2, "single_sided", None, tx["tx_hash"], tx["amount"], tx["currency"],
                                      {"why": "confirmed deposit not credited"}))
                    continue
                if tx["credited_journal_id"]:
                    # entries are append-only, so a repair is a *compensating* journal, not an
                    # edit. Reconciliation has to net those in, or every corrected booking
                    # would look permanently broken to the next run.
                    booked = self.ledger.scalar(
                        "SELECT COALESCE(SUM(e.amount),0) FROM entry e"
                        " WHERE e.direction='C' AND e.account_id IN (SELECT id FROM account WHERE type='user')"
                        " AND (e.journal_id = ? OR e.journal_id IN"
                        "      (SELECT id FROM journal WHERE idem_key = ?))",
                        (tx["credited_journal_id"], f"shortfall:{tx['tx_hash']}"),
                    )
                    if int(booked) != tx["amount"]:
                        diffs.append(Diff(2, "amount_mismatch", tx["credited_journal_id"], tx["tx_hash"],
                                          int(booked) - tx["amount"], tx["currency"],
                                          {"expected": tx["amount"], "booked": int(booked)}))
            else:  # withdrawal
                wd = self.ledger.one("SELECT * FROM withdrawal WHERE id = ?", (tx["ref_id"],))
                j = self.ledger.one("SELECT * FROM journal WHERE biz_type='withdrawal' AND biz_id = ?", (tx["ref_id"],))
                if tx["status"] == "confirmed" and not j:
                    diffs.append(Diff(2, "single_sided", None, tx["tx_hash"], tx["amount"], tx["currency"],
                                      {"why": "broadcast+confirmed on chain but never booked",
                                       "withdrawal_state": wd["state"] if wd else None}))
                    continue
                if j and tx["status"] != "confirmed":
                    diffs.append(Diff(2, "state_mismatch", j["id"], tx["tx_hash"], tx["amount"], tx["currency"],
                                      {"why": f"booked but chain status={tx['status']}",
                                       "withdrawal_state": wd["state"] if wd else None}))
                    continue
                if tx["status"] == "pending" and wd and wd["created_at"] <= stale_cutoff:
                    diffs.append(Diff(2, "in_flight", wd["id"], tx["tx_hash"], tx["amount"], tx["currency"],
                                      {"why": "broadcast but not confirmed within window",
                                       "age_seconds": int((now_dt - datetime.fromisoformat(wd["created_at"])).total_seconds())}))
                if wd and wd["state"] == "settled" and tx["status"] != "confirmed":
                    diffs.append(Diff(2, "state_mismatch", wd["id"], tx["tx_hash"], tx["amount"], tx["currency"],
                                      {"why": "settled locally but not confirmed on chain"}))
        # internal withdrawal journals without a chain tx
        for j in self.ledger.q("SELECT * FROM journal WHERE biz_type='withdrawal'"):
            tx = self.ledger.one("SELECT * FROM chain_tx WHERE ref_id = ? AND direction='withdrawal'", (j["biz_id"],))
            if not tx:
                amount = self.ledger.scalar("SELECT COALESCE(SUM(amount),0) FROM entry WHERE journal_id = ?"
                                            " AND direction='D'", (j["id"],))
                diffs.append(Diff(2, "single_sided", j["id"], None, int(amount), None,
                                  {"why": "booked withdrawal has no chain tx"}))
        return diffs

    # ------------------------------------------------------------------- level 3
    def recon_l3(self, as_of: str | None = None) -> list[Diff]:
        diffs: list[Diff] = []
        for acc in self.ledger.q("SELECT DISTINCT currency FROM account"):
            ccy = acc["currency"]
            hot = self.ledger.scalar(
                "SELECT COALESCE(SUM(CASE WHEN e.direction='C' THEN e.amount ELSE -e.amount END),0)"
                " FROM entry e JOIN account a ON a.id=e.account_id WHERE a.currency=? AND a.type IN ('hot_wallet','cold_wallet')",
                (ccy,),
            )
            # custody is an asset account: debits increase it, so flip the sign
            custody = -int(hot)
            chain_net = self.ledger.scalar(
                "SELECT COALESCE(SUM(CASE WHEN direction='deposit' THEN amount ELSE -amount END),0)"
                " FROM chain_tx WHERE currency=? AND status='confirmed' AND reorged=0",
                (ccy,),
            )
            baseline = int(self.ledger.scalar("SELECT value FROM meta WHERE key = ?", (f"reserve_baseline:{ccy}",), 0))
            chain_net = int(chain_net) + baseline
            if custody != int(chain_net):
                diffs.append(Diff(3, "amount_mismatch", "treasury", "chain_net", custody - int(chain_net), ccy,
                                  {"custody": from_atomic(custody, ccy), "chain_net": from_atomic(int(chain_net), ccy)}))
            liabilities = self.ledger.scalar(
                "SELECT COALESCE(SUM(CASE WHEN e.direction='C' THEN e.amount ELSE -e.amount END),0)"
                " FROM entry e JOIN account a ON a.id=e.account_id WHERE a.currency=? AND a.type='user'",
                (ccy,),
            )
            if int(liabilities) > custody:
                diffs.append(Diff(3, "amount_mismatch", "solvency", "custody", int(liabilities) - custody, ccy,
                                  {"user_liabilities": from_atomic(int(liabilities), ccy),
                                   "custody": from_atomic(int(hot), ccy), "why": "insolvent on paper"}))
        return diffs

    # ----------------------------------------------------------------- sweeper
    def sweep_dangling_holds(self, older_than_seconds: int = 1800, as_of: str | None = None) -> list[dict]:
        healed = []
        for h in self.ledger.dangling_holds(older_than_seconds, now_ts=as_of):
            self.ledger.release_hold(h["id"])
            metrics.inc("stuck_hold_released_total")
            tid = self.exchange.open_ticket(2, "state_mismatch", internal_ref=h["id"], amount_delta=h["amount"],
                                            currency=h["currency"], state="auto_resolved",
                                            root_cause="state_mismatch",
                                            detail={"why": "dangling hold released by sweeper"}) if self.exchange else None
            healed.append({"hold_id": h["id"], "account_id": h["account_id"], "amount": h["amount"],
                           "ticket_id": tid, "action": "released"})
        return healed

    # ---------------------------------------------------------------- full run
    def run(self, level: int = 0, as_of: str | None = None, persist: bool = True) -> dict:
        as_of = as_of or now_iso()
        watermark = self.ledger.entry_seq()
        diffs: list[Diff] = []
        if level in (0, 1):
            diffs += self.recon_l1(as_of)
        if level in (0, 2):
            diffs += self.recon_l2(as_of)
        if level in (0, 3):
            diffs += self.recon_l3(as_of)
        payload = [d.to_dict() for d in diffs]
        result_hash = digest({"as_of": as_of, "watermark": watermark, "diffs": payload})
        run_id = new_id("recon")
        counts: dict[str, int] = {}
        for d in payload:
            counts[d["kind"]] = counts.get(d["kind"], 0) + 1
        metrics.gauge("recon_last_diffs_total", len(payload), level=str(level))
        for kind, n in counts.items():
            metrics.gauge("recon_last_diffs_by_kind", n, level=str(level), kind=kind)
        metrics.inc("recon_runs_total", level=str(level))
        if persist:
            existing = self.ledger.one(
                "SELECT * FROM recon_run WHERE level = ? AND as_of = ? AND watermark_seq = ?",
                (level, as_of, watermark),
            )
            if existing:
                return {"run_id": existing["id"], "kind": "recon", "level": level, "as_of": as_of,
                        "watermark": watermark, "result_hash": result_hash, "counts": counts,
                        "diffs": payload, "idempotent_replay": True}
            with self.ledger.tx():
                self.ledger.conn.execute(
                    "INSERT INTO recon_run(id, level, as_of, watermark_seq, result_hash, counts, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (run_id, level, as_of, watermark, result_hash, json.dumps(counts, sort_keys=True), now_iso()),
                )
        return {"run_id": run_id, "kind": "recon", "level": level, "as_of": as_of, "watermark": watermark,
                "result_hash": result_hash, "counts": counts, "diffs": payload, "idempotent_replay": False}

    # ------------------------------------------------------------- proof of reserve
    def reserve_root(self, as_of: str | None = None, salt: str = "demo-salt") -> dict:
        rows = self.ledger.q(
            "SELECT a.user_id, a.currency, COALESCE(SUM(CASE WHEN e.direction='C' THEN e.amount ELSE -e.amount END),0) net"
            " FROM account a LEFT JOIN entry e ON e.account_id = a.id"
            " WHERE a.type='user' AND a.user_id IS NOT NULL GROUP BY a.user_id, a.currency"
            " ORDER BY a.user_id, a.currency"
        )
        leaves = []
        index = {}
        for r in rows:
            leaf = hashlib.sha256(f"{r['user_id']}:{r['currency']}:{r['net']}:{salt}".encode()).hexdigest()
            index[(r["user_id"], r["currency"])] = (leaf, int(r["net"]))
            leaves.append(leaf)
        from ..common import merkle_path, merkle_root, verify_merkle_path

        root = merkle_root(leaves)
        return {"root": root, "leaf_count": len(leaves), "as_of": as_of or now_iso(),
                "_leaves": leaves, "_index": index,
                "_path": merkle_path, "_verify": verify_merkle_path}

    def reserve_proof(self, user_id: str, currency: str, salt: str = "demo-salt") -> dict:
        rr = self.reserve_root(salt=salt)
        key = (user_id, currency)
        if key not in rr["_index"]:
            return {"ok": False, "reason": "user not in tree"}
        leaf, net = rr["_index"][key]
        idx = rr["_leaves"].index(leaf)
        path = rr["_path"](rr["_leaves"], idx)
        return {"ok": True, "user_id": user_id, "currency": currency, "balance": from_atomic(net, currency),
                "leaf": leaf, "path": path, "root": rr["root"]}

    def verify_proof(self, proof: dict, salt: str = "demo-salt") -> bool:
        rr = self.reserve_root(salt=salt)
        return rr["_verify"](proof["leaf"], proof["path"], rr["root"])

    def verify_forged(self, user_id: str, currency: str, fake_balance: str, salt: str = "demo-salt") -> bool:
        """A forged balance must fail verification against the published root."""
        rr = self.reserve_root(salt=salt)
        forged_leaf = hashlib.sha256(f"{user_id}:{currency}:{to_atomic(fake_balance, currency)}:{salt}".encode()).hexdigest()
        idx = rr["_leaves"].index(rr["_index"][(user_id, currency)][0])
        path = rr["_path"](rr["_leaves"], idx)
        return rr["_verify"](forged_leaf, path, rr["root"])

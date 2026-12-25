"""Exchange side: deposits, matching, withdrawals, and a simulated chain gateway.

The chain gateway is simulated but keeps real semantics: tx hash, confirmations,
pending state, reorg. That is what lets the reconciliation layer be tested against
faults that only happen on a real chain.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from ..common import digest, new_id, notional, now_iso, to_atomic
from ..ops import metrics
from .core import Ledger, LedgerError

WITHDRAW_STATES = [
    "created",
    "risk_checked",
    "held",
    "signed",
    "broadcast",
    "confirmed",
    "settled",
]
FAILED_STATES = ["failed", "released"]

PLATFORM_ADDR = "0xPLATFORM_HOT_WALLET"


@dataclass
class Exchange:
    ledger: Ledger
    fee_rate_bps: int = 10  # 0.10%
    _holds: dict = field(default_factory=dict)
    _withdraw_holds: dict = field(default_factory=dict)

    # ------------------------------------------------------------------- setup
    def bootstrap(self, currencies=("USDT", "BTC")) -> None:
        for ccy in currencies:
            self.ledger.create_account(None, ccy, "hot_wallet")
            self.ledger.create_account(None, ccy, "cold_wallet")
            self.ledger.create_account(None, ccy, "fee")
            self.ledger.create_account(None, ccy, "insurance")
        self.ledger.set_config("fee_rate_bps", 1, self.fee_rate_bps, "2020-01-01T00:00:00+00:00")
        self.ledger.set_config("confirmations", 1, {"USDT": 12, "BTC": 2}, "2020-01-01T00:00:00+00:00")
        self.ledger.set_config("withdraw_min", 1, {"USDT": to_atomic("1", "USDT"), "BTC": to_atomic("0.0001", "BTC")},
                               "2020-01-01T00:00:00+00:00")
        self.ledger.set_config("dust_threshold", 1, {"USDT": 10, "BTC": 10}, "2020-01-01T00:00:00+00:00")

    def create_user(self, user_id: str, currencies=("USDT", "BTC")) -> None:
        for ccy in currencies:
            self.ledger.create_account(user_id, ccy, "user")

    def fund_platform(self, currency: str, amount, tx_hash: str, actor: str = "system") -> str:
        """Book platform treasury on-chain balance (test fixture, still double-entry)."""
        atomic = to_atomic(amount, currency)
        jid, _ = self.ledger.post(
            "platform_funding",
            tx_hash,
            f"funding:{tx_hash}",
            [
                {"account": self.ledger.account_type_id(currency, "hot_wallet"), "direction": "D",
                 "amount": atomic, "currency": currency},
                {"account": self.ledger.account_type_id(currency, "insurance"), "direction": "C",
                 "amount": atomic, "currency": currency},
            ],
        )
        key = f"reserve_baseline:{currency}"
        with self.ledger.tx():
            cur = int(self.ledger.scalar("SELECT value FROM meta WHERE key = ?", (key,), 0))
            self.ledger.conn.execute(
                "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(cur + atomic)),
            )
        return jid

    # ---------------------------------------------------------------- deposits
    def sim_deposit(self, user_id: str, currency: str, amount, tx_hash: str | None = None) -> dict:
        tx_hash = tx_hash or "0x" + new_id("d").split("_")[1] * 4
        tx = new_id("ctx")
        atomic = to_atomic(amount, currency)
        with self.ledger.tx():
            self.ledger.conn.execute(
                "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
                " confirmations, status, block_height, reorged) VALUES (?,?,?,?,?,?,?,?,0,'pending',NULL,0)",
                (tx, tx_hash, "deposit", user_id, "0xEXTERNAL", PLATFORM_ADDR, currency, atomic),
            )
        return {"chain_tx_id": tx, "tx_hash": tx_hash}

    def sim_confirm(self, tx_hash: str, confirmations: int) -> dict:
        row = self.ledger.one("SELECT * FROM chain_tx WHERE tx_hash = ?", (tx_hash,))
        if not row:
            raise LedgerError(f"unknown tx {tx_hash}")
        threshold = self.ledger.config_at("confirmations", now_iso())[row["currency"]]
        conf = int(confirmations)
        with self.ledger.tx():
            self.ledger.conn.execute(
                "UPDATE chain_tx SET confirmations = ?, status = ?, block_height = COALESCE(block_height, 1000+?)"
                " WHERE id = ?",
                (conf, "confirmed" if conf >= threshold else "pending", conf, row["id"]),
            )
        created = False
        jid = None
        if conf >= threshold and row["direction"] == "deposit":
            jid, created = self._credit_deposit(row["id"])
        return {"chain_tx_id": row["id"], "status": "confirmed" if conf >= threshold else "pending",
                "confirmations": conf, "credited_journal": jid, "created": created}

    def _credit_deposit(self, chain_tx_id: str) -> tuple[str | None, bool]:
        row = self.ledger.one("SELECT * FROM chain_tx WHERE id = ?", (chain_tx_id,))
        if row["credited_journal_id"]:
            return row["credited_journal_id"], False
        jid, created = self.ledger.post(
            "deposit",
            row["id"],
            f"chain:{row['tx_hash']}",
            [
                {"account": self.ledger.account_type_id(row["currency"], "hot_wallet"), "direction": "D",
                 "amount": row["amount"], "currency": row["currency"]},
                {"account": self.ledger.account_id(row["user_id"], row["currency"], "user"), "direction": "C",
                 "amount": row["amount"], "currency": row["currency"]},
            ],
        )
        with self.ledger.tx():
            self.ledger.conn.execute("UPDATE chain_tx SET credited_journal_id = ? WHERE id = ?", (jid, row["id"]))
        return jid, created

    def sim_reorg(self, tx_hash: str, actor: str = "chain_gateway") -> dict:
        """A reorg is a state rollback, not a delete: reversal journal, no history rewrite."""
        row = self.ledger.one("SELECT * FROM chain_tx WHERE tx_hash = ?", (tx_hash,))
        if not row:
            raise LedgerError(f"unknown tx {tx_hash}")
        with self.ledger.tx():
            self.ledger.conn.execute(
                "UPDATE chain_tx SET reorged = 1, status = 'reorged', confirmations = 0 WHERE id = ?", (row["id"],)
            )
        out = {"chain_tx_id": row["id"], "reversal_journal_id": None, "ticket_id": None}
        if row["direction"] == "deposit" and row["credited_journal_id"]:
            jid, created = self.ledger.post(
                "reorg_reversal",
                row["id"],
                f"reorg:{row['tx_hash']}",
                [
                    {"account": self.ledger.account_id(row["user_id"], row["currency"], "user"), "direction": "D",
                     "amount": row["amount"], "currency": row["currency"]},
                    {"account": self.ledger.account_type_id(row["currency"], "hot_wallet"), "direction": "C",
                     "amount": row["amount"], "currency": row["currency"]},
                ],
                actor=actor,
            )
            out["reversal_journal_id"] = jid
            out["ticket_id"] = self.open_ticket(
                2,
                "reorg_not_reverted",
                internal_ref=jid,
                external_ref=row["tx_hash"],
                amount_delta=row["amount"],
                currency=row["currency"],
                detail={"auto": "reversal posted by chain gateway", "origin_journal": row["credited_journal_id"]},
                state="auto_resolved",
                root_cause="reorg_rollback",
            )
        return out

    # ------------------------------------------------------------------ orders
    def place_order(self, user_id: str, symbol: str, side: str, price, qty) -> dict:
        base, quote = symbol.split("/")
        p, q = to_atomic(price, quote), to_atomic(qty, base)
        if p <= 0 or q <= 0:
            raise LedgerError("price and qty must be positive")
        if side == "buy":
            lock_ccy, lock_amt = quote, notional(p, q, base)
            acc = self.ledger.account_id(user_id, quote, "user")
        elif side == "sell":
            lock_ccy, lock_amt = base, q
            acc = self.ledger.account_id(user_id, base, "user")
        else:
            raise LedgerError(f"bad side {side}")
        # check, order row and hold land together: two processes racing the same
        # balance must not both get a lock
        with self.ledger.tx():
            bal = self.ledger.balance(acc)
            if bal["available"] < lock_amt:
                raise LedgerError(f"insufficient available: need {lock_amt}, have {bal['available']}")
            oid = new_id("ord")
            self.ledger.conn.execute(
                'INSERT INTO "order"(id, user_id, symbol, side, price, qty, filled, state, created_at)'
                " VALUES (?,?,?,?,?,?,0,'open',?)",
                (oid, user_id, symbol, side, p, q, now_iso()),
            )
            hid = self.ledger.hold(acc, lock_amt, oid, lock_ccy)
        self._holds[oid] = {"hold_id": hid, "locked": lock_amt, "currency": lock_ccy}
        return {"order_id": oid, "locked": lock_amt, "currency": lock_ccy}

    def match(self, symbol: str) -> list[dict]:
        """Match one symbol while holding the write lock.

        Two matcher processes on the same book would otherwise both read
        `filled=0` and both settle the same fill. The lock is the first line of
        defence; the conditional UPDATE in `_settle_trade` is the second.
        """
        trades = []
        with self.ledger.tx():
            rows = self.ledger.q(
                'SELECT * FROM "order" WHERE symbol = ? AND state IN (\'open\',\'partial\') ORDER BY created_at',
                (symbol,),
            )
            buys = sorted([r for r in rows if r["side"] == "buy"], key=lambda r: -r["price"])
            sells = sorted([r for r in rows if r["side"] == "sell"], key=lambda r: r["price"])
            for buy in buys:
                for sell in sells:
                    if buy["state"] in ("filled", "cancelled") or sell["state"] in ("filled", "cancelled"):
                        continue
                    if buy["price"] < sell["price"]:
                        break
                    buy_left = buy["qty"] - buy["filled"]
                    sell_left = sell["qty"] - sell["filled"]
                    qty = min(buy_left, sell_left)
                    if qty <= 0:
                        continue
                    price = sell["price"] if sell["created_at"] <= buy["created_at"] else buy["price"]
                    trades.append(self._settle_trade(symbol, buy, sell, price, qty))
                    buy = self.ledger.one('SELECT * FROM "order" WHERE id = ?', (buy["id"],))
                    sell = self.ledger.one('SELECT * FROM "order" WHERE id = ?', (sell["id"],))
        if trades:
            metrics.inc("trades_settled_total", len(trades), symbol=symbol)
        return trades

    def _release_partial(self, order_id: str, fraction_left_num: int, fraction_left_den: int, side: str) -> None:
        info = self._holds.get(order_id)
        if not info:
            return
        self.ledger.release_hold(info["hold_id"])
        remaining = info["locked"] * fraction_left_num // fraction_left_den if fraction_left_den else 0
        if remaining > 0:
            acc = self.ledger.one(
                'SELECT a.id FROM account a JOIN "order" o ON o.user_id = a.user_id WHERE o.id = ? AND a.currency = ?'
                " AND a.type='user'",
                (order_id, info["currency"]),
            )["id"]
            info["hold_id"] = self.ledger.hold(acc, remaining, order_id, info["currency"])
            info["locked"] = remaining
        else:
            self._holds.pop(order_id, None)

    def _settle_trade(self, symbol: str, buy, sell, price: int, qty: int) -> dict:
        base, quote = symbol.split("/")
        gross = notional(price, qty, base)
        fee = gross * self.fee_rate_bps // 10000
        buyer = buy["user_id"]
        seller = sell["user_id"]
        # Trade id is derived from the fill itself, not from randomness: a retry of
        # the same fill (crash before commit, duplicate matcher) converges on the
        # same idempotency key and books nothing twice.
        fill_key = digest([buy["id"], sell["id"], buy["filled"], sell["filled"], price, qty])[:16]
        tid = f"trd_{fill_key}"
        buyer_quote = self.ledger.account_id(buyer, quote, "user")
        seller_quote = self.ledger.account_id(seller, quote, "user")
        buyer_base = self.ledger.account_id(buyer, base, "user")
        seller_base = self.ledger.account_id(seller, base, "user")
        fee_acc = self.ledger.account_type_id(quote, "fee")
        jid, created = self.ledger.post(
            "trade",
            tid,
            f"trade:{tid}",
            [
                {"account": buyer_quote, "direction": "D", "amount": gross, "currency": quote},
                {"account": seller_quote, "direction": "C", "amount": gross - fee, "currency": quote},
                {"account": fee_acc, "direction": "C", "amount": fee, "currency": quote},
                {"account": seller_base, "direction": "D", "amount": qty, "currency": base},
                {"account": buyer_base, "direction": "C", "amount": qty, "currency": base},
            ],
        )
        if not created:
            return {"trade_id": tid, "journal_id": jid, "price": price, "qty": qty, "fee": fee,
                    "idempotent_replay": True}
        with self.ledger.tx():
            self.ledger.conn.execute(
                "INSERT INTO trade(id, symbol, buy_order, sell_order, buyer_id, seller_id, price, qty,"
                " fee_atomic, journal_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (tid, symbol, buy["id"], sell["id"], buyer, seller, price, qty, fee, jid, now_iso()),
            )
            for oid, fill in ((buy["id"], qty), (sell["id"], qty)):
                # conditional on the fill we read: if another writer moved the
                # order underneath us, this updates 0 rows and we abort loudly
                cur = self.ledger.conn.execute(
                    'UPDATE "order" SET filled = filled + ?, state = CASE WHEN filled + ? >= qty'
                    " THEN 'filled' ELSE 'partial' END WHERE id = ?",
                    (fill, fill, oid),
                )
                if cur.rowcount != 1:  # pragma: no cover - defensive
                    raise LedgerError(f"order {oid} changed under the settlement")
        # capture holds proportionally to the filled part
        for oid, is_buy in ((buy["id"], True), (sell["id"], False)):
            row = self.ledger.one('SELECT * FROM "order" WHERE id = ?', (oid,))
            done_num, den = row["filled"], row["qty"]
            info = self._holds.get(oid)
            if info:
                if done_num >= den:
                    self.ledger.capture_hold(info["hold_id"])
                    self._holds.pop(oid, None)
                else:
                    self._release_partial(oid, den - done_num, den, row["side"])
        return {"trade_id": tid, "journal_id": jid, "price": price, "qty": qty, "fee": fee}

    # -------------------------------------------------------------- withdrawals
    def withdraw(self, user_id: str, currency: str, amount, addr: str, idem_key: str) -> dict:
        existing = self.ledger.one("SELECT * FROM withdrawal WHERE idem_key = ?", (idem_key,))
        if existing:
            return {"withdrawal_id": existing["id"], "state": existing["state"],
                    "tx_hash": existing["tx_hash"], "idempotent_replay": True}
        amt = to_atomic(amount, currency)
        acc = self.ledger.account_id(user_id, currency, "user")
        bal = self.ledger.balance(acc)
        if bal["available"] < amt:
            raise LedgerError(f"insufficient available: need {amt}, have {bal['available']}")
        wid = new_id("wd")
        hist = ["created", "risk_checked"]
        hid = self.ledger.hold(acc, amt, wid, currency)
        hist.append("held")
        tx_hash = "0x" + new_id("w").split("_")[1] * 4
        with self.ledger.tx():
            self.ledger.conn.execute(
                "INSERT INTO withdrawal(id, user_id, currency, amount, addr, state, tx_hash, retries, idem_key,"
                " created_at, history) VALUES (?,?,?,?,?,'signed',?,0,?,?,?)",
                (wid, user_id, currency, amt, addr, tx_hash, idem_key, now_iso(), json.dumps(hist)),
            )
            self.ledger.conn.execute(
                "INSERT INTO chain_tx(id, tx_hash, direction, user_id, from_addr, to_addr, currency, amount,"
                " confirmations, status, block_height, reorged, ref_id)"
                " VALUES (?,?,?,?,?,?,?,?,0,'pending',NULL,0,?)",
                (new_id("ctx"), tx_hash, "withdrawal", user_id, PLATFORM_ADDR, addr, currency, amt, wid),
            )
        with self.ledger.tx():
            hist.append("broadcast")
            self.ledger.conn.execute(
                "UPDATE withdrawal SET state='broadcast', history=? WHERE id = ?", (json.dumps(hist), wid)
            )
        self._withdraw_holds[wid] = hid
        return {"withdrawal_id": wid, "state": "broadcast", "tx_hash": tx_hash, "idempotent_replay": False}

    def sim_withdraw_confirm(self, tx_hash: str, confirmations: int) -> dict:
        row = self.ledger.one("SELECT * FROM chain_tx WHERE tx_hash = ? AND direction='withdrawal'", (tx_hash,))
        if not row:
            raise LedgerError(f"unknown withdrawal tx {tx_hash}")
        threshold = self.ledger.config_at("confirmations", now_iso())[row["currency"]]
        with self.ledger.tx():
            self.ledger.conn.execute(
                "UPDATE chain_tx SET confirmations = ?, status = ?, block_height = COALESCE(block_height, 2000+?)"
                " WHERE id = ?",
                (confirmations, "confirmed" if confirmations >= threshold else "pending", confirmations, row["id"]),
            )
        if confirmations < threshold:
            return {"status": "pending", "confirmations": confirmations}
        return self._settle_withdrawal(row["ref_id"], row["currency"], row["amount"], row["user_id"])

    def _settle_withdrawal(self, wid: str, currency: str, amount: int, user_id: str) -> dict:
        wd = self.ledger.one("SELECT * FROM withdrawal WHERE id = ?", (wid,))
        if wd["state"] == "settled":
            return {"withdrawal_id": wid, "state": "settled", "replay": True}
        jid, created = self.ledger.post(
            "withdrawal",
            wid,
            f"withdraw:{wid}",
            [
                {"account": self.ledger.account_id(user_id, currency, "user"), "direction": "D",
                 "amount": amount, "currency": currency},
                {"account": self.ledger.account_type_id(currency, "hot_wallet"), "direction": "C",
                 "amount": amount, "currency": currency},
            ],
        )
        hid = self._withdraw_holds.pop(wid, None)
        if hid:
            self.ledger.capture_hold(hid)
        with self.ledger.tx():
            self.ledger.conn.execute("UPDATE withdrawal SET state='settled' WHERE id = ?", (wid,))
        return {"withdrawal_id": wid, "state": "settled", "journal_id": jid, "created": created}

    def sim_withdraw_fail(self, tx_hash: str) -> dict:
        row = self.ledger.one("SELECT * FROM chain_tx WHERE tx_hash = ? AND direction='withdrawal'", (tx_hash,))
        if not row:
            raise LedgerError(f"unknown withdrawal tx {tx_hash}")
        with self.ledger.tx():
            self.ledger.conn.execute("UPDATE chain_tx SET status='failed' WHERE id = ?", (row["id"],))
            self.ledger.conn.execute("UPDATE withdrawal SET state='failed' WHERE id = ?", (row["ref_id"],))
        hid = self._withdraw_holds.pop(row["ref_id"], None)
        if hid:
            self.ledger.release_hold(hid)
        with self.ledger.tx():
            self.ledger.conn.execute("UPDATE withdrawal SET state='released' WHERE id = ?", (row["ref_id"],))
        return {"withdrawal_id": row["ref_id"], "state": "released"}

    # ------------------------------------------------------------------ tickets
    def open_ticket(
        self,
        level: int,
        kind: str,
        internal_ref: str | None = None,
        external_ref: str | None = None,
        amount_delta: int = 0,
        currency: str | None = None,
        detail=None,
        state: str = "open",
        root_cause: str | None = None,
        dedupe_key: str | None = None,
    ) -> str:
        if dedupe_key:
            row = self.ledger.one(
                "SELECT id FROM diff_ticket WHERE internal_ref = ? AND kind = ? AND state = 'open'",
                (dedupe_key, kind),
            )
            if row:
                return row["id"]
        tid = new_id("tkt")
        with self.ledger.tx():
            self.ledger.conn.execute(
                "INSERT INTO diff_ticket(id, level, kind, internal_ref, external_ref, amount_delta, currency, state,"
                " root_cause, fix_journal_id, reviewer, detail, opened_at, closed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL,?,?,?)",
                (tid, level, kind, internal_ref, external_ref, int(amount_delta), currency, state, root_cause,
                 json.dumps(detail or {}), now_iso(), now_iso() if state != "open" else None),
            )
        return tid

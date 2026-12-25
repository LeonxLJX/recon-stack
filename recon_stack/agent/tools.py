"""Read-only tool layer for the investigation agent.

Everything the agent can touch lives here. There is no write path: the module
exposes no function that mutates the ledger, and each tool is whitelisted per
business type. Results are trimmed before they reach the model, because a raw
ledger dump is what usually kills the context window (and the budget).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..common import digest, from_atomic, new_id, now_iso
from ..ledger.core import Ledger
from ..ledger.exchange import Exchange

# tool -> allowed business types that may call it
TOOL_WHITELIST = {
    "ledger_query": {"deposit", "withdrawal", "trade", "reorg_reversal", "*"},
    "balance_snapshot": {"deposit", "withdrawal", "trade", "*"},
    "chain_query": {"deposit", "withdrawal", "*"},
    "order_query": {"trade", "*"},
    "state_query": {"withdrawal"},          # a withdrawal state machine says nothing about trades
    "config_query": {"trade", "withdrawal", "deposit", "*"},
    "ticket_search": {"*"},
}

MAX_RESULT_CHARS = 1200


@dataclass
class ToolCall:
    tool: str
    args: dict
    ok: bool
    latency_ms: int
    error_code: str | None
    data: dict
    result_digest: str

    def to_dict(self) -> dict:
        return {"tool": self.tool, "args": self.args, "ok": self.ok, "latency_ms": self.latency_ms,
                "error_code": self.error_code, "result_digest": self.result_digest, "data": self.data}


@dataclass
class ToolLayer:
    ledger: Ledger
    exchange: Exchange | None = None
    calls: list[ToolCall] = field(default_factory=list)
    _idem_seen: dict = field(default_factory=dict)
    timeout_ms: int = 5000
    broken: set = field(default_factory=set)

    # ------------------------------------------------------------------ plumbing
    def _trim(self, data: dict, keep: list[str] | None = None) -> dict:
        if keep:
            data = {k: v for k, v in data.items() if k in keep}
        import json

        blob = json.dumps(data, default=str)
        if len(blob) <= MAX_RESULT_CHARS:
            return data
        # keep the head, add a pointer so nothing silently disappears
        trimmed, size = {}, 0
        for k, v in data.items():
            piece = json.dumps(v, default=str)
            if size + len(piece) > MAX_RESULT_CHARS:
                trimmed[k] = "<trimmed>"
                continue
            trimmed[k] = v
            size += len(piece)
        trimmed["_truncated_from_chars"] = len(blob)
        return trimmed

    def call(self, tool_name: str, biz_type: str = "any", **args) -> ToolCall:
        allowed = TOOL_WHITELIST.get(tool_name)
        if allowed is None:
            raise PermissionError(f"tool {tool_name!r} is not in the whitelist")
        if biz_type not in allowed and "*" not in allowed:
            raise PermissionError(f"tool {tool_name!r} not allowed for biz_type={biz_type}")
        fn = getattr(self, f"_t_{tool_name}")
        from time import perf_counter

        t0 = perf_counter()
        if tool_name in self.broken:
            # an outage is data the agent has to reason about, not an exception to swallow
            data, ok, err = {"error": f"{tool_name} unavailable (simulated outage)"}, False, "ToolUnavailable"
            latency = int((perf_counter() - t0) * 1000)
            call = ToolCall(tool_name, args, ok, latency, err, data, digest(data))
            self.calls.append(call)
            return call
        try:
            data = fn(**args)
            ok, err = True, None
        except Exception as exc:  # tool failures are data, not crashes
            data, ok, err = {"error": str(exc)}, False, type(exc).__name__
        latency = int((perf_counter() - t0) * 1000)
        call = ToolCall(tool_name, args, ok, latency, err, self._trim(data), digest(data))
        self.calls.append(call)
        return call

    # -------------------------------------------------------------------- tools
    def _t_ledger_query(self, biz_id: str | None = None, journal_id: str | None = None, limit: int = 5) -> dict:
        rows = []
        if journal_id:
            j = self.ledger.journal_with_lines(journal_id)
            rows.append({"journal": j["journal"], "entries": j["entries"]})
        if biz_id:
            for j in self.ledger.q("SELECT * FROM journal WHERE biz_id = ? ORDER BY created_at DESC LIMIT ?",
                                   (biz_id, limit)):
                entries = [
                    {"account": e["account_id"], "account_type": self.ledger.one(
                        "SELECT type, user_id, currency FROM account WHERE id = ?", (e["account_id"],))["type"],
                     "direction": e["direction"], "amount": e["amount"], "currency": e["currency"]}
                    for e in self.ledger.q("SELECT * FROM entry WHERE journal_id = ? ORDER BY seq", (j["id"],))
                ]
                rows.append({"journal": dict(j), "entries": entries})
        return {"journals": rows, "count": len(rows)}

    def _t_balance_snapshot(self, user_id: str | None = None, account_id: str | None = None) -> dict:
        if account_id:
            return self.ledger.balance(account_id)
        if not user_id:
            raise ValueError("user_id or account_id required")
        out = {}
        for acc in self.ledger.q("SELECT * FROM account WHERE user_id = ?", (user_id,)):
            out[acc["currency"]] = self.ledger.balance(acc["id"])
        return {"user_id": user_id, "balances": out}

    def _t_chain_query(self, tx_hash: str) -> dict:
        row = self.ledger.one("SELECT * FROM chain_tx WHERE tx_hash = ?", (tx_hash,))
        if not row:
            return {"found": False, "tx_hash": tx_hash}
        return {"found": True, "tx_hash": row["tx_hash"], "direction": row["direction"], "currency": row["currency"],
                "amount": row["amount"], "amount_human": from_atomic(row["amount"]),
                "confirmations": row["confirmations"], "status": row["status"], "reorged": bool(row["reorged"]),
                "credited_journal_id": row["credited_journal_id"], "block_height": row["block_height"],
                "ref_id": row["ref_id"]}

    def _t_order_query(self, order_id: str) -> dict:
        o = self.ledger.one('SELECT * FROM "order" WHERE id = ?', (order_id,))
        if not o:
            return {"found": False, "order_id": order_id}
        trades = [dict(t) for t in self.ledger.q("SELECT id, price, qty, fee_atomic, journal_id FROM trade"
                                                 " WHERE buy_order = ? OR sell_order = ?", (order_id, order_id))]
        holds = [dict(h) for h in self.ledger.q("SELECT id, amount, state, created_at FROM hold WHERE biz_id = ?",
                                                (order_id,))]
        return {"found": True, "order": dict(o), "trades": trades, "holds": holds}

    def _t_state_query(self, withdrawal_id: str) -> dict:
        w = self.ledger.one("SELECT * FROM withdrawal WHERE id = ?", (withdrawal_id,))
        if not w:
            return {"found": False, "withdrawal_id": withdrawal_id}
        import json

        return {"found": True, "withdrawal_id": withdrawal_id, "state": w["state"], "amount": w["amount"],
                "amount_human": from_atomic(w["amount"]), "tx_hash": w["tx_hash"],
                "created_at": w["created_at"], "history": json.loads(w["history"] or "[]"),
                "retries": w["retries"]}

    def _t_config_query(self, name: str, ts: str | None = None) -> dict:
        ts = ts or now_iso()
        hist = self.ledger.config_at(name, ts)
        cur = self.ledger.config_current(name)
        versions = [dict(r) for r in self.ledger.q(
            "SELECT name, version, value, effective_from FROM config_version WHERE name = ? ORDER BY version", (name,)
        )]
        return {"name": name, "at": ts, "value_at_ts": hist, "value_current": cur, "versions": versions,
                "drift": hist != cur}

    def _t_ticket_search(self, kind: str | None = None, limit: int = 5) -> dict:
        if kind:
            rows = self.ledger.q(
                "SELECT id, kind, root_cause, state, amount_delta, currency, opened_at FROM diff_ticket"
                " WHERE kind = ? ORDER BY opened_at DESC LIMIT ?", (kind, limit))
        else:
            rows = self.ledger.q(
                "SELECT id, kind, root_cause, state, amount_delta, currency, opened_at FROM diff_ticket"
                " ORDER BY opened_at DESC LIMIT ?", (limit,))
        return {"tickets": [dict(r) for r in rows], "count": len(rows)}

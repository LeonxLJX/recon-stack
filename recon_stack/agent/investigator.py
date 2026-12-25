"""The investigation agent: plan -> probe -> rule -> (model fallback) -> verdict.

Four budget gates (steps, tokens, wall clock, money) and a checkpoint after every
step. If a tool times out or the process dies mid-investigation, `resume` picks up
from the last completed step instead of starting over - and the idempotency keys
mean re-running a probe cannot double-charge or double-book.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from ..common import digest, new_id, now_iso
from ..ledger.core import Ledger
from . import rules as rule_mod
from .tools import ToolLayer

DEFAULT_BUDGET = {
    "max_steps": 15,
    "max_tokens": 30_000,
    "max_seconds": 60.0,
    "max_cost_usd": 0.02,
}

BIZ_TYPE_FOR_TOOL = {"state_query": "withdrawal", "order_query": "trade"}

TOKEN_PRICE_USD = 0.0000006  # blended estimate, used only for the budget gate


@dataclass
class Investigation:
    id: str
    diff: dict
    state: str = "opened"
    steps: list[dict] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    tokens: int = 0
    cost_usd: float = 0.0
    started_at: float = field(default_factory=time.time)
    verdict: dict | None = None
    ev: dict = field(default_factory=dict)
    evidence_index: dict = field(default_factory=dict)
    stop_reason: str | None = None

    def to_dict(self) -> dict:
        return {"id": self.id, "diff": self.diff, "state": self.state, "steps": self.steps,
                "evidence": self.evidence, "tokens": self.tokens, "cost_usd": round(self.cost_usd, 6),
                "verdict": self.verdict, "stop_reason": self.stop_reason,
                "ev": self.ev, "evidence_index": self.evidence_index,
                "elapsed_ms": int((time.time() - self.started_at) * 1000)}


class Investigator:
    def __init__(self, ledger: Ledger, exchange=None, budget: dict | None = None, persist: bool = True,
                 broken_tools: set | None = None):
        self.ledger = ledger
        self.tools = ToolLayer(ledger, exchange)
        if broken_tools:
            self.tools.broken = set(broken_tools)
        self.budget = {**DEFAULT_BUDGET, **(budget or {})}
        self.persist = persist
        self._clock = time.time

    # -------------------------------------------------------------------- plan
    def plan(self, diff: dict) -> list[tuple[str, str, dict]]:
        """(evidence_key, tool, args) - the identity probes, cheapest first.

        Config probes are deliberately *not* here: you cannot ask "which fee version
        applied" until you know when the business happened, so they are added after
        the ledger answers (see `follow_ups`). Asking with `now()` is the classic
        bug that makes the agent call every drift an amount mismatch.
        """
        kind = diff["kind"]
        internal, external = diff.get("internal_ref"), diff.get("external_ref")
        probes: list[tuple[str, str, dict]] = []
        if internal:
            arg_key = "journal_id" if str(internal).startswith("jrnl") else "biz_id"
            probes.append(("ledger_query", "ledger_query", {arg_key: internal}))
        if external and str(external).startswith("0x"):
            probes.append(("chain_query", "chain_query", {"tx_hash": external}))
        if kind in ("state_mismatch", "in_flight") and internal:
            probes.append(("state_query", "state_query", {"withdrawal_id": internal}))
        if kind == "duplicate_entry" and not internal:
            probes.append(("ticket_search", "ticket_search", {"kind": kind}))
        if not probes:
            probes.append(("ticket_search", "ticket_search", {}))
        return probes[: self.budget["max_steps"]]

    @staticmethod
    def _journal_ts(ev: dict) -> str | None:
        journals = (ev.get("ledger_query") or {}).get("journals") or []
        for j in journals:
            ts = (j.get("journal") or {}).get("created_at")
            if ts:
                return ts
        return None

    def follow_ups(self, diff: dict, ev: dict) -> list[tuple[str, str, dict]]:
        """Probes that only make sense once earlier evidence is in."""
        extra: list[tuple[str, str, dict]] = []
        kind = diff["kind"]
        chain = ev.get("chain_query") or {}
        if chain.get("found") and chain.get("ref_id") and "ledger_query" not in ev:
            extra.append(("ledger_query", "ledger_query", {"biz_id": chain["ref_id"]}))
        if kind in ("amount_mismatch", "fee_dust", "config_drift"):
            ts = self._journal_ts(ev) or now_iso()
            if "config_query" not in ev:
                extra.append(("config_query", "config_query", {"name": "fee_rate_bps", "ts": ts}))
            if "config_query_dust" not in ev:
                extra.append(("config_query_dust", "config_query", {"name": "dust_threshold", "ts": ts}))
        return extra

    # ------------------------------------------------------------------ probe
    def _probe(self, inv: Investigation, key: str, tool: str, args: dict) -> dict:
        biz_type = args.pop("_biz_type", "any")
        call = self.tools.call(tool, biz_type=BIZ_TYPE_FOR_TOOL.get(tool, biz_type), **args)
        est_tokens = max(20, len(json.dumps(call.data, default=str)) // 4)
        inv.tokens += est_tokens
        inv.cost_usd += est_tokens * TOKEN_PRICE_USD
        inv.steps.append({"seq": len(inv.steps) + 1, "tool": tool, "args": args,
                          "args_hash": digest(args), "result_digest": call.result_digest,
                          "latency_ms": call.latency_ms, "ok": call.ok, "error_code": call.error_code,
                          "tokens": est_tokens, "ts": now_iso()})
        if not call.ok:
            return {}
        ev_id = new_id("ev")
        inv.evidence.append({"id": ev_id, "kind": tool, "ref": json.dumps(args, default=str)[:200],
                             "excerpt": json.dumps(call.data, default=str)[:400], "key": key})
        return {key: call.data, "_evid": ev_id}

    def _checkpoint(self, inv: Investigation) -> None:
        if not self.persist:
            return
        with self.ledger.conn:
            self.ledger.conn.execute(
                "INSERT INTO agent_checkpoint(id, investigation_id, step_no, state, version, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (new_id("ckpt"), inv.id, len(inv.steps), json.dumps(inv.to_dict()), 1, now_iso()),
            )

    def _over_budget(self, inv: Investigation) -> str | None:
        if len(inv.steps) >= self.budget["max_steps"]:
            return "max_steps"
        if inv.tokens >= self.budget["max_tokens"]:
            return "max_tokens"
        if time.time() - inv.started_at >= self.budget["max_seconds"]:
            return "max_seconds"
        if inv.cost_usd >= self.budget["max_cost_usd"]:
            return "max_cost"
        return None

    # -------------------------------------------------------------- investigate
    def investigate(self, diff: dict, inv_id: str | None = None, done_keys: set[str] | None = None,
                    prior_ev: dict | None = None, prior_ids: dict | None = None,
                    prior_evidence: list | None = None) -> dict:
        inv = Investigation(id=inv_id or new_id("inv"), diff=diff, state="investigating")
        done_keys = done_keys or set()
        ev: dict = dict(prior_ev or {})
        evidence_ids: dict[str, str] = dict(prior_ids or {})
        inv.evidence = list(prior_evidence or [])

        queue = self.plan(diff)
        i = 0
        while i < len(queue):
            key, tool, args = queue[i]
            i += 1
            if key in done_keys:
                continue
            reason = self._over_budget(inv)
            if reason:
                inv.state, inv.stop_reason = "budget_exhausted", reason
                break
            got = self._probe(inv, key, tool, dict(args))
            if got:
                ev_id = got.pop("_evid")
                ev.update(got)
                evidence_ids[key] = ev_id
            inv.ev, inv.evidence_index = ev, evidence_ids
            self._checkpoint(inv)
            verdict = rule_mod.classify(diff, ev, {"evidence_ids": evidence_ids})
            if verdict:
                inv.verdict = verdict.to_dict()
                inv.state = "verdict_ready"
                break
            for extra in self.follow_ups(diff, ev):
                if extra[0] not in evidence_ids and extra not in queue[i:]:
                    queue.append(extra)

        if inv.verdict is None and ev:
            hit = rule_mod.classify(diff, ev, {"evidence_ids": evidence_ids})
            if hit:
                inv.verdict = hit.to_dict()
                inv.state = "verdict_ready"
        if inv.verdict is None:
            verdict = rule_mod.fallback_reasoner(diff, ev, {"evidence_ids": evidence_ids})
            inv.verdict = verdict.to_dict()
            inv.state = "abstained" if verdict.needs_human else "verdict_ready"

        # a verdict may only cite evidence that actually exists
        present = {e["id"] for e in inv.evidence}
        verdict = rule_mod.Verdict(**{k: inv.verdict[k] for k in
                                      ("root_cause", "action", "confidence", "needs_human", "rationale", "evidence")})
        verdict.rule = inv.verdict.get("rule")
        rule_mod.validate(verdict, present)
        inv.verdict = verdict.to_dict()
        inv.state = "needs_human" if verdict.needs_human else "done"
        self._checkpoint(inv)
        out = inv.to_dict()
        out["evidence_index"] = evidence_ids
        return out

    # ------------------------------------------------------------------- resume
    def resume(self, inv_id: str) -> dict:
        row = self.ledger.one(
            "SELECT * FROM agent_checkpoint WHERE investigation_id = ? ORDER BY rowid DESC LIMIT 1", (inv_id,)
        )
        if not row:
            raise ValueError(f"no checkpoint for {inv_id}")
        state = json.loads(row["state"])
        if state.get("verdict") and state.get("state") in ("done", "needs_human", "abstained", "verdict_ready"):
            return state
        done = {e["key"] for e in state.get("evidence", [])}
        return self.investigate(state["diff"], inv_id=inv_id, done_keys=done,
                                prior_ev=state.get("ev"), prior_ids=state.get("evidence_index"),
                                prior_evidence=state.get("evidence"))

    def ticket_draft(self, inv: dict) -> dict:
        """Human-approval payload. The agent never writes the ledger itself."""
        v = inv["verdict"]
        return {
            "investigation_id": inv["id"],
            "diff": inv["diff"],
            "root_cause": v["root_cause"],
            "proposed_action": v["action"],
            "confidence": v["confidence"],
            "requires_approval": True,
            "evidence_ids": v["evidence"],
            "rationale": v["rationale"],
            "cost_usd": inv["cost_usd"],
            "tokens": inv["tokens"],
            "guardrail": "read-only agent; no ledger write path exposed",
        }

"""Rule-first attribution.

Rules decide whenever they can, because most reconciliation diffs are boring and
deterministic: a missing journal is a missing journal. The model is the fallback,
not the default, and it must argue from evidence ids that came out of tools.

The rule table is the asset of this module - a prompt would never make these
calls reproducible or auditable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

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

ACTIONS = ["reverse", "supplement", "wait", "contact_channel", "no_action", "escalate"]


@dataclass
class Verdict:
    root_cause: str
    action: str
    confidence: str  # high | medium | low
    needs_human: bool
    rationale: str
    evidence: list[str] = field(default_factory=list)
    rule: str | None = None
    valid: bool = True
    invalid_reason: str | None = None

    def to_dict(self) -> dict:
        return {"root_cause": self.root_cause, "action": self.action, "confidence": self.confidence,
                "needs_human": self.needs_human, "rationale": self.rationale, "evidence": self.evidence,
                "rule": self.rule, "valid": self.valid, "invalid_reason": self.invalid_reason}


def _abs_delta(diff: dict) -> int:
    return abs(int(diff.get("amount_delta") or 0))


def _threshold(cfg: dict) -> int | None:
    """dust_threshold is stored per currency; without a currency take the max."""
    v = (cfg or {}).get("value_current")
    if isinstance(v, dict):
        return max((int(x) for x in v.values()), default=None)
    if isinstance(v, int):
        return v
    return None


def _matches_previous_rate(diff: dict, cfg: dict) -> int | None:
    """If the booked fee equals a *previous* rate applied to the same notional,
    the diff is a config drift, not an accounting error. Arithmetic on evidence."""
    import json

    detail = diff.get("detail") or {}
    booked = detail.get("booked_fee")
    expected = detail.get("expected_fee")
    cur_rate = cfg.get("value_current")
    versions = cfg.get("versions") or []
    if booked is None or expected is None or not isinstance(cur_rate, int) or cur_rate == 0 or len(versions) < 2:
        return None
    gross = int(expected) * 10000 // cur_rate
    for v in versions:
        try:
            rate = int(json.loads(v["value"]))
        except (TypeError, ValueError, KeyError):
            continue
        if rate == cur_rate:
            continue
        if int(booked) == gross * rate // 10000:
            return rate
    return None


def classify(diff: dict, ev: dict, ctx: dict | None = None) -> Verdict | None:
    """Return a verdict when a rule fires, else None (agent falls through to the model)."""
    ctx = ctx or {}
    kind = diff["kind"]
    evid = ctx.get("evidence_ids", {})  # probe name -> evidence id (only ids that exist)

    def eid(*names: str) -> list[str]:
        return [evid[n] for n in names if n in evid]

    # Every rule is gated on the evidence it needs. A rule that fires before its
    # evidence arrives is guesswork with a confidence label - not allowed.
    def missing(*names: str) -> list[str]:
        return [n for n in names if n not in ev]

    # ---- R1 duplicate booking -------------------------------------------------
    if kind == "duplicate_entry":
        if missing("ledger_query"):
            return None
        dup = ev.get("ledger_query", {}).get("count", 0)
        return Verdict("duplicate_entry", "reverse", "high", True,
                       f"同一业务对象被记账 {dup} 次；冲正多余的凭证，保留最早一条。",
                       eid("ledger_query"), rule="R1_duplicate")

    # ---- R2 reorg -------------------------------------------------------------
    if kind == "reorg_not_reverted":
        if missing("chain_query"):
            return None
        chain = ev.get("chain_query", {})
        return Verdict("reorg_not_reverted", "reverse", "high", True,
                       f"链上 tx 已 reorg（confirmations={chain.get('confirmations')}, reorged={chain.get('reorged')}），"
                       "但账本未冲正；补一张红字凭证，不删除原分录。",
                       eid("chain_query", "ledger_query"), rule="R2_reorg")

    # ---- R3 fee dust ----------------------------------------------------------
    if kind == "fee_dust":
        if missing("config_query_dust"):
            return None
        thr = _threshold(ev.get("config_query_dust", {}))
        if thr is None:
            return None
        return Verdict("fee_dust", "no_action", "high", False,
                       f"金额差 {_abs_delta(diff)} atomic 在尾差阈值内（{thr}），按政策自动核销并留痕。",
                       eid("config_query_dust", "ledger_query"), rule="R3_dust")

    # ---- R4 in flight ---------------------------------------------------------
    if kind == "in_flight":
        if missing("state_query"):
            return None
        st = ev.get("state_query", {})
        return Verdict("in_flight", "wait", "high", False,
                       f"提现处于 {st.get('state')}，链上尚未确认；属在途，不进差错统计，逾期再升级。",
                       eid("state_query", "chain_query"), rule="R4_in_flight")

    # ---- R5 single sided ------------------------------------------------------
    if kind == "single_sided":
        if missing("chain_query", "ledger_query"):
            return None
        chain = ev.get("chain_query", {})
        ledger = ev.get("ledger_query", {})
        has_chain = bool(chain.get("found"))
        has_book = bool(ledger.get("count"))
        if has_chain and not has_book and chain.get("status") == "confirmed":
            return Verdict("single_sided", "supplement", "high", True,
                           "链上已确认入账/出账，但账本没有对应凭证（记账事务回滚）；按链上事实补记，挂工单审批。",
                           eid("chain_query", "ledger_query"), rule="R5_single_sided_chain_only")
        if has_book and not has_chain:
            return Verdict("single_sided", "escalate", "high", True,
                           "账本有凭证但链上没有对应 tx；可能是广播失败或抓取缺失，需人工核对网关日志，不得直接冲正。",
                           eid("ledger_query", "chain_query"), rule="R5_single_sided_ledger_only")
        return None

    # ---- R6 state mismatch ----------------------------------------------------
    if kind == "state_mismatch":
        if missing("state_query", "chain_query"):
            return None
        st = ev.get("state_query", {})
        chain = ev.get("chain_query", {})
        return Verdict("state_mismatch", "supplement", "high", True,
                       f"本地状态 {st.get('state')} 与链上状态 {chain.get('status')}"
                       f"（confirmations={chain.get('confirmations')}）不一致；以链上确认为准补记/回退状态机。",
                       eid("state_query", "chain_query"), rule="R6_state")

    # ---- R7 amount mismatch: config drift vs real mismatch ---------------------
    if kind == "amount_mismatch":
        if missing("config_query", "config_query_dust", "ledger_query"):
            return None
        cfg = ev.get("config_query", {}) or {}
        versions = cfg.get("versions") or []
        delta = _abs_delta(diff)
        thr = _threshold(ev.get("config_query_dust", {}))
        old_rate = _matches_previous_rate(diff, cfg)
        if old_rate is not None:
            return Verdict("config_drift", "reverse", "high", True,
                           f"差额与旧费率一致：booked fee 等于 {old_rate} bps 下的应计值，而当前费率是 "
                           f"{cfg.get('value_current')} bps（共 {len(versions)} 个配置版本）→ 判定配置漂移，"
                           "按业务发生时的历史费率冲正/补记，不改历史分录。",
                           eid("config_query", "ledger_query"), rule="R7_config_drift")
        if isinstance(thr, int) and delta <= thr:
            return Verdict("fee_dust", "no_action", "high", False,
                           f"差额 {delta} atomic 小于尾差阈值 {thr}；按尾差核销。",
                           eid("config_query_dust"), rule="R7_dust_by_delta")
        return Verdict("amount_mismatch", "escalate", "medium", True,
                       f"金额差 {delta} atomic 无法用尾差或配置漂移解释；需要人工核对原始凭证，禁止直接调账。",
                       eid("ledger_query", "chain_query", "config_query"), rule="R7_amount")
    return None


def fallback_reasoner(diff: dict, ev: dict, ctx: dict | None = None) -> Verdict:
    """The probabilistic path: score evidence, and abstain when it is thin.

    Deliberately conservative: no evidence -> low confidence -> human. Guessing is
    worse than saying "I don't know" when the output can move money.
    """
    signals = []
    if ev.get("chain_query", {}).get("found"):
        signals.append("chain_tx")
    if ev.get("ledger_query", {}).get("count"):
        signals.append("journal")
    if ev.get("state_query", {}).get("found"):
        signals.append("state")
    if ev.get("order_query", {}).get("found"):
        signals.append("order")
    if len(signals) >= 2:
        return Verdict("amount_mismatch", "escalate", "low", True,
                       f"规则未命中，仅有证据 {signals}；不足以归因，转人工（弃权）。", [], rule=None)
    return Verdict("amount_mismatch", "escalate", "low", True,
                   f"规则未命中且证据不足（{signals or '无'}）；拒绝猜测，转人工。", [], rule=None)


def validate(verdict: Verdict, evidence_ids: set[str]) -> Verdict:
    """A verdict that cites evidence which does not exist is invalid, full stop."""
    missing = [e for e in verdict.evidence if e not in evidence_ids]
    if missing:
        verdict.valid = False
        verdict.invalid_reason = f"cites non-existent evidence: {missing}"
        verdict.confidence = "low"
        verdict.needs_human = True
    return verdict

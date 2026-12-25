# Runbook — money reconciliation on call

Written for the 03:00 case: you are paged, the number is wrong, and someone is
already asking "are we insolvent?". Everything here maps to a command in this
repo, so it can be rehearsed instead of invented.

Targets this document assumes:

| Signal | Target | Where it comes from |
|---|---|---|
| Time to first diff classification | ≤ 15 min | `recon-stack run --level 0` + agent |
| Time to "are user funds affected" answer | ≤ 5 min | L3 solvency block |
| Unclassified open diffs older than 24 h | 0 | `diff_ticket` where `state='open'` |
| Money-moving journals without an audit row | 0 | `ledger.verify_audit_chain()` |

---

## 0. First 60 seconds — decide whether to stop trading

Stop deposits/withdrawals **immediately**, before diagnosis, if any of these is true:

1. `recon_l3` reports `solvency` with `user_liabilities > custody` on any currency.
2. The same `tx_hash` produced two deposit journals (double credit).
3. Withdrawals are settling locally while the chain shows `pending` older than the in-flight window.
4. Audit chain verification fails (`broken link` / `payload tampered`).

Do **not** stop trading for: single-sided diffs under the dust threshold, in-flight
withdrawals inside the window, or a reorg that already has a reversal journal and a
ticket. Those are noise; stopping the exchange for them costs more than the diff.

```bash
python -m recon_stack.evals.cli recon --level 0        # L1 + L2 + L3 in one pass
python -m recon_stack.evals.cli recon --level 3        # solvency only, fastest
```

---

## 1. The 15-minute triage tree

Work top-down; stop at the first branch that explains the diff.

```
Is the delta in one currency only?
├─ yes → is it a *fee* delta (|delta| ≤ dust_threshold)?
│        ├─ yes → fee_dust. Auto write-off policy applies, no human decision.
│        └─ no  → amount_mismatch. Check config_at(fee_rate_bps, trade.ts) vs config_current().
│                 If the booked rate equals an older config version → config_drift.
└─ no  → is it a *balance* delta between levels, not an amount delta?
         ├─ L1 vs L2 disagree  → single_sided. Which side exists?
         │   ├─ trade without journal   → booking crashed mid-flight; replay the idempotency key.
         │   └─ chain tx without credit → poller missed it; re-run refresh_from_chain.
         └─ L2 vs L3 disagree  → custody vs chain net.
             ├─ chain_net larger      → we hold less than the chain says: cash is missing. Escalate.
             └─ custody larger        → chain data stale/reorged: refresh, then re-check.
```

Mapping to this repo:

| Symptom | Command | Expected output |
|---|---|---|
| Which level, which kind | `recon --level 0` | `counts` keyed by `root_cause` |
| Why did the agent think that | `recon-stack attribution --case <id>` | verdict + evidence ids |
| Was this a config change | `ledger.config_at("fee_rate_bps", ts)` | version-effective value at business time |
| Is the projection lying | `ledger.rebuild_view()` then diff `view_rows()` | must be identical |
| Did a reorg land | `chain_check.py` → `reports/chain_recon.json` | `reorged=1` + reversal journal |
| Is the chain source itself healthy | `BlockstreamClient().tip_height()` | raises `ChainUnavailable` if not |

**Rule of thumb:** if the diff moves when you re-run reconciliation with a newer
watermark, it is a data-staleness problem, not a money problem. If it does not
move, treat it as real money until proven otherwise.

---

## 2. Evidence rules before you touch anything

1. Never adjust a balance by `UPDATE`. Post a compensating journal, with an
   idempotency key, and reference the ticket id.
2. An agent verdict without evidence ids is not evidence. `validate()` marks it
   `invalid` and it must go to a human — do not act on it.
3. Confidence `low` or `needs_human=true` → escalate, even if the guess looks obvious.
4. Anything over the materiality threshold (default: 100 USDT equivalent, per
   diff, per currency) needs a second pair of eyes before the fix journal.

```bash
# what the agent concluded, and on what
python -m recon_stack.evals.cli attribution --case l2-single-sided-3
```

---

## 3. Escalation matrix

| Situation | Who | When | What they need from you |
|---|---|---|---|
| Single diff under materiality, classified, auto-resolvable | on-call engineer | now | ticket only |
| Diff over materiality, root cause known | on-call + treasury ops | 30 min | ticket, delta, affected users, proposed journal |
| Solvency block on any currency | CFO + head of risk + on-call | 15 min, regardless of hour | L3 numbers, custody vs chain, whether withdrawals are frozen |
| Audit chain failure | security + on-call | immediately | first broken seq, what was written around it |
| Reorg deeper than the confirmation threshold | treasury + chain ops | immediately | txids, heights, reversal journals, user comms draft |
| Chain provider (blockstream/indexer) down | on-call | 30 min | `ChainUnavailable` evidence; reconciliation runs on last known tip |

Escalation is not "send a message". It is: ticket id, one-line impact, one-line
proposed action, and the timestamp you will next update. Silence is the failure
mode people remember.

---

## 4. Month-end close checklist

- [ ] `recon --level 0` with `as_of` = the close timestamp, persisted, hash recorded.
- [ ] All `diff_ticket` with `state='open'` either resolved, or explicitly carried with owner + reason.
- [ ] `ledger.verify_balanced()` empty, `verify_audit_chain()` true, `check_integrity()` ok.
- [ ] Proof-of-reserve root published; a known user proof verifies; a forged balance is rejected.
- [ ] L3 sign-off per currency: custody ≥ liabilities, with the delta explained (buffer vs unknown).
- [ ] Config versions screenshot: every rate used during the period has an `effective_from` before its first use.

```bash
python scripts/run_all.py          # full reproducible pass, writes reports/
python -m unittest discover -s tests   # invariants, including kill -9 and 6-process races
```

---

## 5. Postmortem template (fill within 48 h)

1. **What broke** — one sentence, no hedging.
2. **Detected by** — which signal fired; if a human found it first, that is a monitoring gap, say so.
3. **Blast radius** — users affected, currency, amount, whether balances were wrong or only reporting.
4. **Timeline** — first symptom, detection, stop-trading decision, fix, all-clear. Timestamps.
5. **Why the guardrail did not catch it** — the honest answer, e.g. "L2 only compares confirmed txs; this one was pending for 9 minutes".
6. **Fix** — code change, test that would have caught it, and the metric/alert added.

---

## 6. Known gaps in this repo (do not pretend otherwise)

- Single-node SQLite. Real deployment needs a replicated store; the invariants
  survive, the availability story does not.
- No alerting daemon. `reports/` is a snapshot; a production system needs these
  numbers scraped on a schedule (see `recon_stack/ops/metrics.py` for the format).
- One chain provider. Provider outage = no L2/L3 refresh; add a second indexer
  before relying on this for real custody.
- Reorg detection is tip-based, not block-hash based. A same-height reorg with a
  different block would need `get_block_hash` comparison to catch.

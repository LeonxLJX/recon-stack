# Reconciliation policy — who owns the number

A reconciliation program fails for organisational reasons, not arithmetic ones.
This document fixes the arguments before they happen: for every kind of diff,
which side is authoritative, who may approve a fix, and what gets written down.

## 1. Sources of truth, by object

| Object | Authoritative source | Everything else is a claim |
|---|---|---|
| User balance | the ledger's journal stream (entries), never the balance view | the view is a cache; `rebuild_view()` must reproduce it |
| Filled quantity | exchange matching engine output (`trade`) | the ledger must contain a matching journal |
| On-chain movement | the chain (blockstream/own node), at or beyond the confirmation threshold | our `chain_tx` row is a local copy with a timestamp |
| Fee rates, limits, thresholds | `config_version` at the **business timestamp** of the event | current config is irrelevant to an old event |
| Custody balance | sum of hot + cold + insurance accounts | chain net + declared reserve baseline |
| Who approved a write-off | `diff_ticket.reviewer` | nothing else counts |

The asymmetry matters: when the ledger and the chain disagree, the chain decides
whether money moved, and the ledger decides what we owe the user. Those are two
different questions and conflating them is how exchanges lose money twice.

## 2. Diff kinds and their handling

| Kind | Level | Authoritative | Default action | Approval |
|---|---|---|---|---|
| `fee_dust` | L1 | config at trade time | auto write-off under `dust_threshold` | none (policy) |
| `amount_mismatch` | L1/L2 | ledger entries vs expected notional | investigate; post compensating journal if booking was wrong | on-call, 2nd pair if > materiality |
| `config_drift` | L1 | historical config | no money moves; correct the rate going forward, record the period | treasury |
| `duplicate_entry` | L1 | idempotency key | reverse the later journal | on-call |
| `single_sided` | L2 | existence of the other side | complete the missing side from the authoritative system | on-call |
| `state_mismatch` | L2 | chain status vs local state machine | drive local state to match the chain, or fail the withdrawal | on-call |
| `in_flight` | L2 | time window | wait; escalate only past the window | none until window expires |
| `reorg_not_reverted` | L2 | chain | reversal journal + ticket, automatically | none (policy) |

Materiality default: **100 USDT equivalent per diff, per currency, per day**.
Below it, an on-call engineer may act alone. Above it, a second reviewer is
required and the ticket must name them.

## 3. What may never happen

- A balance corrected by `UPDATE`. Entries are append-only at the database level;
  corrections are compensating journals with their own idempotency key.
- A diff closed as `ignored` without an `ignored_reason` in `detail`.
- A fix journal without a `diff_ticket` reference.
- An agent verdict acted on when `valid=false` or `needs_human=true`.
- Re-running reconciliation until the diff disappears without recording which
  input changed between the runs.

## 4. Reporting cadence

| Cadence | Audience | Content |
|---|---|---|
| Every run (automated) | on-call | diff count by kind, watermark, result hash |
| Daily | treasury ops | open tickets, age of oldest open diff, L3 per currency |
| Weekly | risk | trend of diff kinds, top 3 recurring causes, fixes shipped |
| Monthly (close) | CFO / auditors | signed run hash, PoR root, carried diffs with owners |

## 5. The one number that matters

`custody - user_liabilities` per currency. Positive is a buffer. Negative is
insolvency on paper, and no amount of diff classification makes it acceptable.
Everything else in this repository exists to keep that number explainable.

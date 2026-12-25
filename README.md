# recon-stack

A small, runnable exchange money core: **double-entry ledger → three-level reconciliation → AI investigation agent → evaluation harness**. Standard library only, no network, no API key.

```
project C  ledger + recon  ──produces──▶  diff list
      │                                      │
      │ 8 injected faults                    ▼
      │                          project A  recon agent (read-only)
      │                                      │
      └──── same harness ────────▶  project B  eval pipeline
```

The three parts are one system seen from three angles. Every claim in this README is produced by `python scripts/run_all.py` on the machine that ran it, and every number is a measurement, not an estimate.

## Quickstart

```bash
python --version          # 3.11+ (developed on 3.13), no third-party deps
python -m unittest discover -s tests -q      # 34 tests
python scripts/run_all.py                   # reproduces reports/
```

Individual pieces:

```bash
python -m recon_stack.evals.cli faults                 # 8 fault injections: detected / healed?
python -m recon_stack.evals.cli recon --level 0 --por   # L1/L2/L3 + proof-of-reserves check
python -m recon_stack.evals.cli attribution             # agent scored on 160 labeled diffs
python -m recon_stack.evals.cli attribution --stress    # + tool outage / mislabel / distractor
python -m recon_stack.evals.cli run --adapter v2_normalized --with-judge
python -m recon_stack.evals.cli gate --base v1_naive --cand v2_normalized
```

## Measured results

From `python scripts/run_all.py` (Python 3.13.16, Windows 11, SQLite 3.53):

| what | result | where |
|---|---|---|
| 8 fault classes detected or healed | **8/8**, books balanced afterwards, audit hash chain intact | `reports/faults.json` |
| clean book reconciliation | **0 diffs**, rerun gives identical `result_hash`, PoR proof verifies, forged balance rejected | `reports/recon.json` |
| agent accuracy, clean 8-class set (n=160) | **100%** (95% CI 100–100), unflagged error 0% | `reports/attribution_clean.md` |
| agent accuracy, stress set (n=120) | **75.0%** (95% CI 67.5–82.5), abstain 20.8%, high-confidence error **4.2%** | `reports/attribution_stress.md` |
| extraction baseline → normalized (n=500, 3 repeats) | doc pass **35.6% → 75.4%**, macro-F1 **0.774 → 0.978**, CI 95% | `reports/run_v1.md`, `reports/run_v2.md` |
| CI gate (v2 vs v1) | PASS: macro-F1 +0.204, cost +0%, parse-ok 100% | `reports/gate.json` |

Read these honestly:

- **100% on the clean set is not a result, it is a tautology.** The rule table was written against the same 8 classes the cases are generated from, so the clean set measures consistency, not generalization. That is exactly why the stress set exists, and why 75% / 4.2% is the number worth arguing about.
- The two extraction adapters are deterministic regex baselines. They exist so the harness can be exercised offline; they say nothing about any LLM. Swap in your own adapter (see below) and the same metrics, CIs and gates apply.
- Latency is real wall clock for these adapters (sub-millisecond). Cost is $0.00 because nothing calls a paid API; the token column is an estimate at chars/4 and is labelled as such.
- Judge calibration runs against **synthetic demo labels**. It proves the calibration pipeline works, not that the judge is good.

## What each part actually does

### C. Ledger + reconciliation (`recon_stack/ledger/`)

Append-only double entry with the invariants enforced by the database, not by application hope:

- `entry` rows can never be `UPDATE`d or `DELETE`d (SQLite triggers raise). Corrections are reversals in red, never history rewrites.
- One idempotency key ⇒ at most one journal, via a `UNIQUE` index — not a check-then-insert race.
- `entry.seq` is globally increasing and unique, so the event stream can be replayed in order.
- Balance is a projection, rebuildable from entries + holds at any time; `rebuild_view()` never reads the old projection.
- Money is integer atomic units (6 dp). Floats never touch the ledger.

Reconciliation runs at three levels and treats *在途* (in-flight) as its own class instead of counting it as an error:

- **L1** trades/orders vs ledger entries — missing journal, duplicate booking, fee mismatch, dust.
- **L2** ledger vs chain mirror — single-sided entries, amount/state mismatch, reorg not rolled back, in-flight past its window.
- **L3** custody vs on-chain net (plus genesis reserve baseline), and solvency: user liabilities ≤ custody.
- Reruns are idempotent by construction: the watermark is `entry.seq`, not wall clock, so the same `(as_of, watermark)` returns the same run and the same `result_hash`.

Eight fault injections, each answering a behavioural question rather than "did we log something":

| # | injected | expected behaviour | verified by |
|---|---|---|---|
| 1 | same deposit delivered 3× | one journal, 2 entries | unique index |
| 2 | journal stream replayed out of order | state converges by `seq` | digest equality |
| 3 | credited deposit reorged | reversal journal + ticket, balance back | L2 + ticket |
| 4 | withdrawal confirmed on-chain, booking rolled back | L2 single-sided → supplement booking | L2 + recheck |
| 5 | hold with no trade, 2h old | sweeper releases it, available restored | hold table |
| 6 | fee rounded 1 atomic low | classified `fee_dust`, auto write-off under threshold | L1 |
| 7 | trade booked at the previous fee rate | classified config drift, not amount mismatch | L1 + config history |
| 8 | same withdrawal idempotency key twice | one withdrawal, one chain tx, replay returns first | unique index |

Proof of reserves: Merkle tree over `hash(user, currency, balance, salt)`, per-user path verification, and a test that a forged balance cannot verify against the published root.

### A. Recon investigation agent (`recon_stack/agent/`)

Input: one diff. Output: root cause, evidence chain, confidence, proposed action, ticket draft for a human.

- **Read-only by construction.** The tool layer exposes seven probes and no write path at all; a test asserts no mutating tool exists. Writes happen only after a human approves the draft.
- **Rules first, model second.** A rule only fires once its required evidence has arrived — a rule that fires early is a guess with a confidence label. The model fallback is deliberately conservative: thin evidence ⇒ `confidence=low` ⇒ route to human.
- **Evidence must exist.** Every cited evidence id is checked against what tools actually returned; a verdict citing a non-existent id is invalidated and downgraded to human.
- **Four budget gates**: 15 steps, 30k tokens, 60s, $0.02 per diff. Over budget ⇒ stop and escalate, never "keep investigating".
- **Checkpoint per step** (`agent_checkpoint`), resumable without re-running finished probes.
- **Historical config, not current config.** The config probe is issued at the business timestamp taken from the ledger — asking at `now()` is the bug that makes every config drift look like an amount mismatch.

Root causes: `amount_mismatch`, `state_mismatch`, `single_sided`, `in_flight`, `fee_dust`, `duplicate_entry`, `reorg_not_reverted`, `config_drift`.

### B. Evaluation harness (`recon_stack/evals/`)

- 500 stratified extraction samples (easy 200 / hard 150 / edge 80 / adv 40 / long 30), generated from per-sample seeds so any sample is regenerable and the dataset has a stable hash.
- Metric dictionary in code: field-level P/R/F1 (partial credit 0.5), doc pass rate, refusal rate, parse-ok rate, self-consistency over 3 repeats, tokens, latency, cost. **Failures stay in the denominator.**
- Bootstrap 95% CIs on headline metrics; paired bootstrap when comparing two runs.
- Judge calibration: kappa ≥ 0.6 or the judge is a reference number, never a gate.
- CI gate with exactly three checks (macro-F1 −2pt, cost +20%, parse-ok <99%), because more than three and nobody looks at any of them.
- Environment fingerprint (python, platform, git commit, dataset hash) written into every report.

## Plug in your own model

Implement two methods and the whole harness applies unchanged:

```python
class MyLLMAdapter:
    name = "gpt-x"

    def extract(self, text: str) -> dict:
        out = call_your_model(text)                  # your API call
        return self._emit(                           # same contract as the built-ins
            fields={...},                            # parsed fields, missing = absent
            refused=not out.ok,
            reason=out.reason,
        )
```

Register it in `recon_stack/evals/adapters.py:ADAPTERS` and run `cli run --adapter gpt-x`. Cost and tokens will then reflect real usage instead of the $0.00 local placeholder.

## Layout

```
recon_stack/
  common.py            integer money, canonical hashing, merkle
  ledger/
    schema.sql         tables, append-only triggers, unique indexes
    core.py            post(), holds, projection, audit hash chain, config history
    exchange.py        deposits, matching, withdrawals, chain simulator (reorg included)
    recon.py           L1/L2/L3, diff taxonomy, tickets, proof of reserves
    faults.py          the 8 injections + behavioural checks
  agent/
    tools.py           read-only tool layer, whitelist, trimming, outage simulation
    rules.py           rule table, evidence gating, confidence, verdict validation
    investigator.py    plan → probe → rule → fallback, budgets, checkpoints
  evals/
    dataset.py         stratified samples + golden + dataset hash
    adapters.py        two deterministic extractors (v1 naive, v2 normalized)
    metrics.py         metric dictionary, confusion, kappa
    stats.py           bootstrap CI, paired bootstrap
    judge.py           judge, calibration, bias probes
    cases.py           labeled diff cases (clean + stress)
    harness.py         run / compare / gate
    report.py          fixed-template markdown reports
docs/design.md         the design behind all three parts
reports/               every generated number, checked in
tests/                 34 tests: invariants, faults, agent guarantees, metrics
```

## Limitations

- The exchange, chain and fault injection are simulations. Real gateways fail in ways this does not model (partial RPC replies, exchange-side memo drift, chain reorganisations deeper than one block).
- Matching is price-time priority with no performance goal; it exists so trades produce real ledger entries.
- Dataset is synthetic Chinese invoice text. Distributions, OCR noise and adversarial phrasing in production are different.
- The stress set only models three distortions (outage, mislabel, distractor). Real upstream systems mislabel in more creative ways.
- No auth, no multi-tenant isolation, no migrations: it is a kernel to reason about, not a service to deploy.

MIT licensed. Design document: [`docs/design.md`](docs/design.md).

---

## 中文速览

一个能跑的最小交易所资金内核 + 对账 + AI 差异调查 Agent + 评测流水线，纯标准库、不联网、不需要 API key。

- **账本**：分录只追加（数据库触发器兜底）、幂等靠唯一索引、余额是投影可重建、金额是整数原子单位。
- **对账**：L1 成交 vs 分录、L2 账本 vs 链上、L3 托管 vs 链上净额与偿付能力；在途单独分类，重跑幂等靠 `entry.seq` 水位。
- **8 类故障注入**：8/8 被发现或自愈，事后账仍然平、审计哈希链完好。
- **Agent**：只读工具层、规则优先（规则必须等证据到齐才准开火）、结论必须引用真实存在的证据、低置信度弃权转人工、四道预算闸、每步 checkpoint 可续跑。
- **评测**：分层数据集 + 口径字典 + bootstrap 置信区间 + judge 校准 + 三道 CI 门禁；失败样本不进"分母之外"。

数字都是实测：干净集 160 条 100% 归因（这一条是同义反复，规则表就是照这 8 类写的，所以另有压力集：120 条、75%、高置信度错误 4.2%）；抽取 v1→v2 整单通过率 35.6%→75.4%。README 里没有编造的性能数字，也没有把本地零成本写成省钱。

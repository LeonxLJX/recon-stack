# recon-stack

A small, runnable exchange money core: **double-entry ledger → three-level reconciliation → AI investigation agent → evaluation harness**, now with the parts that separate a demo from something you could hand to an on-call engineer: per-currency precision, crash and concurrency behaviour, a **real** Bitcoin adapter, metrics, and a runbook.

Standard library only. No third-party deps, no API keys. The chain check replays a recorded blockstream response offline and can hit the live API with `--live`.

```
project C  ledger + recon  ──produces──▶  diff list
      │                                      │
      │ 8 injected faults                    ▼
      │ 6-process races, kill -9   project A  recon agent (read-only)
      │ real BTC tx via blockstream          │
      └──── same harness ────────▶  project B  eval pipeline
```

Every claim below is produced by `python scripts/run_all.py` on the machine that ran it. Numbers are measurements, not estimates.

## Quickstart

```bash
python --version                              # 3.11+ (developed on 3.13), no deps
python -m unittest discover -s tests -q       # 48 tests
python scripts/run_all.py                     # reproduces reports/
python scripts/chain_check.py                 # real tx from fixture, offline
python scripts/chain_check.py --live          # same, hitting blockstream.info now
```

Individual pieces:

```bash
python -m recon_stack.evals.cli faults                 # 8 fault injections
python -m recon_stack.evals.cli recon --level 0 --por   # L1/L2/L3 + PoR
python -m recon_stack.evals.cli attribution --stress    # agent under tool outage
python -m recon_stack.evals.cli gate --base v1_naive --cand v2_normalized
```

## Measured results

Python 3.13.16, Windows 11, SQLite 3.53:

| what | result | where |
|---|---|---|
| 8 fault classes detected or healed | **8/8**, books balanced afterwards, audit chain intact | `reports/faults.json` |
| clean book reconciliation | **0 diffs**, rerun identical `result_hash`, PoR verifies, forged balance rejected | `reports/recon.json` |
| 6 processes credit the same deposit | **1 journal**, 6 workers report 1 creator, balance exact | `reports/durability.json` |
| 6 processes match the same book | **1 trade**, no overfill, 0 unbalanced journals | `reports/durability.json` |
| kill -9 inside a write transaction | ghost journal+entry **gone**, 7/7 committed journals, `integrity_check ok`, projection rebuilds identical | `reports/durability.json` |
| real BTC tx → ledger → reorg | 3000 sat credited, **0 L2 diffs**; tip rewound → reversal + ticket, balance back to 0, **0 L2 diffs** | `reports/chain_recon.json` |
| agent accuracy, clean 8-class set (n=160) | **100%** — see the honesty note below | `reports/attribution_clean.md` |
| agent accuracy, stress set (n=120) | **75.0%** (CI 67.5–82.5), abstain 20.8%, high-confidence error **4.2%** | `reports/attribution_stress.md` |
| extraction v1 → v2 (n=500, 3 repeats) | doc pass **35.6% → 75.4%**, macro-F1 **0.774 → 0.978** | `reports/run_v1.md`, `run_v2.md` |

## What changed in v0.2, and why

The v0.1 was honest about three weaknesses. They are now addressed, and the
address is verifiable rather than claimed:

### 1. Currency precision is per currency, not global

v0.1 used 6 decimal places for everything. That silently books a 2 BTC deposit
as 0.02 BTC, and a 3000 sat output as 0.003 BTC — a 100× error that reconciles
perfectly against itself and is therefore invisible until a user complains.

```python
CURRENCY_SCALE = {"USDT": 6, "USDC": 6, "BTC": 8, "ETH": 18}
to_atomic("0.00003", "BTC")   # 3000      (satoshi)
to_atomic("0.00003", "USDT")  # 30
to_atomic("0.000000001", "BTC")  # ValueError: 9 decimals, rejected not rounded
```

`notional(price, qty, base_currency)` divides by the **base** currency's unit, and
a test asserts that the BTC path and the USDT path disagree — so a future
regression that drops the currency argument fails loudly instead of drifting.

### 2. Concurrency and crash behaviour are tested with real processes

SQLite serialises writers, so the honest question is not "is it thread-safe" but
"what does the second writer do". `recon_stack/ledger/durability.py` spawns real
processes against a file-backed database:

- **6 pollers** all see the same confirmed deposit → exactly one journal (the
  `UNIQUE` idempotency index, not a check-then-insert).
- **6 matchers** run on the same book → exactly one trade. Matching now holds
  `BEGIN IMMEDIATE`, and trade ids are derived from the fill itself
  (`digest(buy, sell, filled_buy, filled_sell, price, qty)`), so a duplicate
  matcher converges on the same key instead of booking a second fill.
- **`os._exit(9)` inside an open transaction** — no rollback, no close, no atexit.
  After reopening: the half-written journal and entry are gone, committed
  journals are intact, `PRAGMA integrity_check` is `ok`, the seq counter still
  covers the data, and `rebuild_view()` reproduces the projection exactly.

That last one is what `synchronous=FULL` + WAL + "projection commits with the
entries" buys you.

### 3. The chain side is real data

`recon_stack/chain/` talks to `blockstream.info` with `urllib`:

- `BlockstreamClient` — `live` (HTTP) or `offline` (replay of a verbatim recorded
  response in `fixtures/btc/`, including the tip height it was fetched at).
- `ingest_deposit` — a real tx output becomes a `chain_tx` row; BTC amount is
  satoshi, which **is** the atomic amount at scale 8.
- `refresh_from_chain` — polls the tip, recomputes confirmations for everything
  we know, credits what crossed the threshold, and rolls back what the chain took
  away. This is the polling loop a fixture-only demo never has.

The demo tx is `9a90ce7a…d6d0`: 3000 sat to a real Binance cold-wallet address,
block 980575, 1004 confirmations at tip 981578. Ingest → credit → L2 clean;
rewind the tip to 980574 → reorg detected, reversal journal posted, ticket
opened, balance back to zero, L2 still clean.

**What this does not prove:** the ledger side of that deposit is recorded by us.
The chain data is real, the user balance is not. It proves the adapter, the
confirmation arithmetic and the reorg path — not that a real exchange book was
reconciled. `reports/chain_recon.json` says this in a field called `honest_scope`.

### 4. Operations, not just correctness

- `recon_stack/ops/metrics.py` — counters/gauges/observations in a
  Prometheus-style exposition format, wired into `post()`, `recon.run()` and
  `match()`. `reports/metrics.txt` is a real dump, e.g.
  `ledger_post_seconds{biz_type="trade"}_p95 0.000614`.
- `docs/runbook.md` — 60-second stop-trading criteria, a 15-minute triage tree,
  evidence rules, an escalation matrix with named roles and deadlines, month-end
  close checklist, postmortem template.
- `docs/recon_policy.md` — which side is authoritative per object and per diff
  kind, materiality thresholds, what may never happen, reporting cadence.

## The rest, briefly

**Ledger invariants** (database-enforced, not application-enforced): entries can
never be updated or deleted; one idempotency key ⇒ one journal; `entry.seq` is
globally ordered for replay; balance is a rebuildable projection; audit log is a
hash chain.

**Three-level reconciliation**: L1 trades vs entries, L2 ledger vs chain, L3
custody vs chain net plus solvency. In-flight is its own class, not an error.
Reruns are idempotent on `(as_of, watermark=entry.seq)`.

**Eight fault injections**: duplicate delivery, out-of-order replay, reorg after
credit, on-chain confirmed but booking rolled back, dangling hold, fee dust,
config drift, duplicate withdrawal idempotency key.

**Agent** (`recon_stack/agent/`): read-only tool layer with a test that proves no
write tool exists; rules fire only when their evidence has arrived; every cited
evidence id is validated; four budget gates (15 steps / 30k tokens / 60s /
$0.02); per-step checkpoint + resume; config probed at the business timestamp,
not `now()`.

**Evals** (`recon_stack/evals/`): 500 stratified samples with stable dataset hash,
metric dictionary in code with failures left in the denominator, bootstrap CIs,
paired bootstrap, kappa gate before any judge becomes a gate, three CI checks.

## Read the numbers honestly

- **100% on the clean set is a tautology.** The rule table was written against the
  same 8 classes the cases are generated from. The stress set (75%, 4.2%
  high-confidence error) is the number worth arguing about.
- The extraction adapters are deterministic regex baselines, not LLMs. Latency is
  real wall clock for those adapters; cost is $0.00 because nothing paid runs;
  tokens are chars/4 estimates and labelled as such.
- Judge calibration uses synthetic labels: it proves the pipeline, not the judge.
- The chain demo uses **one** transaction. It is a real transaction, not a
  representative sample of chain traffic.
- Reorg detection is tip-height based. A same-height reorg with a different block
  would need block-hash comparison to catch; that is a known gap, not a claim.

## Layout

```
recon_stack/
  common.py            integer money with per-currency scale, hashing, merkle
  ledger/
    schema.sql         tables, append-only triggers, unique indexes
    core.py            post(), holds, projections, audit chain, config history, tx()
    exchange.py        deposits, matching under lock, withdrawals, chain simulator
    recon.py           L1/L2/L3, diff taxonomy, tickets, proof of reserves
    faults.py          the 8 injections + behavioural checks
    durability.py      6-process races and kill -9, as a runnable check
  chain/
    blockstream.py     live + fixture HTTP adapter, parsing, confirmation math
    ingest.py          real tx → chain_tx, and the polling/reorg refresh loop
  ops/
    metrics.py         counters, gauges, observations, text exposition
  agent/
    tools.py           read-only tool layer, whitelist, trimming, outage simulation
    rules.py           rule table, evidence gating, confidence, verdict validation
    investigator.py    plan → probe → rule → fallback, budgets, checkpoints
  evals/               dataset, adapters, metrics, stats, judge, cases, harness, report
docs/
  design.md            the design behind all three parts
  runbook.md           on-call: stop-trading criteria, triage, escalation, postmortem
  recon_policy.md      who owns the number, per object and per diff kind
fixtures/btc/          recorded blockstream responses with fetch metadata
reports/               every generated number, checked in
scripts/
  run_all.py           one command, all numbers
  chain_check.py       real chain reconciliation, offline or --live
tests/                 48 tests: invariants, faults, agent, evals, chain, durability
```

## Limitations

- **Single-node SQLite.** The invariants survive a kill; the availability story
  does not. A real deployment needs replication, and the durability tests here
  do not cover leader failover.
- **One chain provider.** Provider outage means no L2/L3 refresh. Two indexers
  before real custody.
- **Matching is price-time priority with no performance goal.** It exists so
  trades produce real ledger entries, not to be an order book.
- **No alerting daemon.** Metrics are produced and dumped; scraping them on a
  schedule is left to whatever you run next to it.
- **The agent is rule-first by design**, so its ceiling is the rule table's
  ceiling. The 4.2% high-confidence error on the stress set is the honest size of
  that gap.
- No auth, no multi-tenancy, no migrations.

MIT licensed. Design: [`docs/design.md`](docs/design.md). On-call: [`docs/runbook.md`](docs/runbook.md).

---

## 中文速览

最小可跑的交易所资金内核：账本 → 三级对账 → AI 差异调查 Agent → 评测流水线。纯标准库、不联网也能跑，`--live` 时才真的打 blockstream。

**v0.2 补的三块硬伤：**

- **币种精度按币种走**：BTC 8 位（satoshi）、USDT 6 位。v0.1 全局 6 位会把 2 BTC 记成 0.02 BTC——错 100 倍却自己跟自己对得上，只有用户来投诉才会暴露。超精度直接报错，不四舍五入。
- **并发和崩溃用真进程测**：6 个进程抢同一笔充值 → 只入 1 张凭证；6 个撮合进程抢同一本订单 → 只成交 1 笔、不超卖；`os._exit(9)` 在事务中途硬杀 → 写一半的凭证和分录消失、已提交的完好、`integrity_check ok`、投影重建后完全一致。
- **链上是真数据**：`9a90ce7a…` 是真实交易（3000 sat，区块 980575，tip 981578 时 1004 确认）。入库 → 入账 → L2 零差异；把 tip 回退到 980574 → 判 reorg、自动冲正分录 + 开工单、余额归零、L2 仍零差异。
- **运维不是摆设**：`ops/metrics.py` 接在 post / recon / match 上，`reports/metrics.txt` 是真 dump；`docs/runbook.md` 给了 60 秒内决定要不要停交易的标准、15 分钟排查树、升级矩阵、月结清单和复盘模板；`docs/recon_policy.md` 定死"哪个口径说了算、谁能批、什么绝不允许发生"。

**仍然要说清的边界**：链上是真数据，但那笔充值的账本侧是我记的——证明的是适配器、确认数算法和 reorg 路径，不是"对平过一个真实交易所的账"。README 里那句 100% 归因仍然是同义反复，真正能被打的是压力集 75%、高置信度错误 4.2%。reorg 只按 tip 高度判，同高度换块的 reorg 还需要比 block hash，这是已知缺口。

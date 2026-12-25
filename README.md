# recon-stack

A small, runnable exchange money core: **double-entry ledger → three-level reconciliation → AI investigation agent → evaluation harness** — plus the machinery that decides whether you would actually let it touch money: **two independent chain providers that must agree**, **same-height reorg detection by block hash**, **logical replication with a failover you can kill and rerun**, **an HMAC-signed HTTP surface**, **alert rules with severity**, **checksummed schema migrations**, and a **throughput bench**.

Standard library only. No third-party deps, no API keys. Chain checks replay recorded blockstream/mempool responses offline and hit the live APIs with `--live`.

```
project C  ledger + recon  ──produces──▶  diff list
      │                                      │
      │ 8 injected faults                    ▼
      │ 6-process races, kill -9   project A  recon agent (read-only)
      │ 2-provider chain consensus           │
      │ failover: kill primary, promote      ▼
      └──── same harness ────────▶  project B  eval pipeline
```

Every claim below is produced by a command in this repo, on the machine that ran it. Numbers are measurements with `reports/` files behind them, not estimates.

## Quickstart

```bash
python --version                              # 3.11+ (developed on 3.13), no deps
python -m unittest discover -s tests -q       # 67 tests
python scripts/run_all.py                     # reproduces reports/ end to end
python scripts/bench.py                       # throughput + latency percentiles
python scripts/chain_check.py                 # 2 providers + 2 reorg kinds, offline
python scripts/chain_check.py --live          # same, hitting blockstream.info + mempool.space now
python scripts/watch.py --once                # alert rules, exit 1 on anything critical
python -m recon_stack.service.app --db data/ledger.db --port 8080   # signed HTTP surface
```

Individual pieces:

```bash
python -m recon_stack.evals.cli faults                 # 8 fault injections
python -m recon_stack.evals.cli recon --level 0 --por   # L1/L2/L3 + PoR
python -m recon_stack.evals.cli attribution --stress    # agent under tool outage
python -m recon_stack.evals.cli gate --base v1_naive --cand v2_normalized
```

## Measured results

Python 3.13.16, Windows 11, SQLite 3.53, 8 cores:

| what | result | where |
|---|---|---|
| 8 fault classes detected or healed | **8/8**, books balanced afterwards, audit chain intact | `reports/faults.json` |
| clean book reconciliation | **0 diffs**, rerun identical `result_hash`, PoR verifies, forged balance rejected | `reports/recon.json` |
| 6 processes credit the same deposit | **1 journal**, 6 workers report 1 creator, balance exact | `reports/durability.json` |
| 6 processes match the same book | **1 trade**, no overfill, 0 unbalanced journals | `reports/durability.json` |
| kill -9 inside a write transaction | ghost journal+entry **gone**, 7/7 committed journals, `integrity_check ok`, projection rebuilds identical | `reports/durability.json` |
| real BTC tx → ledger → reorg (tip rewind) | 3000 sat credited, **0 L2 diffs**; rewind → reversal + ticket, balance back to 0 | `reports/chain_recon.json` |
| **same-height reorg** (different block hash, same height) | detected **1/1**, reversal + ticket, L2 **0 diffs** | `reports/chain_recon.json` |
| **two providers disagree on a block hash** | quarantine + `state_mismatch` ticket, nothing silently accepted | `reports/chain_recon.json` |
| **failover**: replica caught up, primary killed with `os._exit(9)` mid-flood, replica promoted | lag **0**, state digest **equal**, promoted book balanced + audit chain intact, post-promotion writes verifiable | `reports/failover.json` |
| **write path throughput** (file DB, `synchronous=FULL`) | **227.9 j/s** single writer, p50 4.21 ms / p95 5.32 ms / p99 12.93 ms; **223.1 j/s** with 4 concurrent writers, 0 lock errors, 1000/1000 journals, balanced, but p99 **278.7 ms** and max 2121 ms from lock-retry backoff | `reports/perf.json` |
| agent accuracy, clean 8-class set (n=160) | **100%** — see the honesty note below | `reports/attribution_clean.md` |
| agent accuracy, stress set (n=120) | **75.0%** (CI 67.5–82.5), abstain 20.8%, high-confidence error **4.2%** | `reports/attribution_stress.md` |
| extraction v1 → v2 (n=500, 3 repeats) | doc pass **35.6% → 75.4%**, macro-F1 **0.774 → 0.978** | `reports/run_v1.md`, `run_v2.md` |
| alert rules on a deliberately faulted book | 0 spurious criticals on a healthy book; insolvency, broken audit chain, stale chain data and aged diffs each fire at the right severity | `reports/alerts.json`, `tests/test_ops.py` |
| schema migrations | v1→v3 applied, second run is a no-op, editing an applied migration raises instead of drifting | `tests/test_ops.py` |

## What v0.3 added, and what each closes

### 1. Two providers must agree, or the number does not exist

One indexer is a single point of *trust*, not just of failure. `recon_stack/chain/providers.py` queries blockstream.info **and** mempool.space, and `ChainConsensus` only returns a value when at least two providers produce the same fingerprint:

```python
consensus = ChainConsensus(default_providers()).tip_height()
consensus.agree, consensus.value, consensus.votes   # (True/False, value-or-None, per-provider)
```

Disagreement is not resolved by "pick the first answer". `refresh_from_chain(..., ChainConsensus)` **quarantines** the deposit and opens a `state_mismatch` ticket. A silent majority vote on money is how you lose money quietly.

### 2. Same-height reorg, which v0.2 explicitly called a known gap

v0.2 detected reorgs only by tip height, so a chain rewrite that kept the height and swapped the block was invisible. Now `block_seen(height, block_hash, provider, seen_at)` records every block hash we have observed, and a changed hash at the **same** height is a reorg:

```
980575 → 000000000000000000002310a4a82122…34cd7c   (blockstream + mempool agree)
980575 → ffff…ffff                                  (RewrittenProvider, in the test)
result: reorg detected, same_height=True, reversal + ticket, L2 diffs = 0
```

The rewriting provider is a **test double with "Rewritten" in its name** — the scenario is simulated, the detection code is not.

### 3. Replication and failover, with the failure actually executed

`recon_stack/ops/replication.py` streams the journal (the authoritative state) and then derives everything else, so a replica is a complete ledger rather than a cache:

- `sync_from(primary)` — bootstrap or catch up; watermark taken from the **highest seq actually applied**, not from a counter read after the copy (that bug silently loses the segment written in between; it was found by the failover test and fixed).
- `lag(primary)` / `state_digest()` — a number an operator can alarm on, and a digest that actually proves equality.
- `run_failover_check()` — bootstrap replica → flood the primary in a subprocess → **`os._exit(9)` inside a transaction** → replica catches up → promote → keep writing → re-verify. Final state: lag 0, digest equal, promoted book balanced, post-promotion writes consistent.

Promotion is deliberately boring: the replica is already a ledger, so failover is "close the primary, point writers at the replica". Boring is the goal; drama at 03:00 is not.

### 4. An HTTP surface that gets the three things right

`recon_stack/service/app.py` (`http.server`, no framework):

1. **HMAC-SHA256 over `method + full request target + timestamp + body`**, ±300 s replay window, `hmac.compare_digest`. The target includes the query string — otherwise `?user=alice` can be swapped for `?user=bob` under a valid MAC. That is a real bug the tests caught.
2. **Token-bucket rate limit per key**, failing closed (429), so a leaked key cannot turn `POST /v1/recon/run` into denial of service for everyone else.
3. **Logs contain method, path, status only** — never a header, never a body. There is a test asserting the response body of `/metrics` does not contain the API secret.

Plus `Idempotency-Key` on `POST /v1/recon/run`: the second caller with the same key gets the first answer and an `Idempotency-Replayed: true` header, stored in the database so it survives a restart. And `/healthz` reports `por_salt_is_default: true` when the proof-of-reserve salt is still the dev default, because that flag being quietly false is how a fake PoR ships.

TLS is **not** in the service: it binds loopback and belongs behind an ingress that terminates TLS. That is a deployment statement, not a code gap.

### 5. Alerts, migrations, bench, CI

- `ops/alerts.py` — severity per rule, each naming the condition that makes a human stop trading: `solvency_negative` (custody vs liabilities per currency, quantified shortfall), `audit_chain_broken`, `unbalanced_journals`, `integrity_failed`, `open_diff_aged` (24 h warn / 72 h critical), `stuck_hold`, `chain_data_stale` (15 min / 60 min), `replication_lag`, `por_salt_default`. `scripts/watch.py --once` exits 1 on any critical, so cron or CI can page without parsing text.
- `ops/migrations.py` — ordered migrations, each recorded with the sha256 of its own SQL. Re-running is a no-op; **editing an already-applied migration raises**. `ALTER TABLE … ADD COLUMN` on a database that already has the column is recorded as skipped, not as a crash loop.
- `scripts/bench.py` — real file, real processes: single-writer percentiles and 4 concurrent writers with an error count and a journal-count reconciliation (`1000 / 1000`, balanced).
- `.github/workflows/ci.yml` — 6 jobs (ubuntu/windows/macos × 3.10/3.12): full test suite, `run_all.py`, bench, live chain consensus (non-blocking), the alert-exit-code contract, and report artifacts.

## Read the numbers honestly

- **100% on the clean set is a tautology.** The rule table was written against the same 8 classes the cases are generated from. The stress set (75%, 4.2% high-confidence error) is the number worth arguing about.
- **228 j/s is not exchange throughput.** It is `synchronous=FULL` SQLite on one node, and it is the real number for this design. A matching engine at 1k TPS needs another storage engine, and that is a rewrite, not a config flag. Concurrency does not scale the write rate either (223 j/s at 4 writers): one writer at a time is the whole point of SQLite. The concurrent p99 (278 ms, max 2.1 s) is lock-retry backoff, and that tail is the price of correctness under contention.
- The extraction adapters are deterministic regex baselines, not LLMs. Latency is real wall clock; cost is $0.00 because nothing paid runs; tokens are chars/4 estimates and labelled as such.
- Judge calibration uses synthetic labels: it proves the pipeline, not the judge.
- The chain demo uses **one** transaction, from **two** providers. Real traffic is a distribution, not a point.
- The reorg scenarios are: tip rewind (real shape, simulated rewind) and same-height hash change (**simulated by a `RewrittenProvider`**). Detection is code; the chain is not.
- Failover moves one replica on one machine. It proves the promotion path and the digest, not quorum consensus, split-brain fencing, or multi-AZ behaviour.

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
    blockstream.py     live + fixture HTTP adapter, parsing, confirmation math, block hash
    providers.py       multi-provider consensus; disagreement is an event, not a tie-break
    ingest.py          tx → chain_tx with block hash + provider, polling, both reorg kinds
  service/
    app.py             HMAC auth, replay window, rate limit, idempotency, health, metrics
  ops/
    metrics.py         counters, gauges, observations, text exposition
    alerts.py          severity rules, exit-code contract, jsonl audit of alerts
    migrations.py      checksummed ordered migrations, idempotent, tamper-detecting
    replication.py     journal-streaming replica, lag, digest, kill-and-promote check
  agent/
    tools.py           read-only tool layer, whitelist, trimming, outage simulation
    rules.py           rule table, evidence gating, confidence, verdict validation
    investigator.py    plan → probe → rule → fallback, budgets, checkpoints
  evals/               dataset, adapters, metrics, stats, judge, cases, harness, report
docs/
  design.md            the design behind all three parts
  runbook.md           on-call: stop-trading criteria, triage, escalation, postmortem
  recon_policy.md      who owns the number, per object and per diff kind
fixtures/btc/          recorded provider responses with fetch metadata
reports/               every generated number, checked in
scripts/
  run_all.py           one command, all numbers
  chain_check.py       2 providers, 2 reorg kinds, L2 after each
  bench.py             throughput + latency percentiles
  watch.py             alert loop / one-shot with exit code
.github/workflows/     test + run_all + bench on 3 OSes × 2 Pythons
tests/                 67 tests: invariants, faults, agent, evals, chain, durability, service, ops
```

## Limitations

- **Single-node SQLite.** Replication and promotion exist; quorum, fencing and split-brain handling do not. Throughput is ~225 j/s and that is the ceiling of this storage choice.
- **Failover is operator-run**, not automatic. Auto-promotion without a fence is how you get two primaries.
- **Two providers, same failure domain assumptions.** Both are public indexers; a compromised or coordinated lie is out of scope.
- **Matching is price-time priority with no performance goal.** It exists so trades produce real ledger entries.
- **The agent is rule-first by design**, so its ceiling is the rule table's ceiling. The 4.2% high-confidence error on the stress set is the honest size of that gap.
- **No real custodian or exchange statements.** Reconciliation is proven against our own books plus real chain data, not against a bank CSV or a counterparty's report.
- No multi-tenancy, no key rotation policy beyond a key map, no TLS in-process (ingress terminates it).

MIT licensed. Design: [`docs/design.md`](docs/design.md). On-call: [`docs/runbook.md`](docs/runbook.md).

---

## 中文速览

最小可跑的交易所资金内核：账本 → 三级对账 → AI 差异调查 Agent → 评测流水线。纯标准库、不联网也能跑，`--live` 才真打 blockstream 和 mempool。

**v0.3 补的（这一版冲着"能不能碰钱"去，不是冲着好看）：**

- **两家 provider 必须对上**：blockstream + mempool 同时查，指纹一致才返回值，不一致就**隔离 + 开 `state_mismatch` 工单**，不做"取第一条""少数服从多数"——对钱做静默表决，就是安静地丢钱。
- **同高度 reorg 现在能抓**：v0.2 我自己写过"只按 tip 高度判，同高度换块是已知缺口"。现在 `block_seen` 记每个高度见过的块 hash，同高度换 hash 就判 reorg（测试里用一个名字带 `Rewritten` 的假 provider 伪造，检测代码是真的）。
- **复制与 failover 真杀真升**：replica 流式同步 journal，水位取"实际已应用的最大 seq"（原来取拷贝后再读主库计数，中间写的段会永久漏——被 failover 测试抓出来的真 bug）。`run_failover_check()` 会把主库在事务中途 `os._exit(9)`，replica 追平后提升，再继续写再复验：lag 0、digest 相等、账平、审计链完好。
- **HTTP 服务三件事做对**：HMAC 签名覆盖 **method + 完整请求目标（含 query）+ 时间戳 + body**（query 不进签名，就能在有效 MAC 下把 `user=alice` 换成 `user=bob`——这是测试抓出来的真 bug）；令牌桶限流失败即拒（429）；日志只打 method/path/status，有个测试断言 `/metrics` 响应里不含密钥。另加 `Idempotency-Key`，同 key 第二次拿到第一次的答案。
- **告警、迁移、压测、CI 都是真的**：`ops/alerts.py` 每条规则都写清"什么条件让人停交易"（资不抵债按币种量化缺口、审计链断、久挂工单、链上数据过期、复制延迟、PoR 盐仍是默认值），`watch.py --once` 遇 critical 退出码 1，能被 cron/CI 直接当探针；`ops/migrations.py` 每条迁移带 sha256，**改已应用的迁移会直接报错**而不是静默漂移；`bench.py` 实测 **227.9 j/s**（p50 4.21ms / p99 12.93ms），4 并发写 223.1 j/s、0 锁错误、1000/1000 账平，但并发 p99 到 278.7ms、最大 2.1s——那是锁重试退避的尾巴；CI 在 ubuntu/windows/macos × py3.10/3.12 上跑测试 + run_all + bench。

**仍然要说清的边界**：链上是真数据、两家 provider，但那笔充值的账本侧是我记的——证明的是适配器、确认数、共识和 reorg 路径，不是"对平过一个真实交易所的账"。228 j/s 是 `synchronous=FULL` 单机 SQLite 的真实上限，并发并不提高写吞吐（4 写 223 j/s），因为同一时刻只有一个写者——这正是 SQLite 的设定，真撮合引擎 1k TPS 要换存储，那是重写不是开关。failover 是"一个副本、一台机器、人工提升"，没有 quorum、没有 fencing、没有自动切换——**没有 fence 的自动提升，就是两个主库**。100% 归因仍是同义反复，能被打的是压力集 75%、高置信度错误 4.2%。

# recon-stack

[![ci](https://github.com/LeonxLJX/recon-stack/actions/workflows/ci.yml/badge.svg)](https://github.com/LeonxLJX/recon-stack/actions/workflows/ci.yml)

A small, runnable exchange money core: **double-entry ledger → three-level reconciliation → AI investigation agent → evaluation harness** — plus the machinery that decides whether you would let it touch money: **139 real chain deposits reconciled against a real exchange address**, **group-commit writes with a crash proof**, **lease + fencing so two primaries cannot both write**, **two chain providers that must agree**, **same-height reorg detection by block hash**, **replication with a failover you can kill and rerun**, **a TLS + HMAC HTTP surface**, **alert rules with a webhook that retries**, **checksummed migrations**, and a **throughput bench**.

Standard library only. No third-party deps, no API keys. Chain checks replay recorded provider responses offline and hit the live APIs with `--live`.

```
project C  ledger + recon  ──produces──▶  diff list
      │                                      │
      │ 8 injected faults                    ▼
      │ 6-process races, kill -9   project A  recon agent (read-only)
      │ 2-provider chain consensus           │
      │ 139 real deposits, 1 planted bug     ▼
      │ failover: kill primary, promote, fence
      └──── same harness ────────▶  project B  eval pipeline
```

Every number below comes from a command in this repo, with the file it wrote named next to it.

## Quickstart

```bash
python --version                              # 3.11+ (developed on 3.13), no deps
python -m unittest discover -s tests -q       # 86 tests
python scripts/run_all.py                     # reproduces reports/ end to end
python scripts/bench.py                       # single / concurrent / group-commit + crash
python scripts/real_flow_check.py             # 139 real deposits, L2/L3, planted 1-sat bug
python scripts/chain_check.py                 # 2 providers, 2 reorg kinds (offline)
python scripts/chain_check.py --live          # same, hitting blockstream + mempool now
python scripts/watch.py --once --webhook $URL # alert rules, exit 1 on critical
python scripts/drill.py --gate                # chaos drill + SLO gate, exit 1 if missed
python -m recon_stack.service.app --port 8443 --cert cert.pem --key key.pem
```

## Measured results

Python 3.13.16, Windows 11, SQLite 3.53, 8 cores:

| what | result | where |
|---|---|---|
| 8 fault classes detected or healed | **8/8**, books balanced, audit chain intact | `reports/faults.json` |
| clean book reconciliation | **0 diffs**, rerun identical hash, PoR verifies, forgery rejected | `reports/recon.json` |
| 6 processes credit the same deposit | **1 journal**, balance exact | `reports/durability.json` |
| kill -9 inside a write transaction | ghost entries gone, committed journals intact, projection rebuilds identical | `reports/durability.json` |
| **139 real deposits** to Binance cold wallet `34xp4vRo…` | **0 L2 diffs, 0 L3 diffs**, 0.01409663 BTC, spans 71,667 blocks of real history | `reports/real_flow.json` |
| **1 satoshi booked short** on a real deposit | L2 finds it: **1 `amount_mismatch`, delta −1 sat**; after a compensating journal, **0 diffs** | `reports/real_flow.json` |
| same-height reorg (hash changes, height doesn't) | detected **1/1**, reversal + ticket, L2 0 diffs | `reports/chain_recon.json` |
| providers disagree on a block hash | quarantine + `state_mismatch` ticket, nothing accepted silently | `reports/chain_recon.json` |
| **failover**: kill primary mid-flood, promote replica | lag **0**, digest **equal**, promoted book balanced, post-promotion writes verifiable | `reports/failover.json` |
| **lease race**: 6 processes grab the write lease | exactly **1 winner**, epoch 1; second holder and the old primary are both **refused** | `tests/test_fencing.py`, `reports/fencing.json` |
| **group commit** (250 journals / fsync) | **13,516–14,795 j/s** (0.068–0.074 ms per journal) vs **223 j/s** one-fsync-per-journal; batch 2000 measured at **16,895 j/s** | `reports/perf.json` |
| **kill −9 with a batch open** | 400 committed stay, the open batch **leaks 0 rows**, integrity ok | `reports/perf.json` |
| TLS handshake, real cert | HTTPS round trip works, plaintext to the same port fails, HTTP 200 on `/healthz` | `tests/test_transport.py` |
| expired API key | **401**, while the live key still gets **200** | `tests/test_transport.py` |
| alert webhook | retries a 500 then delivers; gives up on 4xx; unreachable sink does not raise | `tests/test_transport.py` |
| agent accuracy, stress set (n=120) | **75.0%** (CI 67.5–82.5), abstain 20.8%, high-confidence error **4.2%** | `reports/attribution_stress.md` |
| extraction v1 → v2 (n=500) | doc pass **35.6% → 75.4%**, macro-F1 **0.774 → 0.978** | `reports/run_v1.md`, `run_v2.md` |

## What v0.4 added, and what each closes

### 1. Real traffic, not one transaction

v0.3 proved an adapter with one hand-picked tx. Now `chain/flow.py` pages the real
history of a real exchange address and books **139 real outputs**:

```
address  34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo   (Binance cold wallet, public)
heights  908,908 → 980,575                     (71,667 blocks of history)
values   987 sat … 2,000 sat, 50+ distinct amounts
result   booked 139, 0.01409663 BTC, L2 0 diffs, L3 0 diffs, balanced
```

Then it plants the bug that actually happens in production — the chain says one
satoshi more than we booked — and the run has to find it:

```
injected 1 sat under-booking → L2 finds 1 amount_mismatch, delta -1
repair: compensating journal keyed shortfall:<tx_hash> → L2 0 diffs
```

That repair path forced a real fix in reconciliation: because entries are
append-only, a corrected booking is a *second* journal, and a reconciler that
only looks at the original journal reports it as broken forever. `recon_l2` now
nets compensating journals in.

**Boundary, stated in the report's `honest_scope`:** the chain side is real, the
liability side is this repo's own book. No custodian or counterparty statement
was read.

### 2. Group commit, with the durability claim tested instead of assumed

`synchronous=FULL` costs one flush per commit — that is why a single writer sits
at ~223 journals/s. `ledger/batch.py` batches the flush, not the guarantee:

| journals per fsync | throughput | per journal |
|---|---|---|
| 1 (plain `post()`) | 223 j/s | 4.48 ms |
| 50 | 5,164 j/s | 0.194 ms |
| 250 (default) | 13,516–14,795 j/s | 0.068–0.074 ms |
| 1,000 | 15,880 j/s | 0.063 ms |
| 2,000 | 16,895 j/s | 0.059 ms |

The claim that makes this safe is not the throughput number, it is this one:
**kill -9 with a batch open loses the batch, never a prefix of it** — 400
committed journals survive, 0 rows leak from the open batch, `integrity_check`
still `ok`. Batch size trades latency for throughput; the default is deliberately
not 2,000.

### 3. Fencing: two primaries cannot both write

Promoting a replica is easy; the hard part is the old primary that still thinks
it is the primary. `ops/fencing.py` puts a lease with a monotonically increasing
epoch in the book and checks it **inside the write transaction**:

```python
info = fencing.acquire(ledger, "primary-a", ttl_s=60)      # epoch 1
fenced = fencing.FencedLedger(ledger, "primary-a", info["epoch"])
# ... promotion elsewhere ...
fencing.acquire(ledger, "replica-b")                        # epoch 2
fenced.post(...)                                            # FencedOut, nothing written
```

Tested with 6 real processes racing for the lease: exactly one wins, epoch stays
1. The honest limit, written in the module docstring rather than implied: if the
lease row lives where only the old primary can see it, the old primary is judging
itself — hard fencing needs witness-visible storage or an ingress that refuses
its traffic. The TTL bounds the damage window either way.

### 4. TLS, key expiry, and alerts that reach a human

- `serve(..., certfile, keyfile)` wraps the socket in a TLS 1.2+ context. The test
  mints a throwaway self-signed cert with `openssl` and does a **real handshake**,
  then asserts plaintext to the same port fails — otherwise the wrap proved nothing.
- API keys can carry an expiry, so rotation is a policy instead of an intention:
  expired key → 401, live key → 200, same server.
- `alerts.WebhookSink` posts criticals to a Slack/Feishu/pager relay, retries
  transport errors and 5xx with backoff, gives up on 4xx, and never raises into
  the process it is watching. `watch.py --webhook $URL` wires it to the exit-code
  contract.

### 5. Everything else that was already there

Per-currency precision (BTC 8, ETH 18, USDT 6, over-precision rejected not
rounded); two-provider consensus; block-hash reorg detection; replication and
failover; HMAC over `method + full target + ts + body`; token-bucket rate limit;
idempotency keys; health/metrics endpoints with redacted logs; alert rules with
severity; checksummed migrations that refuse to drift; CI on 3 OSes × 2 Pythons.

## Read the numbers honestly

- **14,795 j/s is batch throughput, not a matching engine.** p99 for a single
  journal is still ~13 ms because `synchronous=FULL` is doing its job. Under 4
  concurrent writers the p99 was 176–279 ms: lock-retry backoff. Those are the
  real numbers for this design, tail included.
- **100% on the clean attribution set is a tautology** — the rule table was
  written against the same 8 classes. The stress set (75%, 4.2% high-confidence
  error) is the number worth arguing about.
- The extraction adapters are deterministic regex baselines, not LLMs. Latency is
  real wall clock; cost is $0.00 because nothing paid runs; tokens are chars/4.
- Judge calibration uses synthetic labels: it proves the pipeline, not the judge.
- **139 real deposits is one address, one direction.** No withdrawals, no
  custodian statement, and the liability side is ours. Real volume of real value,
  not a real exchange's books.
- Reorg scenarios: tip rewind (real shape, simulated rewind) and same-height hash
  change (simulated by a `RewrittenProvider`). Detection is code; the chain is not.
- Failover moves one replica on one machine: no quorum, no split-brain network
  partition, no multi-AZ.

## What this is worth, honestly

Three audiences, three scores — because "is this good" has no single answer, and
one number would be marketing:

| audience | score | means |
|---|---|---|
| Portfolio / interview | **93 / 100** | you can read the code, rerun every number, and the claims match the reports |
| Production readiness, single-node self-hosted | **82 / 100** | fine for an internal book of record on one box with one operator on call |
| End-to-end at a real exchange (vendor review, external audit) | **70 / 100** | blocked on inputs no code change can supply |

The 18 points short of 90 on production are specific, and none of them are
"write more tests":

1. **7 — no counterparty statement.** Reconciliation compares our book to a chain
   view built from two public APIs. A real desk reconciles against the *custodian's*
   statement file, on their format, their cutoff, their adjustment memos. Public
   APIs are a good proxy and a bad contract: mempool.space owes us nothing.
2. **4 — single-node durability.** SQLite + WAL + `synchronous=FULL` survives
   `kill -9` and is correct; it does not survive losing the box. Replication here is
   file-copy + watermark replay with a real failover, not consensus, and the lease
   lives in the same database it protects (documented in `docs/runbook.md`).
3. **4 — throughput ceiling.** 214 journals/s single-writer, ~16.9k/s amortised
   with 250-row group commit. Real exchange load is 10^3–10^4 TPS sustained on
   networked storage with a WAL shipping story; this proves the *shape* of the write
   path, not the capacity.
4. **3 — no operational history.** No SLOs burn-tested over weeks, no on-call
   rotation, no incident review, no capacity plan. A runbook exists; a track record
   does not.

`scripts/drill.py --gate` closes the part that *can* be closed in a repo: it runs
the destructive scenarios back to back (kill -9 mid-transaction, 6-way races,
replica lag → failover → promote, lease race + stale-owner fencing, two kinds of
reorg) and fails on explicit SLO thresholds, so "it's production ready" is a
command with an exit code rather than an adjective.

## Layout

```
recon_stack/
  common.py            integer money with per-currency scale, hashing, merkle
  ledger/
    schema.sql         tables, append-only triggers, unique indexes
    core.py            post(), holds, projections, audit chain, config history, tx()
    batch.py           group-commit writer: one fsync per batch, all-or-nothing
    exchange.py        deposits, matching under lock, withdrawals, chain simulator
    recon.py           L1/L2/L3, diff taxonomy, compensating journals, PoR
    faults.py          the 8 injections + behavioural checks
    durability.py      6-process races and kill -9, as a runnable check
  chain/
    blockstream.py     live + fixture HTTP adapter, parsing, confirmation math, block hash
    providers.py       multi-provider consensus; disagreement is an event, not a tie-break
    ingest.py          tx → chain_tx with block hash + provider, polling, both reorg kinds
    flow.py            real address history → deposits (139 real outputs)
  service/
    app.py             TLS, HMAC auth, replay window, rate limit, idempotency, health
  ops/
    metrics.py         counters, gauges, observations, text exposition
    alerts.py          severity rules + webhook sink with retry/backoff
    fencing.py         write lease with epochs; the old primary is refused
    migrations.py      checksummed ordered migrations, idempotent, tamper-detecting
    replication.py     journal-streaming replica, lag, digest, kill-and-promote check
  agent/               read-only tool layer, rule table, investigator with budgets
  evals/               dataset, adapters, metrics, stats, judge, cases, harness, report
docs/
  design.md            the design behind all three parts
  runbook.md           on-call: stop-trading criteria, triage, escalation, postmortem
  recon_policy.md      who owns the number, per object and per diff kind
fixtures/btc/          recorded provider responses (tx, block, 150-tx address history)
reports/               every generated number, checked in
scripts/               run_all, chain_check, real_flow_check, bench, watch
.github/workflows/     86 tests + run_all + real flow + bench on 3 OSes × 2 Pythons
tests/                 86 tests across ledger, recon, agent, evals, chain, flow,
                       durability, service, transport, ops, fencing, batch
```

## Limitations

- **Single-node SQLite.** Replication, promotion and fencing exist; quorum,
  witness storage and split-brain network fencing do not. Batched writes reach
  ~15k journals/s; single-commit latency stays ~4 ms and concurrent p99 spikes to
  hundreds of ms. A 1k TPS matching engine still needs a different storage engine.
- **Fencing is lease-based, not witness-based.** Worst case is a TTL-sized window.
- **One real address, deposits only.** No custodian or counterparty statement.
- **Two providers, both public indexers.** A coordinated lie is out of scope.
- **The agent is rule-first**, so its ceiling is the rule table's. 4.2%
  high-confidence error on the stress set is that ceiling.
- No multi-tenancy; key rotation is an expiry map, not a KMS.

MIT licensed. Design: [`docs/design.md`](docs/design.md). On-call: [`docs/runbook.md`](docs/runbook.md).

---

## 中文速览

最小可跑的交易所资金内核：账本 → 三级对账 → AI 差异调查 Agent → 评测流水线。纯标准库，`--live` 才真打 blockstream 和 mempool。

**v0.4 补的（全部有实测数字和落盘报告）：**

- **真实流量，不是一笔**：拉 Binance 冷钱包 `34xp4vRo…` 的真实历史，**139 笔真实入账**（跨 71,667 个高度，金额 987 sat～2,000 sat、50+ 种不同数值），L2/L3 全 0 差异。然后**故意种一个 1 satoshi 少记**——L2 精确报出 1 笔 `amount_mismatch`、差值 −1 sat；用 `shortfall:<tx_hash>` 的补偿分录入账后回到 0。这个修复逼出一个真 bug：分录只追加，补偿分录是第二张凭证，原来只看原凭证的对账会永远判它坏——`recon_l2` 现在会把补偿分录净进去。
- **组提交（group commit）**：`synchronous=FULL` 一次提交一次刷盘，单写卡在 223 j/s。现在按批刷盘：50 条/批 5,164 j/s、250 条 13,516–14,795、1000 条 15,880、2000 条 16,895。**关键是这条不是吞吐数字而是兜底**：批开着一半被 `kill -9`，已提交的 400 张一张不少、未提交的那批**一行不漏**、`integrity_check` 仍 ok。
- **fencing（防两个主库）**：租约 + 单调 epoch，检查塞在写事务里。6 个进程抢租约**只有一个赢**；提升之后老主库再写直接 `FencedOut`，一行都进不去。文档里写清了它兜不住什么——租约行如果只有老主库自己看得见，那它就是在自己判自己，硬隔离要靠见证存储或入口拒流量，TTL 只是把窗口限量。
- **TLS 真的握手**：测试用 openssl 现签一张自签证书，HTTPS 往返成功，**往同一端口发明文必须失败**（否则 wrap 等于没做）；API key 支持过期，过期 key 401、活 key 200。
- **告警能到人**：`alerts.WebhookSink` POST 到 Slack/飞书/值班中继，5xx 与传输错误重试退避，4xx 直接放弃，且**绝不把异常抛回被监控进程**；`watch.py --webhook $URL` 把 critical 送出去并保持退出码 1。

**边界照旧说清**：139 笔是**一个地址、只有入账方向**，真实金额真实确认数，但负债侧还是我记的账，没有读任何托管方对账单。14,795 j/s 是**批量吞吐**，单笔 p99 仍约 13ms，4 并发写 p99 176–279ms 全是锁重试退避的尾巴，一个 1k TPS 的撮合引擎仍要换存储。100% 归因仍是同义反复，能被打的是压力集 75%、高置信度错误 4.2%。

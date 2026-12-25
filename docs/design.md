# 三个方向的可交付项目：完整设计

> 三个项目对应三个主攻方向，且能**串成一条链**：项目 C 产出数据与差异 → 项目 A 去调查差异 → 项目 B 评测 A 的判断质量。
> 这条链本身就是面试里最强的一段叙事：不是三个 demo，而是一个系统的三个面。
> 每个项目按同一套骨架写：定位 → 边界 → 架构 → 数据模型 → 接口 → 流程 → 设计要点 → 失败模式 → 指标与验收 → 选型 → 里程碑 → 三分钟讲法。

---

# 项目 A｜对账差异调查 Agent（Recon Agent）

## A1. 一句话定位

给对账系统产出的差异清单，自动完成"下钻定位 + 归因分类 + 建议动作"，输出可审批的工单草案。**只读自动、写入人工。**

**为什么选它**：它是你现有对账项目的自然延伸，把"人查差异"变成"agent 查、人批"。同时天然带齐 Agent 工程的六个必考面：工具调用、状态持久化、人在环、预算控制、评测、审计。

## A2. 边界（先写清不做什么）

做：
- 输入一批差异（单笔或批量 50 笔以内）
- 只读工具：查账本分录、查余额快照、查链上交易、查订单/成交、查状态机、查配置版本、查历史工单
- 输出：根因类别 + 证据链 + 置信度 + 建议动作 + 工单草案

不做：
- 不自动调账（任何写操作必须人工确认，v1 只生成草案）
- 不处理跨系统协议纠纷（银行/渠道对账）——只留接口
- 不做实时流式调查（v1 是批处理 + 手动触发）

## A3. 架构

```
差异清单（CSV/表）
   ↓
[调度器] 按差异类型路由 → [调查执行器]（每笔独立会话）
   ↓                          ↓
   ↓                    [工具层]（只读，白名单）
   ↓                     ├ ledger_query   查分录/流水
   ↓                     ├ balance_snapshot 查快照
   ↓                     ├ chain_query    查链上 tx/确认数
   ↓                     ├ order_query    查订单与成交
   ↓                     ├ state_query    查提现/充值状态机
   ↓                     ├ config_query   查当时的费率/规则版本
   ↓                     └ ticket_search  查历史同类工单
   ↓
[状态存储] checkpoint（每步快照，可续跑/回放）
   ↓
[归因器] 规则优先 → 模型兜底（分类到 8 类根因）
   ↓
[输出] 工单草案（含证据引用 + 置信度 + 建议动作）
   ↓
[人工审批台] 通过 → 生成调账指令（走原对账系统的调账接口）
```

**关键结构决策**：归因不是纯模型判断。先跑规则（金额差 = 0 且状态差 → 状态同步问题；金额差 = 手续费尾差 → 尾差；有内部无外部 → 单边账……），规则命中即出结论，只有规则不命中才调模型做推理。这条设计让系统"大部分时候是确定性的"，成本和可解释性都好得多。

## A4. 数据模型

| 表 | 关键字段 | 说明 |
|---|---|---|
| `diff_item` | id, source, biz_type, biz_id, internal_amt, external_amt, status, opened_at | 一条差异 |
| `investigation` | id, diff_id, state, root_cause, confidence, cost_tokens, started_at, ended_at | 一次调查会话 |
| `inv_step` | id, investigation_id, seq, tool, args_hash, result_digest, latency_ms | 每步工具调用（可回放） |
| `evidence` | id, investigation_id, kind, ref, excerpt | 证据引用（账本 ID/链上哈希/工单号） |
| `verdict` | id, investigation_id, root_cause, action, needs_human, rationale | 结论与建议 |
| `ticket_draft` | id, verdict_id, payload, reviewer, approved_at | 工单草案与审批 |
| `checkpoint` | id, investigation_id, step_no, state_blob, version | 断点（可续跑） |
| `audit_log` | id, actor, action, target, ts, hash_prev | 只追加，哈希链 |

## A5. 关键接口

```
POST /investigations            { diff_ids: [...], mode: "single|batch" } → { inv_ids }
GET  /investigations/{id}       → { state, steps[], evidence[], verdict }
POST /investigations/{id}/resume → 从 checkpoint 续跑
POST /verdicts/{id}/approve     { reviewer, action, note } → 生成调账指令
GET  /eval/report?since=        → 回归评测报告
```

工具层统一签名：
```
tool(name, args, timeout_ms, idempotency_key) → { ok, data, error_code, retryable }
```

## A6. 核心流程（一笔差异）

1. 载入差异 → 判定 `biz_type` → 选工具集（充值/提现/成交/手续费各有白名单）。
2. 第一步必查账本分录：这笔业务有没有分录、几条、金额与方向对不对。
3. 再查外部：链上 tx 的确认数、金额、地址、memo；或订单成交明细。
4. 做勾稽：`内部金额 = 外部金额 ± 手续费 ± 汇率`，算出差额并分类。
5. 查状态机：提现是"已冻结/已签名/已广播/已确认/已结清"哪一步，是否卡住。
6. 查配置版本：当时费率/最小提现额/风险限额是多少（历史配置，不是当前配置）。
7. 查历史工单：同类差异上次怎么处理的（避免同一问题反复人工判断）。
8. 归因：规则命中 → 出结论；未命中 → 模型基于证据链推理，必须引用 evidence id。
9. 置信度分级：高（规则命中）/ 中（证据齐全但需判断）/ 低（证据不足）→ 低置信度强制转人工，不许猜。
10. 产出工单草案：动作类型（冲正/补记/等待在途/联系渠道/无需处理）+ 依据 + 建议摘要。

## A7. 设计要点（12 条，这是重点）

1. **只读/写分离是安全底座**：agent 永远拿不到写权限，写由人在审批台执行。这一条直接对应 OWASP 的 Excessive Agency。
2. **规则优先、模型兜底**：确定性部分不要交给概率模型，成本和可解释性双赢。
3. **根因分类法是核心资产**：8 类根因（金额差/状态差/单边账/在途时间差/手续费尾差/重复记账/reorg 回退/配置漂移）要定义清楚判据，这是设计的灵魂，不是 prompt。
4. **证据强制引用**：结论必须挂 evidence id，否则视为无效结论。这让"幻觉"在结构上无处藏身。
5. **低置信度必须弃权**：置信度模型化（规则命中=高、证据缺失=低），低置信度转人工，量化"我不知道"。
6. **checkpoint 可续跑**：工具超时/进程崩溃后从断点继续，靠"已完成步骤集合 + 幂等键"防重复副作用。
7. **工具幂等**：所有查询带 idempotency_key，重试不产生额外计费与不一致。
8. **预算四道闸**：最大步数 15、最大 token 30k、最大时长 60s、单笔最大成本 → 超限即中止并上报，绝不无限调查。
9. **历史配置查询**：查"当时的费率"而不是"现在的费率"，这是对账系统最容易踩的隐形坑。
10. **批量调查要限并发 + 排队**：50 笔差异不能同时打满工具层，要有令牌桶与背压。
11. **全链路可回放**：`inv_step` 记录每次工具调用与结果摘要，能离线重放出同一结论。
12. **审计不可篡改**：verdict 与 approve 都进哈希链日志，满足金融审计要求。

## A8. 失败模式与对策

| 失败 | 表现 | 对策 |
|---|---|---|
| 工具返回超大 JSON | 一次吃掉半窗，后续推理崩 | 工具层裁剪，只回必要字段 + 摘要 |
| 模型编造链上哈希 | 结论无法核对 | 证据必须来自工具返回，程序校验引用存在性 |
| 循环调查 | 反复查同一笔 | 同一工具同参数 3 次即中断 |
| 在途差异误判为差错 | 生成错误调账 | 时间窗口规则前置：未到结算时点的一律标"在途" |
| 规则冲突 | 同时命中两条根因 | 优先级表 + 冲突即降级人工 |
| 工具超时 | 整批卡住 | 单工具 5s 超时，失败重试 2 次后转人工 |
| 成本失控 | 单笔花了 $2 | 预算闸 + 成本告警 |

## A9. 指标与验收

- **根因判定准确率** ≥85%（对照 200 笔人工标注历史差异）
- **平均调查时长** 从人工 12 分钟降到 <30 秒（P95 <60 秒）
- **低置信度弃权率**：允许 15–25%，但弃权样本必须真的难（人工复核确认）
- **误判率**（给出错误根因且高置信度）<2%，这是红线
- **单笔成本** <$0.02
- 验收方式：注入 8 类差异各 20 笔，看分类混淆矩阵

## A10. 技术选型与理由

- 编排：LangGraph（checkpoint 与中断点原生支持）或自研状态机（更可控）
- 工具层：FastAPI + Pydantic schema 校验
- 状态：Postgres（checkpoint 与业务表同库，事务简单）
- 观测：OpenTelemetry trace + 每步 token 计费
- 评测：直接复用项目 B 的 harness

## A11. 里程碑

| 阶段 | 产出 | 时间 |
|---|---|---|
| M1 | 工具层 5 个只读接口 + 账本查询 | 3 天 |
| M2 | 单笔调查闭环 + 规则归因（覆盖 5 类根因） | 4 天 |
| M3 | 模型兜底 + 证据引用 + 置信度分级 | 3 天 |
| M4 | checkpoint 续跑 + 审批台 + 审计日志 | 3 天 |
| M5 | 200 笔标注集 + 混淆矩阵 + 报告 | 3 天 |

## A12. 三分钟讲法

"我做的是一个对账差异调查 agent。差异不是靠模型猜，是先规则后模型：规则命中 8 类根因直接出结论，模型只在规则失效时基于证据链推理，且结论必须引用证据 id，否则视为无效。它只有只读权限，写入走人工审批，所以不存在被诱导调账的风险。它有 checkpoint，工具超时也能续跑，每一步都能回放。评测上我准备了 200 笔标注差异，看混淆矩阵，误判率红线是 2%。"

---

# 项目 B｜LLM 应用评测流水线（Eval Harness）

## B1. 一句话定位

一套"能被质疑而不倒"的评测系统：给定任务（结构化字段抽取）、分层测试集、多指标、judge 校准、噪声控制、CI 回归、带置信区间的报告。

**为什么选它**：它有客观真值（字段可精确比对），能把"评测方法论"落到可验证的数字上，而不是空谈。而且它能直接评测项目 A。

## B2. 边界

做：
- 任务：票据/合同的结构化字段抽取（10–15 个字段）
- 数据集：500 条，分层 easy 200 / hard 150 / 边界 80 / 对抗 40 / 长文 30
- 指标：字段级 P/R/F1、整单通过率、格式合规率、拒答率、成本、P50/P95 延迟
- judge 校准：200 条人工标注 vs LLM judge，算 kappa
- CI：prompt/模型/解析改动自动跑，出 diff

不做：
- 不做模型训练/微调
- 不做线上流量接入（只留影子流量接口）
- 不做多语言（v1 中文）

## B3. 架构

```
datasets/            # 分层数据集 + golden 真值 + 版本哈希
  easy/ hard/ edge/ adv/ long/
runners/             # 被测对象适配器（模型/版本/温度/seed 固定）
  adapter_v1.py
metrics/             # 客观比对 + judge
  field_f1.py  format_ok.py  judge.py
calibration/         # judge 校准报告（kappa、偏差实验）
reports/             # 每次运行一份：环境指纹 + 指标 + CI + 局限
ci/                  # 回归门禁：超阈值即失败
```

## B4. 数据模型

| 表/文件 | 内容 |
|---|---|
| `sample` | id, split, input_ref, golden_fields, difficulty_tag, source |
| `run` | id, adapter, model, prompt_hash, seed, temp, dataset_hash, image_digest, started_at |
| `prediction` | run_id, sample_id, raw_output, parsed_fields, parse_ok, latency, tokens, cost |
| `score` | run_id, sample_id, field, match_type(exact/partial/wrong), reason |
| `judge_calib` | run_id, sample_id, human_label, judge_label, agreement |
| `report` | run_id, metrics_json, ci_json, limitations, conclusion_level |

## B5. 关键接口

```
python -m harness.run --adapter v1 --dataset easy,hard --repeat 3
python -m harness.report --run <id> --out reports/r1.md
python -m harness.calibrate --run <id> --human labels.csv
python -m harness.compare --base r1 --cand r2     # 输出 diff 与显著性
```

## B6. 核心流程

1. 冻结环境：镜像 digest + 数据集哈希 + seed + 温度，写进 run 记录。
2. 每条样本跑 3 次（测自一致性），记录每次输出与解析结果。
3. 解析：JSON 解析 + schema 校验，失败记 parse_ok=false，**不丢弃**。
4. 客观打分：字段级 exact（标准化后比较）、partial（关键子串/数值容差）、wrong。
5. 聚合：按 split 分别报，再报总体；分母含失败样本。
6. judge 打分：只对主观项（摘要质量/字段是否语义正确），与人工算 kappa。
7. 统计：bootstrap 算 95% CI，比较两个 run 用 paired 检验。
8. 报告：固定模板，含环境指纹、分层表、失败样本清单、成本、局限、结论等级。
9. CI：与基线 run 比，任一 metric 跌超阈值（如 F1 −2pt 或成本 +20%）即阻断合并。

## B7. 设计要点（12 条）

1. **口径字典先行**：每个指标写清分子分母、判对条件、部分正确规则。没有字典就没有评测。
2. **分层报告，不报单一总分**：总分掩盖长尾崩塌。
3. **失败样本不丢弃**：解析失败、超时、拒答单独一类，否则分数虚高。
4. **成本归一**：$/千次抽取、token/样本，才能横向比模型。
5. **重复采样**：同输入 3 次，报自一致性（三次全对的比例），把非确定性显式化。
6. **judge 必须校准**：kappa <0.6 就不用它做门禁，只做参考。
7. **位置与长度偏差实验**：A/B 交换跑、长短答案对比，结果写进报告。
8. **泄漏检查**：数据集与模型训练集 n-gram 重叠检测 + 逐字复述测试。
9. **版本三重绑定**：数据集哈希 + 镜像 digest + 脚本 commit，缺一不可复现。
10. **置信区间**：所有主指标带 CI，结论写成"提升 3.2pt（95% CI: 1.1–5.3）"。
11. **局限必写**：数据分布来自哪里、没覆盖什么场景、能否外推到线上。
12. **翻车样本库**：线上每个错误 → 一条回归用例，数据集只增不删（可标记 deprecated）。

## B8. 失败模式与对策

| 失败 | 后果 | 对策 |
|---|---|---|
| 数据集重复 | 分数虚高 | 去重 + 与线上日志做分布对比 |
| 判对规则松 | 虚高 | 数值容差写死 + 抽 50 条人工复核一致性 |
| judge 太宽松 | 虚高 | 校准 + 双向交换 + 多 judge 投票 |
| 只跑一次 | 噪声当成果 | 重复 3 次 + CI |
| 只报成功样本 | 掩盖解析失败 | 分母含全部样本 |
| 环境漂移 | 无法复现 | 镜像 + seed + 版本绑定 |
| 指标太多没人看 | 门禁失效 | 只 3 个门禁指标，其余参考 |

## B9. 指标与验收

- 报告能被别人重跑出同趋势（交付脚本 + README）
- 主要结论都带 CI
- 至少一次"改进无效"的诚实结论（证明你没在自我美化）
- judge 校准 kappa ≥0.6，否则报告中明确"judge 不做门禁"
- 200 条人工标注 + 一致性抽检记录

## B10. 技术选型

Python + Pydantic（schema 校验）、pandas（聚合）、scipy/statsmodels（CI 与检验）、Typer（CLI）、pytest（CI 门禁）、可选 ragas（做对照，不自研重复造轮子）

## B11. 里程碑

| 阶段 | 产出 | 时间 |
|---|---|---|
| M1 | 100 条数据集 + golden + 打分器 | 3 天 |
| M2 | runner + 3 次重复 + 报告模板 | 2 天 |
| M3 | judge + 校准（kappa + 偏差实验） | 3 天 |
| M4 | CI 门禁 + 两次 run 对比 | 2 天 |
| M5 | 扩到 500 条 + 分层报告 | 3 天 |

## B12. 三分钟讲法

"评测我做的不是跑分，是可复现。数据集分 5 层、500 条，每次 run 绑定镜像 digest 和数据集哈希，同输入跑 3 次测自一致性。指标带 bootstrap 置信区间，失败样本不丢进分母以外。judge 我先用 200 条人工标注校准，kappa 0.7 才允许做参考指标，同时做了位置和长度偏差实验。CI 上只设 3 个门禁指标，跌 2pt 就阻断。我也主动报过一次'改进无效'的结论，因为那 3pt 在噪声内。"
---

# 项目 C｜迷你交易所账本 + 三级对账系统

## C1. 一句话定位

一个能跑起来的最小交易所资金内核：复式记账账本 + 余额视图 + 模拟撮合 + 模拟链网关（含 reorg）+ 提现状态机 + 三级对账 + 差异工单 + 储备证明。

**为什么选它**：这是你所有资金类岗位的"实物证据"。它把"懂账本"从口头变成可演示：注入 8 类故障，系统能自己发现或自愈。

## C2. 边界

做：
- 单币种（先 USDT）+ 两用户即可跑通，但要支持多币种扩展
- 模拟撮合（简单价格时间优先，不做性能优化）
- 模拟链：可控地产生充值/提现/reorg/卡单
- 三级对账：内部 vs 内部、账本 vs 链，总账勾稽
- 差异工单 + 冲正/补记（调账不改历史）
- PoR：Merkle 树 + 单用户验证路径

不做：
- 不做真实撮合性能（那是另一个项目）
- 不做真实链节点（用模拟器，但接口对齐真实语义）
- 不做 KYC/合规流程（只留 hook）

## C3. 架构

```
                    ┌──────────────┐
   HTTP/gRPC ──────▶│  API 网关     │ 鉴权、限频、幂等键提取
                    └──────┬───────┘
                           ▼
   ┌───────────┐    ┌──────────────┐    ┌──────────────┐
   │ 撮合模拟器 │───▶│  账本服务     │◀───│ 提现状态机    │
   └───────────┘ 成交└──────┬───────┘    └──────┬───────┘
                           │ 分录（append）      │
                           ▼                    ▼
                    ┌──────────────┐    ┌──────────────┐
                    │ Ledger 表     │    │ 链网关(模拟)  │
                    │ (唯一真相)    │    │ 充值/提现/reorg│
                    └──────┬───────┘    └──────┬───────┘
                           │ binlog/事件        │
                           ▼                    ▼
                    ┌──────────────┐    ┌──────────────┐
                    │ 余额视图(CQRS)│    │ 外部账本镜像  │
                    └──────────────┘    └──────┬───────┘
                           │                    │
                           └────────┬───────────┘
                                    ▼
                          ┌──────────────────┐
                          │ 三级对账 + 工单   │
                          └──────────────────┘
```

**关键结构决策**：账本是唯一真相，余额视图是只读投影（消费账本事件重建），对账是独立进程。三者物理隔离，才能真实验证"视图坏了不影响账本"。

## C4. 数据模型

| 表 | 关键字段 | 约束/说明 |
|---|---|---|
| `account` | id, user_id, currency, type(user/fee/hot_wallet/insurance) | 账户类型要覆盖平台侧 |
| `journal` | id, biz_type, biz_id, idem_key, created_at, status | 一张凭证 = 一次业务 |
| `entry` | id, journal_id, account_id, direction(D/C), amount, currency, seq | **借贷必相等**；seq 全局递增 |
| `balance_view` | account_id, available, frozen, pending, version | 投影表，可随时重建 |
| `hold` | id, account_id, amount, biz_id, state(held/released/captured) | 冻结记录，成对出现 |
| `order` | id, user_id, symbol, side, price, qty, filled, state | 模拟撮合 |
| `trade` | id, order_id, counter_order_id, price, qty, fee, ts | 成交 |
| `chain_tx` | id, tx_hash, from, to, amount, confirmations, status, block_height, reorged | 链上交易镜像 |
| `withdrawal` | id, user_id, amount, addr, state, tx_hash, retries | 状态机 |
| `diff_ticket` | id, kind, internal_ref, external_ref, amount_delta, state, root_cause, fix_journal_id | 差异工单 |
| `audit_log` | id, actor, action, target, payload_digest, prev_hash, hash | 哈希链 |

**状态机（提现）**：`created → risk_checked → held → signed → broadcast → confirmed(n) → settled`，任一环节失败走 `failed → released`。允许 `broadcast` 后长时间 `pending`（卡单），由对账发现。

## C5. 关键接口

```
POST /orders                          { user, symbol, side, price, qty, idem_key }
POST /withdrawals                     { user, amount, addr, idem_key }
GET  /accounts/{id}/balance
POST /admin/ledger/credit             // 仅内部：充值入账（带 idem_key）
POST /recon/run                       { date, level: 1|2|3 } → { report_id, diffs }
GET  /recon/report/{id}
POST /tickets/{id}/approve            { action: reverse|supplement|ignore, reviewer }
GET  /por/proof/{user_id}             → Merkle 路径 + root
POST /sim/chain/reorg                 { tx_hash }   // 故障注入
```

## C6. 核心流程

**充值**
1. 链网关监听 → 收到 tx（confirmations=0）→ 写 `chain_tx`。
2. 确认数达阈值（如 12/64）→ 触发入账（幂等键 `chain:txhash:vout`）。
3. 账本：借 `hot_wallet`，贷 `user.available`，生成 journal + 2 条 entry。
4. 发事件 → 余额视图更新。
5. reorg 发生 → `chain_tx.reorged=true` → 生成反向 journal（冲正），不删原分录。

**下单成交**
1. 下单：校验 → 冻结（hold）→ 账本预占（available→frozen）。
2. 撮合：价格优先时间优先，生成 trade。
3. 清算：按成交价与费率算手续费 → 解冻 + 划转 + 手续费入 `fee` 账户 → 一个 journal 多组借贷。
4. 若部分成交，剩余继续挂单，冻结按比例保持。

**提现**
1. 风控校验（限额、地址、频率）→ 冻结 → 账本预占。
2. 签名（模拟 HSM）→ 广播 → 得到 tx_hash → 状态置 `broadcast`。
3. 确认数达标 → 结清：冻结转出（贷 hot_wallet）。
4. 若链上失败/超时未确认 → `failed` → 释放冻结（补偿）。

**三级对账**
- L1：`trade/order` 流水 vs 账本分录（每笔成交都必须有对应 journal）。差异 → 缺分录/多分录/金额不符。
- L2：账本 vs `chain_tx`（充值/提现两侧）。差异 → 单边账、金额差、确认数状态不一致、reorg 未回退。
- L3：总账勾稽：`Σ 用户余额 + Σ 冻结 = 平台托管资产（hot+cold）`；`收入(手续费) = 平台权益`。不平即报警。

## C7. 设计要点（15 条，重点）

1. **分录只追加**：没有任何 UPDATE/DELETE 权限，改正只能冲正（红字）或补记。
2. **借贷必相等由数据库约束兜底**：journal 内 Σ debit = Σ credit 用触发器或应用层事务校验，不平不许提交。
3. **幂等靠唯一索引，不靠"先查再插"**：`journal.idem_key` 唯一索引是唯一可信的并发防线。
4. **顺序号 seq 保证可重放**：全局递增，重放时按 seq 排序，结果确定。
5. **余额是视图不是主数据**：任何时候可从分录重算；`balance_view` 损坏只需重建。
6. **冻结必须成对**：每次 hold 都有 release 或 capture，悬挂 hold 由对账任务扫描回收。
7. **事务边界要写清**：一个 journal + 其 entry + hold 变化在同一本地事务；跨账户不做分布式事务，拆两笔 + 补偿。
8. **对账必须幂等可重跑**：同一日期跑两次结果一致，靠"以 journal seq 为水位"而不是时间戳。
9. **在途窗口**：未到结算时点的差异标 `in_flight`，不进差错统计，逾期自动升级。
10. **差异分类先于处理**：四类（金额差/状态差/单边账/时间差）各有自动定位 SQL 与建议动作。
11. **调账必须挂工单**：任何冲正/补记都关联 `diff_ticket` + 审批人，形成闭环。
12. **reorg 是状态回退不是数据删除**：`reorged` 标记 + 冲正分录；用户已提走的钱不能简单"撤回"。
13. **提现状态机幂等**：`broadcast` 后重试要先查链上是否已有该 tx（nonce/唯一键），防重复广播。
14. **PoR 的 Merkle 设计**：叶子 = hash(user_id, balance, salt)，只暴露路径；root 定期锚定（可写进不可篡改日志）。
15. **审计日志哈希链**：`hash = H(prev_hash + payload)`，任何删改都能被验证发现。

## C8. 要能注入并处理 8 类故障（验收核心）

| # | 注入 | 期望系统行为 |
|---|---|---|
| 1 | 同一充值重复投递 3 次 | 唯一索引拦截，只有 1 条 journal |
| 2 | 乱序投递（先成交后下单） | 按 seq 重放保持一致，或明确拒绝并记录 |
| 3 | reorg 回滚已入账充值 | 冲正分录 + 余额回退 + 工单 |
| 4 | 提现广播成功但记账事务回滚 | 对账 L2 发现单边账，工单里可补记 |
| 5 | 悬挂冻结（hold 无对应 trade） | 扫描任务 30 分钟后自动释放并告警 |
| 6 | 手续费尾差（0.000001 级） | 归为"尾差"类，允许极小阈值自动核销（需配置+留痕） |
| 7 | 配置漂移（旧费率 vs 新费率） | 查历史配置版本，判定为配置漂移而非金额差 |
| 8 | 重复提现（同 idem_key 两次） | 第二次返回首次结果，不产生新 tx |

## C9. 指标与验收

- 8 类故障全部被发现或自愈（对照表 8/8）
- 借贷平衡校验 100% 通过（10 万笔随机业务）
- 对账重跑幂等：同日期两次结果哈希一致
- 余额视图重建后与实时视图完全一致
- PoR 验证：任意用户可用路径自证，伪造余额无法通过
- 单笔记账 P99 <10ms（本地），对账 100 万条 <2 分钟

## C10. 技术选型

Go（业务与并发控制）+ Postgres（事务与唯一索引）+ Kafka 或直接 DB 事件表（v1 简化）+ Python（对账与 Merkle 脚本）。理由：这笔钱必须靠数据库约束保证，而不是靠应用层逻辑。

## C11. 里程碑

| 阶段 | 产出 | 时间 |
|---|---|---|
| M1 | account/journal/entry + 借贷平衡约束 + 幂等 | 3 天 |
| M2 | 余额视图 + 事件投影 + 重建工具 | 2 天 |
| M3 | 模拟撮合 + 冻结/解冻 | 3 天 |
| M4 | 链网关模拟 + 充值/提现状态机 + reorg | 4 天 |
| M5 | 三级对账 + 差异分类 + 工单 + 冲正 | 4 天 |
| M6 | 8 类故障注入脚本 + 报告 | 2 天 |
| M7 | PoR Merkle + 审计哈希链 | 2 天 |

---

# 三个项目怎么串成一条链

```
项目 C（账本+对账）  ──产出──▶  差异清单 diff_item
        │                              │
        │  注入 8 类故障                 ▼
        │                      项目 A（Recon Agent）调查归因
        │                              │
        │                              ▼
        └──同一套打分器────────▶  项目 B（Eval Harness）评 A 的判断质量
```

这条链让你在任何一轮面试里都能回答同一个问题：**"你怎么知道它是对的？"**

- C 的回答：数据库约束 + 借贷平衡 + 三级对账 + 8 类故障注入。
- A 的回答：规则优先 + 证据强制引用 + 低置信度弃权 + 混淆矩阵。
- B 的回答：分层数据集 + 置信区间 + judge 校准 + CI 门禁。

## 三个项目对照表

| 维度 | 项目 A（Agent） | 项目 B（评测） | 项目 C（账本对账） |
|---|---|---|---|
| 核心能力 | 工具编排、状态、人在环 | 方法论、统计、可复现 | 复式记账、幂等、对账 |
| 最关键设计点 | 只读/写分离 + 规则优先 | 口径字典 + 置信区间 | 分录只追加 + 唯一索引 |
| 最难的一步 | 根因分类法定义 | judge 校准 | reorg 与在途处理 |
| 最能证明什么 | 让 AI 干有风险的事仍可控 | 你的数字可信 | 你懂钱怎么流动 |
| 对应岗位族 | Agent/LLM 工程 | 评测/基准 | 数据/清结算 + 后端 |
| 最小可交付 | 单笔调查闭环 | 100 条 + 报告 | 账本 + L1/L2 对账 |
| 面试杀手句 | "它没有写权限" | "那 3pt 在噪声内" | "只冲正，不改历史" |

## 建议的开工顺序

**先 C → 再 A → 最后 B。** 理由：C 产出真实数据，A 才有东西可调查，B 才有东西可评。反过来做，A 和 B 都是空转的 demo。


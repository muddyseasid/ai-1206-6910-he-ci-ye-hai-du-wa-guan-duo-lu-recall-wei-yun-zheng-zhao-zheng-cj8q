> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 核磁液氦杜瓦罐多路召回与危运证照及蒸发限运联动 (`helium_dewar_recall`)

面向三甲与区域医院影像科 1.5T/3.0T 超导核磁（MRI）液氦补液调度场景的纯 Python 3.11 标准库检索与合规调度引擎。

## 核心能力

- **请求词法解析与单位换算 (`dewar_req_lexer`)**：识别容积（`L` / `m3` / `ml` / `gal`）、低温快速接头标准（`CGA-580` / `KF-25` / `KF-40` / `VCR-1/2`）、氦气纯度（`5N` / `5.5N` / `6N` / `ppm`），拦截空值哨兵与超限数值，保留医院编码前导零。
- **三路异构召回与秩融合 (`cryo_depot_recall`)**：结合库存倒排 BM25、绝热真空性能向量余弦相似度与区域冷站就近匹配，执行 Welford Z-Score 校准与 RRF 秩融合，避免单路高量纲分数垄断候选池。
- **危运证照半开窗与蒸发限运拦截 (`hazmat_permit_gate`)**：将多时区危化品运输证照统一归一至 UTC 执行严格半开区间 `[start, end)` 生效核验，检测同罐/同承运商证照时间重叠冲突，并对日蒸发率超标杜瓦罐签发禁发隔离单。
- **IPS 位置去偏与批不变性排序 (`boiloff_ips_ranker`)**：对历史曝光位次进行有界逆倾向加权纠偏，采用局部极值平移 LogSumExp 校准概率，推理期冻结参考统计量确保单条与含填充掩码批次输出严格一致。
- **急诊等级配额守恒分配 (`vessel_quota_alloc`)**：按医院急诊等级、储罐站亲和度与上限约束执行最大余额法分配，确保供氦罐数总和严格守恒。
- **调度单逐单实派与争罐仲裁 (`dispatch_manifest`)**：把每单三路召回并经本单核验/排序的杜瓦罐融合为该单配额候选池，逐单输出实派罐号、跨仓标记与缺口；以线程安全 `TankClaimRegistry` 保证同批并发订单不领走同一只罐；两单争罐时结合急诊等级与排序替代罐执行“唯一可接保护 / 急诊优先 / 批次顺序”仲裁并决定是否跨仓调剂；接口不符罐仅在本单 `excluded_candidates` 留痕，绝不冲抵本单缺口；同院多单按 `request_id` 各自结算，并与哈希链放行台账 `DISPATCHED` 记录逐对对账。
- **策略换版乐观锁与失效广播 (`hazmat_policy_vault`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 校验期望版本号拒绝陈旧覆盖，提交新规则后生成 `config_hash` 并广播失效下游模块缓存。
- **供氦放行与隔离台账 (`helium_audit_ledger`)**：维护 SHA-256 哈希链审计台账，支持同目录写临时文件加 `fsync` 与 `os.replace` 原子导出 JSON。
- **多路召回与拦截离线评测 (`dewar_eval_suite`)**：计算 `Recall@K`、`Precision@K`、`MRR` 与拦截 `F1`，对空命中与零正样本查询返回显式状态码并避免除零。

## 快速运行

```bash
# 运行全部 10 组单元测试（75 个用例）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行常规供氦调度演示
PYTHONPATH=src python3 -m helium_dewar_recall.cli demo

# 运行脏数据与退化异常隔离演示
PYTHONPATH=src python3 -m helium_dewar_recall.cli degraded

# 运行争罐仲裁 / 跨仓调剂 / 接口隔离 / 同院分单专项调度单
PYTHONPATH=src python3 -m helium_dewar_recall.cli dispatch --export-path /tmp/dispatch_ledger.json

# 用自定义请求与罐队列表生成调度单
PYTHONPATH=src python3 -m helium_dewar_recall.cli dispatch \
  --requests sample_data/dispatch_contention_requests.json \
  --fleet sample_data/dispatch_contention_fleet.json \
  --check-utc 2026-12-07T08:00:00Z

# 启动 HTTP 服务（默认端口 8000，Compose 映射 19410:8000）
PYTHONPATH=src python3 -m helium_dewar_recall.cli serve --host 0.0.0.0 --port 8000
```

## HTTP 接口清单

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务存活与当前生效策略版本检查 |
| `GET` | `/routes` | 返回完整路由表 |
| `POST` | `/api/lexer/parse` | 解析并归一化液氦杜瓦罐补液请求 |
| `POST` | `/api/recall/search` | 执行三路异构召回与 RRF 融合 |
| `POST` | `/api/gate/inspect` | 核验危运证照半开有效期与日蒸发率阈值 |
| `POST` | `/api/rank/ips` | 执行 IPS 去偏与批不变性 LogSumExp 排序 |
| `POST` | `/api/quota/allocate` | 执行医院急诊等级供氦罐数守恒分配 |
| `GET` | `/api/policy/active` | 查询当前生效危运策略与缓存版本 |
| `POST` | `/api/policy/publish` | 带乐观锁发布新危运策略并广播缓存失效 |
| `GET` | `/api/ledger/entries` | 查询审计台账放行与隔离记录 |
| `POST` | `/api/ledger/export` | 原子导出台账 JSON 报告 |
| `POST` | `/api/eval/benchmark` | 执行离线 Recall@K / MRR / 拦截 F1 评测 |
| `POST` | `/api/dispatch/manifest` | 生成逐单调度单（实派罐号/缺口/争罐仲裁/跨仓）并与放行台账对账 |
| `POST` | `/api/pipeline/dispatch` | 执行完整多路召回、限运拦截、排序、配额、调度单实派与落账流程 |

## 调度单实派与放行对账语义 (`dispatch_manifest`)

`POST /api/pipeline/dispatch` 与 `CLI dispatch` 的返回体新增：

- `dispatch_sheet`（别名 `dispatch_manifest`）：整批调度单。
  - `orders[]`：逐单一行，关键字段 `request_id` / `hospital_code` / `emergency_tier` /
    `quota_vessels`（各单多路召回融合后的总配额）/ `assigned_dewar_ids`（**实派罐号**，
    别名 `actual_dewar_ids`、`dispatched_dewar_ids`）/ `shortfall_vessels`（**缺口**，
    别名 `gap_vessels`、`shortfall`）/ `fulfillment_status` / `cross_depot_count` /
    `assigned_tanks[]`（每只实派罐的仓别、名次、得分、`cross_depot_transfer`、
    `decision_code`、`contest_id`）/ `excluded_candidates[]`（本单被拦截候选及原因，
    典型为 `CONNECTOR_MISMATCH`）。
  - `contention_resolutions[]`：每次两单争罐的仲裁证据与结论
    （`AWARD_SOLE_COMPATIBLE` / `AWARD_EMERGENCY_PRIORITY` / `AWARD_BATCH_ORDER`、
    胜方、被挤出方改派的替代罐、`cross_depot_transfer`）。
  - `invariants`：`global_unique_tank_claims`、`per_order_only_self_verified_candidates`、
    `quota_not_exceeded`、`same_hospital_orders_settled_separately` 等自检位。
- `ledger_reconciliation`（别名 `reconciliation`）：调度单 `(request_id, dewar_id)`
  实派对与台账 `DISPATCHED` 记录按 `batch_id` 过滤后的逐单对账
  （`balanced`、`matched_count`、`manifest_only`、`ledger_only`、`per_order`、
  `hash_chain_valid`）。

仲裁与隔离规则：

1. 订单按 `(emergency_tier, batch_index, request_id)` 排序处理，急诊（tier 1 最急）
   先领取本单 IPS 排序中位次最高的就近合规罐。
2. `TankClaimRegistry` 以锁原子认领 `dewar_id -> request_id`，同一批内一只罐只可能
   出现在一张订单的实派行；换罐通过 `reassign` 完成。
3. 争罐时先比对双方排序里当前可执行的空闲替代罐：一方无替代（“只有这只罐能接”）
   而另一方有替代时，罐判给唯一可接方，另一方改取最佳替代；否则按急诊等级、再按
   批次顺序定归属。被挤出方的替代罐位于其 `target_depot_id` 之外时标记
   `cross_depot_transfer=true`（跨仓调剂）。
4. 每只罐只对**当前订单**的 gate 结果负责：接口/容积不符的罐在该单
   `excluded_candidates` 留痕，即使它通过别单核验并被别单实派，也不会进入本单
   实派、不能冲抵本单缺口。
5. 同一 `hospital_code` 的多张订单以各自 `request_id` 为结算键，调度单行、
   `DISPATCHED` 台账记录与对账行全部独立。
6. 每次实派写一条 `DISPATCHED` 哈希链台账记录（metadata 含 `batch_id`、
   `assignment_seq`、`contest_id` 等），缺口单写 `DISPATCH_SHORTFALL` 挂账；
   原子导出 JSON 同时包含 `dispatched` 与 `dispatch_shortfalls` 段。

专项样例：`sample_data/dispatch_contention_requests.json` 与
`sample_data/dispatch_contention_fleet.json`（6 单 10 罐，含唯一可接保护换罐、
急诊优先跨仓改派、同院两单争 M1、KF/CGA 接口互斥隔离）。

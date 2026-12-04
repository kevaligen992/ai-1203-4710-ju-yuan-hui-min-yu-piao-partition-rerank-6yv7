# 数据契约、持久化架构与不变量规范

## 1. 输入数据字典

### 1.1 余票池快照（`showtime_tickets.json`）

| 字段 | 类型 | 校验规则 |
|---|---|---|
| `snapshot_utc` | `string` | 必须带 `Z` 或 `±HH:MM` 时区偏移的 ISO-8601 参考时间 |
| `ticket_id` | `string` | 非空、批次内唯一，重复票据自动隔离 |
| `curtain_time` | `string` | 开演时间，必须带显式时区偏移且晚于 `snapshot_utc` |
| `tier` | `string` | `ORCHESTRA_A` / `MEZZANINE_B` / `BALCONY_C` / `BOX_SIDE` |
| `floor` | `string` | `F1_STALLS` / `F2_DRESS` / `F3_GALLERY` |
| `list_price` / `benefit_price` | `string(Decimal)` | 正数两位小数且 `benefit_price <= list_price` |
| `remaining_in_section` | `int` | 分区剩余可售张数（`>= 1`） |
| `exposure_slot` | `int` | 历史展示位次（`>= 1`，用于 IPS 去偏） |
| `sightline_features` | `list[float]` | 视线遮挡、声学混响、舞台夹角等 6 维质量特征 |

### 1.2 位置倾向模型（`propensity_model.json`）

| 字段 | 类型 | 约束 |
|---|---|---|
| `model_version` | `int` | 单调递增乐观锁版本号 |
| `decay_gamma` | `float` | 幂律衰减系数（`> 0`） |
| `min_propensity` | `float` | 最小倾向截断底线（`[0.05, 1.0]`） |
| `slot_propensities` | `map<int, float>` | 各位次曝光查看概率（`(0, 1]`） |

### 1.3 惠民补贴活动（`subsidy_campaigns.json`）

| 字段 | 类型 | 约束 |
|---|---|---|
| `campaign_id` | `string` | 惠民补贴活动编号 |
| `total_budget_cny` | `string(Decimal)` | 补贴总额，精确到 `0.01` 元 |
| `total_quota_tickets` | `int` | 惠民席位总配额（非负整数） |
| `tier_weights` | `map<string, string>` | 各价档分配权重，总和必须为正 |

## 2. SQLite WAL 表设计

数据库统一启用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`：

1. `showtime_pool_state`：单行存储当前场馆名称、参考 UTC 快照时刻与余票 JSON。
2. `propensity_active_state`：单行存储生效位置倾向模型版本号、衰减参数与位次曲线，在 `BEGIN IMMEDIATE` 事务中按 `WHERE slot_key = 1 AND model_version = ?` 实施乐观锁更新。
3. `subsidy_campaign_state`：存储惠民补贴活动预算与各价档权重。
4. `calibration_holdout_state`：存储视线声学留出校准集与分布内均值/标准差基准。
5. `boxoffice_rerank_runs`：排单台账主表，记录 `run_id`、`reference_utc_iso`、`pool_digest`、`bias_model_version`、`bias_model_digest`、`policy_digest`、`budget_conserved`、`quota_conserved` 与完整排序回执。
6. `propensity_version_archive`：按 `model_version` 主键归档历史位置倾向快照。
7. `erratum_work_orders`：勘误工单表，`order_id` 主键保证同一工单重试只生效一次；记录勘误前后版本/摘要、修正位次曲线、受影响楼层与票号、生效时刻与操作人。
8. `rerank_receipt_basis`：重排回执复现基表，按 `run_id` 主键持久化票池快照、票号→楼层/位次映射、各入选席位 IPS 乘数、策略摘要与归桶参数，支撑勘误后回查旧单时复现当时席位顺序与去偏依据。

勘误受理与重排落库均在 `BEGIN IMMEDIATE` 单写事务内完成：勘误一次性原子推进 `propensity_active_state`、写入 `propensity_version_archive` 与 `erratum_work_orders`；重排以 `WHERE 活跃模型版本 == 观测版本` 作版本栅栏，栅栏失败交由应用层有界重试。

## 3. 核心业务不变量

1. **时区一致归桶**：同一物理时刻的不同 ISO-8601 偏移写法（如 `Z` 与 `+08:00`）必映射到同一 `utc_bucket_key` 且倒计时分钟数完全相等。
2. **乐观锁防覆盖**：`expected_version != active_version` 时位置倾向发布必返回 `BIAS_VERSION_CONFLICT`（HTTP 409 / CLI 退出码 3），且不修改库内参数。
3. **OOD 阻断与校准有效**：温度缩放后留出集 ECE 与 NLL 严低于校准前；超出物理边界或标准化 Z 距离阈值的异常特征强制标记 `OOD_REJECTED` 并从最终重排单剔除。
4. **融合无尺度与多样性封顶**：任一通道得分放大常数倍不改变融合排序；开启严格封顶时输出中每个价档不超过 `max_per_tier`、每个楼层不超过 `max_per_floor`。
5. **配额精确守恒**：所有补贴金额分摊之和恒等于 `total_budget_cny`，所有席位配额分摊之和恒等于 `total_quota_tickets`。
6. **台账原子导出**：JSON 导出先写入同目录临时文件并执行 `fsync`，再经 `os.replace` 原子切换，并通过 `sha256_seal` 验证内容未被篡改。
7. **勘误幂等只生效一次**：同一 `order_id` 的勘误工单重复提交返回 `DUPLICATE_IGNORED`，位置倾向 `model_version` 不二次递增；陈旧 `expected_version` 仍按不变量 2 返回 `BIAS_VERSION_CONFLICT`。
8. **勘误/重排并发版本栅栏**：勘误生效后发出的新推荐不得沿用错误权重。重排临界区由进程内 `RLock` 串行化，落库再以活跃版本栅栏校验，若期间曲线已被勘误推进则按最新曲线重算（有界重试），台账中每条排单的 `bias_model_version` 必等于提交时刻的活跃版本。
9. **回执沿用范围可裁决**：勘误后对历史重排单按楼层比对勘误前后席位顺序，输出 `FULLY_USABLE` / `PARTIALLY_USABLE` / `SUPERSEDED` 与可沿用、作废票号清单；未受影响楼层整段沿用，受影响楼层仅沿用最长同名次前缀，避免临开演停用整批票。
10. **旧单可复现**：凭 `propensity_version_archive` 的历史曲线快照与 `rerank_receipt_basis` 重放，必须复现旧单当时的席位顺序与每席位 IPS 去偏依据，`replay_matches_receipt=true`。

# 数据契约与接口规范（SPEC）

## 1. 核心数据契约

### 1.1 分流请求 (`RouteRequest`)

| 字段 | 类型 | 必填 | 约束说明 |
| --- | --- | --- | --- |
| `request_id` | `str` | 是 | 全局唯一找货报价请求 ID |
| `driver_id` | `str` | 是 | 承运司机唯一标识 |
| `lane_id` | `str` | 是 | 干线 OD 标识（如 `SH-CD`、`GZ-WH`） |
| `quote_amount` | `float` | 是 | 基准推荐报价（元，须 `> 0`） |
| `layer_ids` | `list[str]` | 否 | 指定参与分流的正交层，缺省为全部生效层 |

### 1.2 正交分流裁决单 (`RoutingDecisionTicket`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ticket_id` | `str` | 裁决单流水号 |
| `request_id` | `str` | 对应找货请求 ID |
| `routing_digest` | `str` | 生效路由拓扑与熔断状态的 SHA-256 摘要 |
| `assignments` | `list[LayerAssignment]` | 各正交层命中的桶号、实验 ID、变体与是否基线回切 |
| `fallback_layers` | `list[str]` | 触发熔断自动回切基线的层 ID 列表 |
| `created_at` | `str` | UTC ISO-8601 时间戳 |

### 1.3 爽约护栏与 CUPED 评估请求 (`GuardrailRequest`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `layer_id` | `str` | 待评估实验层 |
| `experiment_id` | `str` | 实验组 ID |
| `experiment_start_ts` | `int` | 实验生效 Unix 时间戳（秒），用于严格划分实验前协变量窗口 |
| `pre_history` | `list[PrePeriodRecord]` | 实验前历史配对样本（`recorded_ts < experiment_start_ts`） |
| `control_samples` | `list[ExposureOutcome]` | 对照组曝光/报价成交/放空爽约样本 |
| `treatment_samples` | `list[ExposureOutcome]` | 实验组曝光/报价成交/放空爽约样本 |

### 1.4 熔断/恢复凭证 (`BreakerVoucher`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `voucher_id` | `str` | 熔断或恢复凭证 ID |
| `layer_id` | `str` | 目标实验层 ID |
| `action` | `str` | `TRIP` 或 `RECOVER` |
| `from_state` / `to_state` | `str` | 状态迁移前后的状态（`ACTIVE` / `TRIPPED`） |
| `previous_version` / `new_version` | `int` | 乐观锁版本号递增轨迹 |
| `routing_digest` | `str` | 提交后的新路由摘要 |
| `reason` | `str` | 触发原因（爽约飙升 / SRM 严重失配 / 人工介入） |
| `invalidated_modules` | `list[str]` | 已同步完成缓存失效的下游模块列表 |

### 1.5 整车报价护栏请求与报价裁决 (`QuoteGuardRequest` / `QuotePriceDecision`)

`POST /api/quote/resolve` 的请求体在 `RouteRequest` 基础上扩展：

| 字段 | 类型 | 必填 | 约束说明 |
| --- | --- | --- | --- |
| `request_id` / `driver_id` / `lane_id` | `str` | 是 | 同 `RouteRequest` |
| `quote_amount` | `float` | 是 | 定价模型候选报价（元，须 `> 0`）；单车天价不会直接成为最终报价 |
| `baseline_price` | `float` | 否 | 车道基准价；缺省取 `configs` 的 `lane_baseline_prices` 目录或本车道稳健中位数 |
| `variant` / `experiment_id` / `layer_id` | `str` | 否 | 裁决上下文；若同时传入 `ticket` 或服务内部完成正交分流，则**以裁决单命中变体为准**（报价按裁决走） |
| `ticket` | `dict` | 否 | 已有 `RoutingDecisionTicket`；传入时直接绑定其 `ticket_id` 与 `routing_digest` |
| `run_routing` | `bool` | 否 | 默认 `true`：服务先执行多层正交分流并写裁决台账，再做报价护栏；`false` 时仅做价格裁决 |
| `fleet_id` | `str` | 否 | 车辆所属车队，用于车道/车队维度证据 |
| `is_new_lane` / `lane_order_count` | `bool`/`int` | 否 | 显式标记新线；缺省按本服务该车道是否已有报价裁决推断（首单为新线） |

`QuotePriceDecision` 关键输出：`decision_id`（`QGD-` 前缀）、`ticket_id`、`routing_digest`、`final_quote_price`、`price_source`（`BASELINE_PRICE` / `TRIAL_PRICE`）、`price_rule_id`、`is_new_lane`、`lane_mode`（`TRIAL` / `BASELINE`）、`lane_rollback_voucher_id`、`outlier_detected`、`guard_actions[]` 与 `evidence`（裁决上下文、基准价解析、天价评估、策略阈值）。

价格适用规则（`configs/ab_guardrail_policy.json -> quote_guardrail.trial_price_rules`）：按 `variant`（含 `layer::baseline` 回切形态）→ `experiment_id` 查找 `kind=baseline|multiplier|discount|adjustment|fixed` 规则；新线首单命中基线变体即取基准价，命中试验变体即取确定性试验价；最终价受 `price_band_min_ratio/max_ratio`（默认 0.7/1.3）安全带约束。

### 1.6 车道护栏裁决与回切凭证 (`LaneGuardVerdict` / `LaneRollbackVoucher`)

车道观测 `EmptyRunObservation` 字段：`lane_id`（或请求级 `lane_id`）、`fleet_id`、`driver_id`、`ts`、`event_id`、`empty_run`（别名 `empty`/`is_empty_run`）、`exposed/accepted/noshow`、`deadhead_compensation`（别名 `compensation`）。

爽约率可知性契约（与 `noshow_guardrail.ArmMetrics` 一致的语义）：

- 成交数 `deals == 0`：`noshow_rate = null`、`noshow_rate_status = "UNKNOWN"`、`noshow_rate_ci_upper = null`，**严禁按 0% 解读**；
- `deals > 0`：`noshow_rate = noshows/deals`、`noshow_rate_status = "KNOWN"`（零爽约时为 `0.0`），并给出 Wilson 95% 上界 `noshow_rate_ci_upper`，零爽约仍进入完整裁决。

`LaneGuardVerdict.decision` 取值：`CONTINUE_TRIAL`（证据充分且健康）、`CONTINUE_INSUFFICIENT_EVIDENCE`（证据不足，护栏裁决继续试跑以攒样）、`ROLLBACK_BASELINE`（命中 `multi_fleet_persistent_empty` 或爽约率绝对越线）、`STOP_TRIAL_COST_CAP`（空驶赔偿触及上限或人工 `force_stop`）。

多车队持续放空判定：观测按 `(ts, 摄入序)` 稳定排序后按车队计算最长连续放空串；当 `persistent`（最长连串 ≥ `min_persistent_empty_streak`，默认 2）的不同车队数 ≥ `min_distinct_fleets_for_rollback`（默认 2）时命中强制回切。

`LaneRollbackVoucher`（`LRV-` 前缀）字段：`voucher_id`、`scope="lane"`、`lane_id`、`action="LANE_ROLLBACK"`、`from_mode="TRIAL"`、`to_mode="BASELINE"`、`rule`、`reason`、`actor`、`routing_digest`、`evidence`（含 `schema=lane_quote_guard_evidence.v1`、`policy_thresholds`、`trigger_rules`、`metrics`、每车队 `fleets[].evidence_event_ids/evidence_timestamps`、`persistent_fleet_ids`）与 `created_at`。凭证同时写入 `lane_rollback_vouchers` 表并镜像一条 `action=LANE_ROLLBACK` 的记录到统一 `breaker_vouchers` 台账（`trigger_metrics.lane_quote_guard` 承载完整证据），因此 `GET /api/ab/journal?kind=voucher` 亦可查清依据。车道回切是**车道级**隔离状态：仅该车道后续报价强制基准价，其他干线与实验层熔断状态不受影响。

### 1.7 性能门限 (`PerfGateResult`)

`check_performance_gate(tail_latency_growth_ratio, peak_memory_growth_ratio, policy)` 对增幅做一成裁决：两项均须 `<= 0.10`（策略字段 `tail_latency_max_growth_ratio` / `peak_memory_max_growth_ratio`），否则 `passed=false` 并给出中文违规原因。`run_performance_guard_benchmark` 在相同高峰并发下配对测量“正交路由基线”与“路由+报价护栏”两条真实热路径的 p99 尾延迟与臂内峰值 RSS，多次重复取中位数输出 `BenchmarkReport`。

## 2. HTTP API 协议

所有接口使用 UTF-8 JSON 编码；错误响应统一包含 `error_code` 与 `message` 字段。

### 2.1 `GET /healthz`
返回 `200 OK`：
```json
{
  "status": "ok",
  "routing_digest": "a1b2c3...",
  "degraded_storage": false,
  "storage_path": "/app/data/freight_bid_ab.sqlite3",
  "active_layers": 3
}
```

### 2.2 `GET /routes`
返回已注册路由清单及当前各层状态、版本号与 `routing_digest`。

### 2.3 `POST /api/ab/route`
请求体为 `RouteRequest` JSON；返回 `200 OK` 与 `RoutingDecisionTicket`，并自动写入审计台账。

### 2.4 `POST /api/ab/guardrail`
请求体包含护栏样本与 SRM 观测计数；返回爽约率护栏评估结果、CUPED 纠偏值、SRM 卡方及后验风险评分，以及 `should_trip` 建议。若设置 `auto_trip: true` 且命中熔断条件，则自动调用熔断状态机执行回切。

### 2.5 `POST /api/breaker/trip`
请求体：
```json
{
  "layer_id": "layer_quote_pricing",
  "expected_version": 1,
  "reason": "noshow_rate_spike",
  "trigger_metric": {"noshow_delta": 0.042},
  "actor": "guardrail_monitor"
}
```
版本一致返回 `200 OK` 及 `BreakerVoucher`；版本冲突返回 `409 Conflict`（`ERR_VERSION_CONFLICT`）。

### 2.6 `POST /api/breaker/recover`
请求体：
```json
{
  "layer_id": "layer_quote_pricing",
  "expected_version": 2,
  "reason": "post_fix_verified",
  "actor": "ops_oncall"
}
```
版本一致返回 `200 OK` 及恢复凭证；若层已处于 `ACTIVE` 状态返回 `409 Conflict`（`ERR_INVALID_TRANSITION`）。

### 2.7 `GET /api/ab/journal`
支持查询参数 `?limit=20` 与 `?kind=decision|voucher`，返回绑定 `routing_digest` 的近期裁决单与熔断回切凭证（含车道级 `LANE_ROLLBACK` 镜像凭证）。

### 2.8 `POST /api/quote/resolve`（别名 `/api/quote/guard`、`/api/quote/guardrail`、`/api/ab/quote-guard`）
请求体见 1.5。默认先执行正交分流并记录裁决台账，再返回平铺的 `QuotePriceDecision` 字段（含嵌套 `ticket`）。校验失败返回 `400 ERR_INVALID_PAYLOAD`。

### 2.9 `POST /api/lane/evaluate`（别名 `/api/lane/guard`、`/api/lane/guardrail`、`/api/ab/lane-guard`）
请求体：
```json
{
  "lane_id": "LANE-DEADHEAD",
  "observations": ["EmptyRunObservation..."],
  "deal_summary": {"exposures": 40, "deals": 38, "noshows": 0},
  "quote_guard_policy": {"min_distinct_fleets_for_rollback": 2},
  "auto_rollback": true,
  "force_stop": false,
  "actor": "guardrail_monitor"
}
```
返回 `200`，顶层平铺 `LaneGuardVerdict` 全部字段并额外包含 `lane_verdict`、`voucher`（车道回切凭证）与 `journal_voucher`（统一台账镜像）。`auto_rollback=false` 时只评估、不生成凭证、不改变车道模式。

### 2.10 `POST /api/lane/portfolio`（别名 `/api/quote/portfolio`）
请求体 `{"lanes": [ {lane_id, observations|deal_summary, force_stop?, is_new_lane?}, ... ]}`，返回 `PortfolioDecision`：`decisions[]`、`continuing_lanes[]`、`rolled_back_lanes[]`、`stopped_lanes[]`、`insufficient_evidence_lanes[]` 与 `routing_digest`。

### 2.11 报价护栏查询与压测
- `GET /api/quote/lane-vouchers?limit=20`：`{vouchers:[LaneRollbackVoucher...], count}`；
- `GET /api/quote/decisions?limit=20`：`{decisions:[QuotePriceDecision...], count}`；
- `GET /api/quote/lane-states`：`{lanes:[{lane_id, mode, state, decision, voucher_id, ...}]}`；
- `POST /api/quote/bench`（别名 `/api/bench`）：请求体可选 `concurrency/requests/warmup/repeats`，返回 `BenchmarkReport`（含 `gate.passed` 与两项一成门限裁决）。

CLI 对应子命令：`quote-guard --input <json> [--db]`、`lane-guard --input <json> [--no-auto-rollback]`、`lane-portfolio --input <json>`、`bench [--concurrency N] [--requests N] [--repeats N] [--strict]`、`fuzz [--seed N] [--cases N]`、`fault-replay --input <scenario.json>`、`run [--host] [--port]`。

## 3. 错误码定义

| 错误码 | HTTP 状态码 | 含义 |
| --- | --- | --- |
| `ERR_INVALID_PAYLOAD` | `400` | 请求 JSON 格式错误或必填参数缺失/越界 |
| `ERR_CYCLIC_DEPENDENCY` | `422` | 实验前置依赖图存在环路，附带显式 `cycle_path` |
| `ERR_BUCKET_CONSERVATION` | `422` | 权重非法（全零或负值）导致无法分配 10,000 桶 |
| `ERR_TEMPORAL_LEAKAGE` | `422` | 协变量样本时间戳晚于实验开始时间，拒绝泄露拟合 |
| `ERR_LAYER_NOT_FOUND` | `404` | 请求的实验层不存在 |
| `ERR_VERSION_CONFLICT` | `409` | SQLite WAL 乐观锁版本号不匹配，拒绝陈旧提交 |
| `ERR_INVALID_TRANSITION` | `409` | 熔断状态机非法迁移（如对运行中层执行恢复） |
| `ERR_NOT_FOUND` | `404` | 未匹配的 HTTP 路径 |

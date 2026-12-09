# 系统架构设计（DESIGN）

## 1. 业务背景与目标

在干线整车货运（FTL）报价推荐系统中，同时存在定价模型、排序重排和履约保证金引导等多类策略实验。若实验流量缺乏严格正交隔离，或新策略在推高报价成交的同时诱发司机放空爽约率飙升，将直接损害货主发车履约与平台运力调度稳定性。

本系统围绕以下主链路构建确定性在线分流与近实时熔断机制：

1. 接收干线司机/线路找货报价请求，按正交层盐值确定性映射至 `10,000` 个流量桶。
2. 在各互斥域内通过最大余额法分配守恒且不重叠的连续桶区间，按实验依赖图完成合法性校验并输出分流裁决单。
3. 聚合实验组与对照组的报价曝光、成交及放空爽约记录，使用实验前历史协变量进行 CUPED 方差缩减与 Welford 稳健统计，同步运行 SRM 卡方与稳定后验风险检验。
4. 一旦爽约飙升护栏或严重 SRM 失配触发，熔断状态机通过 SQLite WAL 乐观锁原子切换受影响实验层为熔断状态，生成新版 `routing_digest`，立即刷新路由器、槽位分配器与审计台账缓存，后续请求自动回切基线策略。

## 2. 模块拓扑与单向依赖（DAG）

系统由共享持久化内核 `core/ab_wal_store.py` 与 7 个物理隔离的领域子包构成，跨模块调用严格限定通过各子包公开接口（`__init__.py`、`contracts.py`、`service.py`）进行，无循环依赖：

```text
core.ab_wal_store (SQLite WAL 持久化 / 乐观锁 / 只读回退 / 原子 JSON 落盘)

lane_traffic_hasher    mutex_slot_alloc    noshow_guardrail    srm_chi_detector
         \                  /                     |                   |
          \                /                      |                   |
           v              v                       |                   |
          ortho_layer_router                      |                   |
                  |                               |                   |
                  +---------------+---------------+-------------------+
                                  |
                                  v
                         experiment_journal
                                  ^
                                  | (状态变更 + routing_digest 失效广播)
                         breaker_state_ctl  ---> ortho_layer_router
                                            ---> mutex_slot_alloc

quote_guardrail（整车报价护栏，横向编排于路由裁决之上）
  price_book        按 lane_id 隔离的基准价目录/稳健中位数/单车天价隔离
  empty_tracker     车队级持续放空连串检测 + 爽约率 UNKNOWN/KNOWN/Wilson
  continuation      证据充分续试 / 证据不足继续攒样 / 多车队放空回切 / 费用止损
  benchmark          高峰并发 p99 尾延迟与峰值内存一成增幅门限
        ^ 消费 RoutingDecisionTicket（ticket_id + routing_digest）
        | 产出 QuotePriceDecision / LaneGuardVerdict / LaneRollbackVoucher
        +--> core.ab_wal_store（lane_guard_state / lane_rollback_vouchers /
                               quote_price_decisions 三表 + breaker_vouchers 镜像）
        +--> experiment_journal 统一台账（LANE_ROLLBACK 镜像凭证，证据可查）
```

跨模块调用严格限定通过各子包公开接口（`__init__.py`、`contracts.py`、`service.py`）进行；`quote_guardrail` 只依赖 `core` 与 `noshow_guardrail` 的 Welford 工具，对路由/熔断的依赖全部通过 `RoutingDecisionTicket` 数据契约由 `server` 编排层注入，无循环依赖。

## 3. 核心机制设计

### 3.1 确定性哈希与跨层正交性

`lane_traffic_hasher` 使用 `SHA-256(f"{layer_salt}|{unit_key}|{lane_key}")` 取前 8 字节无符号整数对 `10,000` 取模。不同正交层持有独立盐值，使同一司机在不同层的桶位分布统计独立；模块同时提供基于列联表皮尔逊卡方与 Cramér's V 的跨层正交性诊断工具。

### 3.2 互斥域 10,000 桶守恒切分

`mutex_slot_alloc` 接收互斥域内各实验权重，归一化后使用最大余额法（Hamilton 方法）计算整数桶数：先取下界 `floor(exact)`，再按小数余额降序（并列时按实验 ID 字典序保证确定性）将剩余桶逐一补齐，严格满足所有实验桶数总和等于 `10,000`，且半开区间 `[start_bucket, end_bucket)` 连续覆盖 `[0, 10000)` 无重叠、无空洞。

### 3.3 依赖图环检测与熔断回切

`ortho_layer_router` 在构建多层路由拓扑前，使用三色 DFS 遍历实验前置依赖关系 `experiment_id -> prerequisites`。发现回边时立即中止并抛出 `CyclicDependencyError`，携带显式环路路径（如 `exp_a -> exp_b -> exp_a`）。分流时检查层及实验熔断标记：若命中已熔断层或目标实验已熔断，裁决单强制回切该层 `baseline_variant` 并标记 `fallback_applied=True`。

### 3.4 爽约率护栏、无泄露 CUPED 与数值稳健性

- **Welford 在线统计**：`noshow_guardrail` 采用 Welford 递推同时累积均值、二阶中心矩与样本协方差（Bessel 校正），在高基数大偏移指标（例如 `100000.0 + eps` 级别的报价均值）上避免经典公式 $\sum x^2 - (\sum x)^2/n$ 的灾难性相消，零方差时安全返回 `0.0`。
- **实验前历史协变量隔离**：CUPED 投影系数 $\theta = \mathrm{Cov}(Y_{\mathrm{pre}}, X_{\mathrm{pre}}) / \mathrm{Var}(X_{\mathrm{pre}})$ 仅在实验开始前历史周期样本（`phase == "pre"` 且 `recorded_ts < experiment_start_ts`）上拟合，严禁实验后观测混入 $\theta$ 估计，消除未来数据泄露。
- **空正样本安全兜底**：当某实验臂曝光为 0、成交为 0 或爽约为 0 时，不触发除零异常，明确输出有界指标与 `INSUFFICIENT_SAMPLE` / `ZERO_POSITIVE` 状态标识。

### 3.5 SRM 卡方检验与 LogSumExp 后验风险

`srm_chi_detector` 先对期望与实际分桶曝光计数执行皮尔逊卡方检验，再在三类假设（均衡流量、轻度漂移、严重失配）下利用最大值平移后的 LogSumExp/Softmax 计算后验风险概率。即使输入高达 `±500` 量级的极端对数似然比，也能避免指数上溢或下溢成 `NaN`。

### 3.6 WAL 乐观锁与跨模块 `routing_digest` 失效广播

`breaker_state_ctl` 所有状态变更（`ACTIVE -> TRIPPED`、`TRIPPED -> ACTIVE` 及版本升级）都在 SQLite `WAL` 模式的 `BEGIN IMMEDIATE` 事务中执行 `UPDATE ... WHERE layer_id = ? AND version = ?`。若版本号过期则回滚并抛出 `StaleVersionError`。事务提交后按全部实验层状态与版本号按规范序列化计算 SHA-256 `routing_digest`，随即向 `ortho_layer_router`、`mutex_slot_alloc`、`experiment_journal` 广播缓存失效事件，确保三类视图与最新路由摘要强一致。

### 3.7 只读存储自动降级与原子落盘

`core/ab_wal_store.py` 在初始化目标数据库路径失败（如权限受限或目标目录被常规文件占位阻塞）时，自动回退至进程临时目录创建可写 SQLite WAL 库，并置位 `degraded_storage=True` 及降级原因，保证分流与诊断服务在降级环境下继续可用。台账快照导出采用“同目录临时文件写入 + `fsync` + `os.replace`”原子替换。

### 3.8 整车报价护栏：新线适用价、车道隔离与证据化回切

`quote_guardrail` 在正交分流裁决之上提供车道级报价安全层，落实六条业务裁决：

1. **新线首单适用价**：`QuoteGuardrailService.resolve_quote` 消费 `RoutingDecisionTicket`（或等价 assignment 上下文），以定价层命中的 `assigned_variant`/`experiment_id` 在 `quote_guardrail_policy.trial_price_rules` 中确定性查找价格规则（基线 / 乘数 / 折扣 / 固定价 / 调整额），结合车道基准价（显式传入 > 配置目录 > 本车道稳健中位数）计算 `final_quote_price`，并标记 `price_source=BASELINE_PRICE|TRIAL_PRICE`、`is_new_lane` 与 `ticket_id/routing_digest`。裁决单变体优先于请求自带上下文，保证“报价按裁决走”。
2. **爽约率可知性**：车道/实验臂在成交为 0 时输出 `noshow_rate=null + UNKNOWN`（旧 `ArmMetrics.noshow_rate` 保留 `0.0` 有界兜底以兼容算术）；成交后即使零爽约也输出 `KNOWN=0.0` 与 Wilson 95% 上界，进入完整裁决而非被忽略。
3. **天价车道隔离**：`LanePriceBook` 的全部统计状态按 `lane_id` 物理分桶并加锁；候选价相对本车道基准倍数 ≥ `extreme_quote_ratio`（默认 3）判定为单车天价，仅写入该车道 `sky_price_records` 隔离桶、不进入基准学习，最终报价由裁决规则给出（天价永不成为报价），因此一条车道的天价不可能改变其他干线的基准或报价。
4. **多车队持续放空回切**：`LaneEmptyRunTracker` 按 `(ts, 摄入序)` 稳定排序并计算每车队最长连续放空串；≥ `min_distinct_fleets_for_rollback`（2）支车队各自连串 ≥ `min_persistent_empty_streak`（2）即命中 `multi_fleet_persistent_empty`，裁决 `ROLLBACK_BASELINE`，生成 `LRV-` 凭证；凭证 `evidence` 内嵌阈值、指标、每车队连串与证据事件 ID/时间戳，并落 `lane_rollback_vouchers` 表、镜像进 `breaker_vouchers` 统一台账。车道模式持久化于 `lane_guard_state`，回切后该车道所有报价强制基准价并绑定凭证号，其他车道与实验层不受影响。
5. **证据不足续试裁决**：`continuation.adjudicate_lane_signals` 按“已回切维持 → 硬规则（多车队放空/爽约越线/赔偿上限/人工 stop）→ 证据充分健康续试 → 证据不足继续攒样”的优先级输出结论；证据不足时护栏显式裁决 `CONTINUE_INSUFFICIENT_EVIDENCE`（默认继续，避免试跑一停即永久丢失样本积累），组合接口 `decide_portfolio` 给出 `continuing/rolled/stopped/insufficient` 四份车道清单。空驶赔偿累计触及 `max_deadhead_compensation_per_lane` 时裁决 `STOP_TRIAL_COST_CAP`，对应“先停少赔空驶费”的成本权衡。
6. **一成性能门**：`benchmark.check_performance_gate` 以 `tail_latency_max_growth_ratio=peak_memory_max_growth_ratio=0.10` 为硬门限；`run_performance_guard_benchmark` 用线程池在相同高峰并发下配对压测路由基线与路由+护栏热路径，采集 p99 尾延迟（线性插值百分位）与臂内 RSS 峰值采样，多次重复取中位数后裁决，CLI `bench` 与 `POST /api/quote/bench` 复用同一报告契约。

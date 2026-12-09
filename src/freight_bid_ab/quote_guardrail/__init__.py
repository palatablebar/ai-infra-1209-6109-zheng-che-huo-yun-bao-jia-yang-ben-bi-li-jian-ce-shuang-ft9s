"""整车报价护栏（lane-level quote guardrail）。

负责：

1. 新线首单按正交裁决结果取得适用的试验价或基准价（``QuotePriceDecision``）；
2. 无成交时爽约率显式标记为 ``UNKNOWN``，成交后即使零爽约也完成有界评估
   （Wilson 上界），绝不把“未知”误判为 0%；
3. 单车天价按车道隔离拦截/钳制，绝不污染其他干线的基准价；多支车队持续放空
   的车道生成带完整依据的车道级回切凭证（``LaneRollbackVoucher``）；
4. 高峰并发下尾延迟与峰值内存增幅上限均为 10%（``benchmark``）；
5. 证据不足时由护栏显式裁决哪些新线继续试跑、哪些回切/止损
   （``continuation``）；
6. 所有报价裁决绑定 ``ticket_id`` 与 ``routing_digest``，回切凭证内嵌可追溯
   的证据快照（规则、阈值、指标、车队与事件流水）。
"""

from .benchmark import (
    PerformanceGuard,
    BenchmarkReport,
    PerfGateResult,
    check_performance_gate,
    run_performance_guard_benchmark,
)
from .contracts import (
    DECISION_CONTINUE_INSUFFICIENT,
    DECISION_CONTINUE_TRIAL,
    DECISION_ROLLBACK_BASELINE,
    DECISION_STOP_COST_CAP,
    LANE_MODE_BASELINE,
    LANE_MODE_TRIAL,
    NOSHOW_KNOWN,
    NOSHOW_UNKNOWN,
    PRICE_SOURCE_BASELINE,
    PRICE_SOURCE_TRIAL,
    EmptyRunObservation,
    LaneGuardVerdict,
    LaneRollbackVoucher,
    PortfolioDecision,
    QuoteGuardPolicy,
    QuoteGuardRequest,
    QuotePriceDecision,
)
from .service import QuoteGuardrailService

__all__ = [
    "QuoteGuardrailService",
    "QuoteGuardPolicy",
    "QuoteGuardRequest",
    "QuotePriceDecision",
    "EmptyRunObservation",
    "LaneGuardVerdict",
    "LaneRollbackVoucher",
    "PortfolioDecision",
    "PerformanceGuard",
    "PerfGateResult",
    "BenchmarkReport",
    "check_performance_gate",
    "run_performance_guard_benchmark",
    "PRICE_SOURCE_BASELINE",
    "PRICE_SOURCE_TRIAL",
    "NOSHOW_UNKNOWN",
    "NOSHOW_KNOWN",
    "LANE_MODE_TRIAL",
    "LANE_MODE_BASELINE",
    "DECISION_CONTINUE_TRIAL",
    "DECISION_CONTINUE_INSUFFICIENT",
    "DECISION_ROLLBACK_BASELINE",
    "DECISION_STOP_COST_CAP",
]

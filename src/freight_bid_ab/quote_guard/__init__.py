"""``quote_guard`` 兼容别名包：实现位于 :mod:`freight_bid_ab.quote_guardrail`。"""

from ..quote_guardrail import (
    PerformanceGuard,
    PortfolioDecision,
    QuoteGuardPolicy,
    QuoteGuardRequest,
    QuotePriceDecision,
    QuoteGuardrailService,
    LaneGuardVerdict,
    LaneRollbackVoucher,
    EmptyRunObservation,
    check_performance_gate,
    run_performance_guard_benchmark,
)

# 常见命名别名
QuoteGuardService = QuoteGuardrailService
QuoteGuard = QuoteGuardrailService

__all__ = [
    "QuoteGuardrailService",
    "QuoteGuardService",
    "QuoteGuard",
    "QuoteGuardPolicy",
    "QuoteGuardRequest",
    "QuotePriceDecision",
    "LaneGuardVerdict",
    "LaneRollbackVoucher",
    "PortfolioDecision",
    "EmptyRunObservation",
    "PerformanceGuard",
    "check_performance_gate",
    "run_performance_guard_benchmark",
]

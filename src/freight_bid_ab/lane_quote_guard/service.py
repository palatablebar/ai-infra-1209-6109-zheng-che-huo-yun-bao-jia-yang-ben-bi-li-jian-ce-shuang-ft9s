"""兼容子模块：转发到 quote_guardrail.service。"""

from ..quote_guardrail.service import QuoteGuardrailService
from ..quote_guardrail.benchmark import (
    PerformanceGuard,
    BenchmarkReport,
    PerfGateResult,
    check_performance_gate,
    run_performance_guard_benchmark,
)

LaneQuoteGuardService = QuoteGuardrailService
LaneQuoteGuard = QuoteGuardrailService
LaneGuardService = QuoteGuardrailService

__all__ = [
    "QuoteGuardrailService",
    "LaneQuoteGuardService",
    "LaneQuoteGuard",
    "LaneGuardService",
    "PerformanceGuard",
    "PerfGateResult",
    "BenchmarkReport",
    "check_performance_gate",
    "run_performance_guard_benchmark",
]

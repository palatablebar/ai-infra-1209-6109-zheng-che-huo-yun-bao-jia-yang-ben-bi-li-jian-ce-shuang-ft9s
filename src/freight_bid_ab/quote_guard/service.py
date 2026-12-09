"""兼容子模块：转发到 quote_guardrail.service。"""

from ..quote_guardrail.service import QuoteGuardrailService
from ..quote_guardrail.benchmark import (
    PerformanceGuard,
    BenchmarkReport,
    PerfGateResult,
    check_performance_gate,
    run_performance_guard_benchmark,
)

QuoteGuardService = QuoteGuardrailService
QuoteGuard = QuoteGuardrailService

__all__ = [
    "QuoteGuardrailService",
    "QuoteGuardService",
    "QuoteGuard",
    "PerformanceGuard",
    "PerfGateResult",
    "BenchmarkReport",
    "check_performance_gate",
    "run_performance_guard_benchmark",
]

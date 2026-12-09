"""整车报价护栏公开数据契约：策略、报价裁决、车道遥测、回切凭证与组合裁决。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError

# 价格来源：基准价 / 试验价
PRICE_SOURCE_BASELINE = "BASELINE_PRICE"
PRICE_SOURCE_TRIAL = "TRIAL_PRICE"

# 车道试跑模式：TRIAL 表示允许按裁决适用试验价；BASELINE 表示车道已回切，只给基准价
LANE_MODE_TRIAL = "TRIAL"
LANE_MODE_BASELINE = "BASELINE"

# 爽约率可知性标记：无成交 -> UNKNOWN（不得当作 0）；有成交 -> KNOWN（含零爽约）
NOSHOW_UNKNOWN = "UNKNOWN"
NOSHOW_KNOWN = "KNOWN"

# 护栏对单条新线的裁决结论
DECISION_CONTINUE_TRIAL = "CONTINUE_TRIAL"
DECISION_CONTINUE_INSUFFICIENT = "CONTINUE_INSUFFICIENT_EVIDENCE"
DECISION_ROLLBACK_BASELINE = "ROLLBACK_BASELINE"
DECISION_STOP_COST_CAP = "STOP_TRIAL_COST_CAP"

# 车道持久状态
LANE_STATE_TRIALING = "TRIALING"
LANE_STATE_ROLLED_BACK = "ROLLED_BACK"
LANE_STATE_STOPPED = "STOPPED"


class QuoteGuardError(FreightABError):
    """整车报价护栏领域异常。"""

    def __init__(
        self,
        message: str,
        error_code: str = "ERR_INVALID_PAYLOAD",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, error_code=error_code, status_code=status_code, details=details)


@dataclass(frozen=True)
class QuoteGuardPolicy:
    """整车报价护栏策略参数（阈值全部可由 configs/ab_guardrail_policy.json 覆盖）。"""

    pricing_layer_id: str = "layer_quote_pricing"
    new_lane_first_order_mode: str = "apply_routed_price"
    price_band_min_ratio: float = 0.70
    price_band_max_ratio: float = 1.30
    extreme_quote_ratio: float = 3.0
    outlier_mad_z_threshold: float = 8.0
    trial_price_rules: dict[str, dict[str, Any]] = field(default_factory=dict)
    lane_baseline_prices: dict[str, float] = field(default_factory=dict)

    min_distinct_fleets_for_rollback: int = 2
    min_persistent_empty_streak: int = 2
    min_evidence_exposures: int = 30
    min_evidence_deals: int = 10
    min_deals_for_rate_verdict: int = 5
    max_noshow_rate_absolute: float = 0.085
    max_deadhead_compensation_per_lane: float = 20000.0
    auto_rollback_on_multi_fleet_empty: bool = True
    auto_rollback_on_noshow_spike: bool = True

    tail_latency_max_growth_ratio: float = 0.10
    peak_memory_max_growth_ratio: float = 0.10
    bench_concurrency: int = 16
    bench_requests: int = 2000
    bench_warmup: int = 200
    bench_repeats: int = 3

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QuoteGuardPolicy":
        data = data or {}
        return cls(
            pricing_layer_id=str(data.get("pricing_layer_id", "layer_quote_pricing")),
            new_lane_first_order_mode=str(
                data.get("new_lane_first_order_mode", "apply_routed_price")
            ),
            price_band_min_ratio=float(data.get("price_band_min_ratio", 0.70)),
            price_band_max_ratio=float(data.get("price_band_max_ratio", 1.30)),
            extreme_quote_ratio=float(data.get("extreme_quote_ratio", 3.0)),
            outlier_mad_z_threshold=float(data.get("outlier_mad_z_threshold", 8.0)),
            trial_price_rules=dict(data.get("trial_price_rules", {}) or {}),
            lane_baseline_prices={
                str(k): float(v) for k, v in (data.get("lane_baseline_prices", {}) or {}).items()
            },
            min_distinct_fleets_for_rollback=int(
                data.get("min_distinct_fleets_for_rollback", 2)
            ),
            min_persistent_empty_streak=int(data.get("min_persistent_empty_streak", 2)),
            min_evidence_exposures=int(data.get("min_evidence_exposures", 30)),
            min_evidence_deals=int(data.get("min_evidence_deals", 10)),
            min_deals_for_rate_verdict=int(data.get("min_deals_for_rate_verdict", 5)),
            max_noshow_rate_absolute=float(data.get("max_noshow_rate_absolute", 0.085)),
            max_deadhead_compensation_per_lane=float(
                data.get("max_deadhead_compensation_per_lane", 20000.0)
            ),
            auto_rollback_on_multi_fleet_empty=bool(
                data.get("auto_rollback_on_multi_fleet_empty", True)
            ),
            auto_rollback_on_noshow_spike=bool(data.get("auto_rollback_on_noshow_spike", True)),
            tail_latency_max_growth_ratio=float(
                data.get("tail_latency_max_growth_ratio", 0.10)
            ),
            peak_memory_max_growth_ratio=float(data.get("peak_memory_max_growth_ratio", 0.10)),
            bench_concurrency=int(data.get("bench_concurrency", 16)),
            bench_requests=int(data.get("bench_requests", 2000)),
            bench_warmup=int(data.get("bench_warmup", 200)),
            bench_repeats=int(data.get("bench_repeats", 3)),
        )

    def thresholds_snapshot(self) -> dict[str, Any]:
        return {
            "price_band_min_ratio": self.price_band_min_ratio,
            "price_band_max_ratio": self.price_band_max_ratio,
            "extreme_quote_ratio": self.extreme_quote_ratio,
            "min_distinct_fleets_for_rollback": self.min_distinct_fleets_for_rollback,
            "min_persistent_empty_streak": self.min_persistent_empty_streak,
            "min_evidence_exposures": self.min_evidence_exposures,
            "min_evidence_deals": self.min_evidence_deals,
            "min_deals_for_rate_verdict": self.min_deals_for_rate_verdict,
            "max_noshow_rate_absolute": self.max_noshow_rate_absolute,
            "max_deadhead_compensation_per_lane": self.max_deadhead_compensation_per_lane,
            "tail_latency_max_growth_ratio": self.tail_latency_max_growth_ratio,
            "peak_memory_max_growth_ratio": self.peak_memory_max_growth_ratio,
        }


@dataclass(frozen=True)
class QuoteGuardRequest:
    """单条找货报价进入整车报价护栏的请求（候选价 + 裁决上下文）。"""

    request_id: str
    driver_id: str
    lane_id: str
    quote_amount: float
    fleet_id: str = ""
    baseline_price: float | None = None
    experiment_id: str = ""
    variant: str = ""
    layer_id: str = ""
    ticket_id: str = ""
    routing_digest: str = ""
    is_new_lane: bool | None = None
    lane_order_count: int | None = None
    actor: str = "quote_guardrail"
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.request_id or not str(self.request_id).strip():
            raise QuoteGuardError("request_id must be non-empty")
        if not self.driver_id or not str(self.driver_id).strip():
            raise QuoteGuardError("driver_id must be non-empty")
        if not self.lane_id or not str(self.lane_id).strip():
            raise QuoteGuardError("lane_id must be non-empty")
        if not isinstance(self.quote_amount, (int, float)) or self.quote_amount <= 0:
            raise QuoteGuardError("quote_amount must be > 0")
        if self.baseline_price is not None and (
            not isinstance(self.baseline_price, (int, float)) or self.baseline_price <= 0
        ):
            raise QuoteGuardError("baseline_price must be > 0 when provided")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuoteGuardRequest":
        return cls(
            request_id=str(data["request_id"]),
            driver_id=str(data["driver_id"]),
            lane_id=str(data["lane_id"]),
            quote_amount=float(data["quote_amount"]),
            fleet_id=str(data.get("fleet_id", "") or ""),
            baseline_price=(
                float(data["baseline_price"])
                if data.get("baseline_price") is not None
                else (float(data["reference_price"]) if data.get("reference_price") is not None else None)
            ),
            experiment_id=str(data.get("experiment_id", "") or ""),
            variant=str(data.get("variant", "") or data.get("assigned_variant", "") or ""),
            layer_id=str(data.get("layer_id", "") or data.get("pricing_layer_id", "") or ""),
            ticket_id=str(data.get("ticket_id", "") or ""),
            routing_digest=str(data.get("routing_digest", "") or ""),
            is_new_lane=(bool(data["is_new_lane"]) if data.get("is_new_lane") is not None else None),
            lane_order_count=(
                int(data["lane_order_count"]) if data.get("lane_order_count") is not None else None
            ),
            actor=str(data.get("actor", "quote_guardrail")),
            extra={
                k: v
                for k, v in data.items()
                if k
                not in {
                    "request_id",
                    "driver_id",
                    "lane_id",
                    "quote_amount",
                    "fleet_id",
                    "baseline_price",
                    "reference_price",
                    "experiment_id",
                    "variant",
                    "assigned_variant",
                    "layer_id",
                    "pricing_layer_id",
                    "ticket_id",
                    "routing_digest",
                    "is_new_lane",
                    "lane_order_count",
                    "actor",
                }
            },
        )


@dataclass(frozen=True)
class QuotePriceDecision:
    """护栏按裁决给出的最终报价裁决单（报价必须按此执行）。"""

    decision_id: str
    request_id: str
    ticket_id: str
    routing_digest: str
    lane_id: str
    driver_id: str
    fleet_id: str
    layer_id: str
    experiment_id: str
    assigned_variant: str
    candidate_quote_amount: float
    reference_baseline_price: float | None
    final_quote_price: float
    price_source: str
    price_rule_id: str
    is_new_lane: bool
    lane_mode: str
    lane_rollback_voucher_id: str | None
    outlier_detected: bool
    guard_actions: tuple[str, ...]
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "request_id": self.request_id,
            "ticket_id": self.ticket_id,
            "routing_digest": self.routing_digest,
            "lane_id": self.lane_id,
            "driver_id": self.driver_id,
            "fleet_id": self.fleet_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "assigned_variant": self.assigned_variant,
            "candidate_quote_amount": round(float(self.candidate_quote_amount), 6),
            "reference_baseline_price": (
                round(float(self.reference_baseline_price), 6)
                if self.reference_baseline_price is not None
                else None
            ),
            "final_quote_price": round(float(self.final_quote_price), 6),
            "price_source": self.price_source,
            "price_rule_id": self.price_rule_id,
            "is_new_lane": self.is_new_lane,
            "lane_mode": self.lane_mode,
            "lane_rollback_voucher_id": self.lane_rollback_voucher_id,
            "outlier_detected": self.outlier_detected,
            "guard_actions": list(self.guard_actions),
            "evidence": self.evidence,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EmptyRunObservation:
    """单条车道放空/成交观测（车队维度持久化放空判定的最小证据单元）。"""

    lane_id: str
    fleet_id: str = ""
    driver_id: str = ""
    ts: int = 0
    event_id: str = ""
    empty_run: bool = True
    exposures: int = 1
    accepted: int = 0
    noshow: int = 0
    deadhead_compensation: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_lane_id: str = "") -> "EmptyRunObservation":
        lane_id = str(data.get("lane_id") or default_lane_id)
        if not lane_id:
            raise QuoteGuardError("empty-run observation requires lane_id")
        empty_flag = data.get("empty_run", data.get("empty", data.get("is_empty_run", True)))
        accepted = int(data.get("accepted", data.get("deal", data.get("deals", 0))) or 0)
        noshow = int(data.get("noshow", data.get("no_show", 0)) or 0)
        exposures = int(data.get("exposed", data.get("exposures", 1)) or 0)
        return cls(
            lane_id=lane_id,
            fleet_id=str(data.get("fleet_id", "") or ""),
            driver_id=str(data.get("driver_id", "") or ""),
            ts=int(data.get("ts", data.get("recorded_ts", data.get("timestamp", 0))) or 0),
            event_id=str(data.get("event_id", data.get("observation_id", "")) or ""),
            empty_run=bool(empty_flag),
            exposures=max(0, exposures),
            accepted=max(0, accepted),
            noshow=max(0, noshow),
            deadhead_compensation=float(
                data.get(
                    "deadhead_compensation",
                    data.get("compensation", data.get("empty_compensation", 0.0)),
                )
                or 0.0
            ),
        )


@dataclass(frozen=True)
class FleetEmptySummary:
    """单支车队在某车道上的持续放空摘要（回切证据）。"""

    fleet_id: str
    empty_events: int
    longest_empty_streak: int
    current_empty_streak: int
    total_compensation: float
    persistent: bool
    evidence_event_ids: tuple[str, ...]
    evidence_timestamps: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fleet_id": self.fleet_id,
            "empty_events": self.empty_events,
            "longest_empty_streak": self.longest_empty_streak,
            "current_empty_streak": self.current_empty_streak,
            "total_compensation": round(self.total_compensation, 2),
            "persistent": self.persistent,
            "evidence_event_ids": list(self.evidence_event_ids),
            "evidence_timestamps": list(self.evidence_timestamps),
        }


@dataclass(frozen=True)
class LaneGuardVerdict:
    """车道级护栏裁决：继续试跑 / 证据不足继续 / 多车队持续放空回切 / 费用上限止损。"""

    lane_id: str
    mode: str
    state: str
    decision: str
    continue_trial: bool
    should_rollback: bool
    is_new_lane: bool
    exposures: int
    deals: int
    noshows: int
    noshow_rate: float | None
    noshow_rate_status: str
    noshow_rate_ci_upper: float | None
    distinct_fleets: int
    persistent_fleet_count: int
    fleets: tuple[FleetEmptySummary, ...]
    total_empty_runs: int
    total_compensation: float
    trigger_rules: tuple[str, ...]
    reasons: tuple[str, ...]
    evidence: dict[str, Any]
    voucher_id: str | None = None
    routing_digest: str = ""
    evaluated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "mode": self.mode,
            "state": self.state,
            "decision": self.decision,
            "continue_trial": self.continue_trial,
            "should_rollback": self.should_rollback,
            "is_new_lane": self.is_new_lane,
            "exposures": self.exposures,
            "deals": self.deals,
            "noshows": self.noshows,
            "noshow_rate": (
                round(self.noshow_rate, 6) if self.noshow_rate is not None else None
            ),
            "noshow_rate_status": self.noshow_rate_status,
            "noshow_rate_ci_upper": (
                round(self.noshow_rate_ci_upper, 6)
                if self.noshow_rate_ci_upper is not None
                else None
            ),
            "distinct_fleets": self.distinct_fleets,
            "persistent_fleet_count": self.persistent_fleet_count,
            "fleets": [item.to_dict() for item in self.fleets],
            "total_empty_runs": self.total_empty_runs,
            "total_compensation": round(self.total_compensation, 2),
            "trigger_rules": list(self.trigger_rules),
            "reasons": list(self.reasons),
            "evidence": self.evidence,
            "voucher_id": self.voucher_id,
            "routing_digest": self.routing_digest,
            "evaluated_at": self.evaluated_at,
        }


@dataclass(frozen=True)
class LaneRollbackVoucher:
    """车道级回切凭证：绑定 routing_digest 与完整证据快照，可逐条查清依据。"""

    voucher_id: str
    lane_id: str
    action: str
    from_mode: str
    to_mode: str
    rule: str
    reason: str
    actor: str
    routing_digest: str
    evidence: dict[str, Any]
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "scope": "lane",
            "lane_id": self.lane_id,
            "action": self.action,
            "from_state": self.from_mode,
            "to_state": self.to_mode,
            "from_mode": self.from_mode,
            "to_mode": self.to_mode,
            "rule": self.rule,
            "reason": self.reason,
            "actor": self.actor,
            "routing_digest": self.routing_digest,
            "evidence": self.evidence,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PortfolioDecision:
    """组合层裁决：证据不足时由护栏决定哪些新线继续。"""

    decisions: tuple[LaneGuardVerdict, ...]
    continuing_lanes: tuple[str, ...]
    rolled_back_lanes: tuple[str, ...]
    stopped_lanes: tuple[str, ...]
    insufficient_evidence_lanes: tuple[str, ...]
    routing_digest: str
    evaluated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisions": [item.to_dict() for item in self.decisions],
            "continuing_lanes": list(self.continuing_lanes),
            "rolled_back_lanes": list(self.rolled_back_lanes),
            "stopped_lanes": list(self.stopped_lanes),
            "insufficient_evidence_lanes": list(self.insufficient_evidence_lanes),
            "routing_digest": self.routing_digest,
            "evaluated_at": self.evaluated_at,
            "lane_count": len(self.decisions),
        }

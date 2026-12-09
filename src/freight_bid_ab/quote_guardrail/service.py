"""整车报价护栏服务门面：报价裁决、车道遥测评估、回切凭证与组合继续决策。

依赖方向保持单向：本包只依赖 ``core`` 持久化抽象与 ``noshow_guardrail`` 的
Welford 工具，不依赖 router/breaker/journal 的具体服务；与正交裁决单的衔接
通过 ``ticket`` / ``assignment`` 数据契约完成（由 server 编排层注入）。
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any, Sequence

from ..core.ab_wal_store import ABWalStore, utc_now_iso
from .continuation import adjudicate_lane_signals
from .contracts import (
    LANE_MODE_BASELINE,
    LANE_MODE_TRIAL,
    LaneGuardVerdict,
    LaneRollbackVoucher,
    PortfolioDecision,
    QuoteGuardPolicy,
    QuoteGuardRequest,
    QuotePriceDecision,
    EmptyRunObservation,
)
from .empty_tracker import LaneEmptyRunTracker
from .price_book import LanePriceBook


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


class QuoteGuardrailService:
    """整车报价护栏：新线首单适用价、车道天价隔离、多车队放空回切与续试裁决。"""

    def __init__(
        self,
        policy: QuoteGuardPolicy | dict[str, Any] | None = None,
        store: ABWalStore | None = None,
    ) -> None:
        if isinstance(policy, QuoteGuardPolicy):
            self.policy = policy
        elif isinstance(policy, dict):
            self.policy = QuoteGuardPolicy.from_dict(policy)
        else:
            self.policy = QuoteGuardPolicy()
        self.store = store
        self.price_book = LanePriceBook(self.policy)
        self.tracker = LaneEmptyRunTracker()
        # 进程内车道模式缓存（store 存在时以 store 持久状态为准并回填）
        self._lane_modes: dict[str, str] = {}
        self._lane_voucher_ids: dict[str, str] = {}
        self._quote_counts: dict[str, int] = {}
        self._vouchers: list[LaneRollbackVoucher] = []

    # ------------------------------------------------------------------
    # R1/R3/R6：报价按裁决走，产出绑定 ticket/digest 的适用价裁决
    # ------------------------------------------------------------------

    def _lane_mode(self, lane_id: str) -> tuple[str, str | None]:
        if lane_id in self._lane_modes:
            return self._lane_modes[lane_id], self._lane_voucher_ids.get(lane_id)
        if self.store is not None:
            state = self.store.get_lane_guard_state(lane_id)
            if state is not None:
                mode = str(state.get("mode", LANE_MODE_TRIAL))
                self._lane_modes[lane_id] = mode
                vid = state.get("voucher_id")
                if vid:
                    self._lane_voucher_ids[lane_id] = str(vid)
                return mode, (str(vid) if vid else None)
        return LANE_MODE_TRIAL, None

    def _extract_routing_context(
        self,
        request: QuoteGuardRequest,
        ticket: Any = None,
        assignment: Any = None,
    ) -> dict[str, Any]:
        """从显式字段 / 裁决单 / 层 Assignment 中提取定价层裁决上下文。"""
        layer_id = request.layer_id or self.policy.pricing_layer_id
        experiment_id = request.experiment_id
        variant = request.variant
        ticket_id = request.ticket_id
        digest = request.routing_digest
        fallback_applied = False
        assignment_dict: dict[str, Any] | None = None

        def _as_dict(obj: Any) -> dict[str, Any] | None:
            if obj is None:
                return None
            if isinstance(obj, dict):
                return obj
            if hasattr(obj, "to_dict"):
                return obj.to_dict()
            return None

        ticket_dict = _as_dict(ticket)
        assignment_dict = _as_dict(assignment)

        if ticket_dict:
            ticket_id = ticket_id or str(ticket_dict.get("ticket_id", ""))
            digest = digest or str(ticket_dict.get("routing_digest", ""))
            assignments = ticket_dict.get("assignments", []) or []
            chosen = None
            for item in assignments:
                if str(item.get("layer_id", "")) == layer_id:
                    chosen = item
                    break
            if chosen is None and assignments:
                chosen = assignments[0]
            if chosen is not None:
                # 报价按裁决走：裁决单中的命中变体优先于请求自带的上下文字段
                assignment_dict = chosen

        if assignment_dict:
            layer_id = str(assignment_dict.get("layer_id", layer_id) or layer_id)
            experiment_id = str(
                assignment_dict.get("assigned_experiment_id")
                or assignment_dict.get("matched_experiment_id")
                or experiment_id
                or ""
            )
            variant = str(assignment_dict.get("assigned_variant", "") or variant or "")
            fallback_applied = bool(assignment_dict.get("fallback_applied", False))

        return {
            "layer_id": layer_id,
            "experiment_id": experiment_id,
            "variant": variant,
            "ticket_id": ticket_id,
            "routing_digest": digest,
            "fallback_applied": fallback_applied,
            "assignment": assignment_dict,
        }

    def resolve_quote(
        self,
        request: QuoteGuardRequest | dict[str, Any],
        ticket: Any = None,
        assignment: Any = None,
    ) -> QuotePriceDecision:
        """对一条找货报价执行护栏裁决，返回最终应执行的报价（适用试验价/基准价）。"""
        req = request if isinstance(request, QuoteGuardRequest) else QuoteGuardRequest.from_dict(request)
        ctx = self._extract_routing_context(req, ticket=ticket, assignment=assignment)
        lane_id = req.lane_id
        lane_mode, active_voucher_id = self._lane_mode(lane_id)

        prior_count = self._quote_counts.get(lane_id, 0)
        self._quote_counts[lane_id] = prior_count + 1
        if req.is_new_lane is not None:
            is_new_lane = bool(req.is_new_lane)
        elif req.lane_order_count is not None:
            is_new_lane = int(req.lane_order_count) == 0
        else:
            is_new_lane = prior_count == 0

        trusted_reference = self.price_book.reference_baseline(lane_id, req.baseline_price)
        outlier = self.price_book.extreme_assessment(req.quote_amount, trusted_reference)

        actions: list[str] = []
        evidence: dict[str, Any] = {
            "schema": "quote_price_decision_evidence.v1",
            "routing_context": {
                "ticket_id": ctx["ticket_id"],
                "routing_digest": ctx["routing_digest"],
                "layer_id": ctx["layer_id"],
                "experiment_id": ctx["experiment_id"],
                "assigned_variant": ctx["variant"],
                "routing_fallback_applied": ctx["fallback_applied"],
                "assignment": ctx["assignment"],
            },
            "price_reference": {
                "explicit_baseline_price": req.baseline_price,
                "catalog_baseline_price": self.price_book.catalog_baseline(lane_id),
                "trusted_reference_price": trusted_reference,
            },
            "outlier_assessment": outlier,
            "lane_mode": lane_mode,
            "lane_rollback_voucher_id": active_voucher_id,
            "is_new_lane": is_new_lane,
            "policy_thresholds": self.policy.thresholds_snapshot(),
        }

        if outlier["is_extreme"]:
            actions.append(
                f"sky_high_quote_quarantined:ratio={outlier['ratio']}>="
                f"{outlier['threshold_ratio']}（单车天价仅在本车道隔离，不影响其他干线）"
            )
            # 天价观测进入本车道隔离记录，绝不进入基准学习/其他车道状态
            self.price_book.observe_quote(
                lane_id,
                req.quote_amount,
                reference=trusted_reference,
                driver_id=req.driver_id,
                request_id=req.request_id,
            )
        else:
            self.price_book.observe_quote(
                lane_id,
                req.quote_amount,
                reference=trusted_reference,
                driver_id=req.driver_id,
                request_id=req.request_id,
            )

        # 计算适用价
        if lane_mode == LANE_MODE_BASELINE:
            final_price = trusted_reference if trusted_reference is not None else req.quote_amount
            price_source = "BASELINE_PRICE"
            rule_id = "lane_rollback_baseline"
            actions.append("lane_rollback_enforced:quote_follows_baseline")
            if active_voucher_id:
                actions.append(f"lane_rollback_voucher_bound:{active_voucher_id}")
        else:
            pricing_ref = trusted_reference if trusted_reference is not None else req.quote_amount
            applicable, source, rule_id, rule_actions = self._applicable(
                pricing_ref, ctx["variant"], ctx["experiment_id"]
            )
            actions.extend(rule_actions)
            band_ref = trusted_reference if trusted_reference is not None else req.quote_amount
            final_price, clamped = self._clamp(applicable, band_ref)
            price_source = source
            if clamped:
                actions.append(
                    f"price_clamped_to_band:[{self.policy.price_band_min_ratio},"
                    f"{self.policy.price_band_max_ratio}]x_reference"
                )
            if is_new_lane:
                actions.append(
                    f"new_lane_first_order:{price_source}:"
                    f"rule={rule_id}（新线首单取得适用试验价或基准价）"
                )
            if ctx["fallback_applied"]:
                actions.append("routing_ticket_fallback_to_baseline_variant")

        decision = QuotePriceDecision(
            decision_id=_new_id("QGD"),
            request_id=req.request_id,
            ticket_id=ctx["ticket_id"],
            routing_digest=ctx["routing_digest"],
            lane_id=lane_id,
            driver_id=req.driver_id,
            fleet_id=req.fleet_id,
            layer_id=ctx["layer_id"],
            experiment_id=ctx["experiment_id"],
            assigned_variant=ctx["variant"],
            candidate_quote_amount=float(req.quote_amount),
            reference_baseline_price=trusted_reference,
            final_quote_price=float(final_price),
            price_source=price_source,
            price_rule_id=rule_id,
            is_new_lane=is_new_lane,
            lane_mode=lane_mode,
            lane_rollback_voucher_id=active_voucher_id,
            outlier_detected=bool(outlier["is_extreme"]),
            guard_actions=tuple(actions),
            evidence=evidence,
            created_at=utc_now_iso(),
        )

        if self.store is not None:
            self.store.insert_quote_decision(decision.to_dict())
        return decision

    # 便于 bench / HTTP 以 dict 调用
    def resolve_quote_dict(self, payload: dict[str, Any], ticket: Any = None) -> dict[str, Any]:
        return self.resolve_quote(payload, ticket=ticket).to_dict()

    # 语义别名
    guard_quote = resolve_quote
    quote = resolve_quote
    guard_quote_dict = resolve_quote_dict

    def _applicable(
        self, reference: float, variant: str, experiment_id: str
    ) -> tuple[float, str, str, list[str]]:
        from .price_book import compute_applicable_price

        price, source, rule_id, actions = compute_applicable_price(
            self.policy, reference, variant, experiment_id
        )
        if price is None:  # 理论上 reference 已兜底为候选价
            return float(reference), "BASELINE_PRICE", "default_baseline", actions
        return price, source, rule_id, actions

    def _clamp(self, price: float, reference: float) -> tuple[float, bool]:
        from .price_book import clamp_to_band

        return clamp_to_band(price, reference, self.policy)

    # ------------------------------------------------------------------
    # R2/R3/R5：车道遥测接入、护栏裁决与回切凭证
    # ------------------------------------------------------------------

    def ingest_observations(
        self,
        observations: Sequence[EmptyRunObservation | dict[str, Any]],
        default_lane_id: str = "",
    ) -> list[EmptyRunObservation]:
        parsed: list[EmptyRunObservation] = []
        for item in observations:
            if isinstance(item, EmptyRunObservation):
                parsed.append(item)
            else:
                parsed.append(EmptyRunObservation.from_dict(item, default_lane_id=default_lane_id))
        self.tracker.ingest_many(parsed)
        return parsed

    def record_deal_summary(
        self, lane_id: str, exposures: int = 0, deals: int = 0, noshows: int = 0
    ) -> None:
        self.tracker.record_deal_summary(lane_id, exposures, deals, noshows)

    def evaluate_lane(
        self,
        lane_id: str,
        observations: Sequence[EmptyRunObservation | dict[str, Any]] | None = None,
        *,
        policy_override: QuoteGuardPolicy | dict[str, Any] | None = None,
        auto_rollback: bool | None = None,
        actor: str = "quote_guardrail",
        routing_digest: str = "",
        force_stop: bool = False,
        is_new_lane: bool | None = None,
        deal_summary: dict[str, int] | None = None,
    ) -> LaneGuardVerdict:
        """评估单条车道；命中硬规则时生成并（可选）持久化车道回切凭证。"""
        policy = self._resolve_policy(policy_override)
        if observations:
            self.ingest_observations(observations, default_lane_id=str(lane_id))
        if deal_summary:
            self.tracker.record_deal_summary(
                str(lane_id),
                exposures=int(deal_summary.get("exposures", 0)),
                deals=int(deal_summary.get("deals", 0)),
                noshows=int(deal_summary.get("noshows", 0)),
            )

        current_mode, _ = self._lane_mode(str(lane_id))
        signals = self.tracker.evaluate_rollback_signals(str(lane_id), policy)
        verdict = adjudicate_lane_signals(
            str(lane_id),
            signals,
            policy,
            current_mode=current_mode,
            routing_digest=routing_digest,
            is_new_lane=is_new_lane,
            force_stop=force_stop,
            actor=actor,
        )

        # 纯评估模式：只返回裁决，不生成凭证、不改变车道模式
        if verdict.should_rollback and auto_rollback is False:
            return verdict

        voucher: LaneRollbackVoucher | None = None
        if verdict.should_rollback:
            rule = verdict.trigger_rules[0] if verdict.trigger_rules else verdict.decision
            reason = "；".join(verdict.reasons)[:500]
            voucher = LaneRollbackVoucher(
                voucher_id=_new_id("LRV"),
                lane_id=str(lane_id),
                action="LANE_ROLLBACK",
                from_mode=LANE_MODE_TRIAL,
                to_mode=LANE_MODE_BASELINE,
                rule=rule,
                reason=reason,
                actor=actor,
                routing_digest=routing_digest,
                evidence=verdict.evidence,
                created_at=utc_now_iso(),
            )
            self._vouchers.append(voucher)
            verdict = replace(verdict, voucher_id=voucher.voucher_id)
            self._lane_modes[str(lane_id)] = LANE_MODE_BASELINE
            self._lane_voucher_ids[str(lane_id)] = voucher.voucher_id

            if self.store is not None:
                voucher_dict = voucher.to_dict()
                self.store.insert_lane_rollback_voucher(voucher_dict)
                self.store.upsert_lane_guard_state(
                    {
                        "lane_id": str(lane_id),
                        "mode": LANE_MODE_BASELINE,
                        "state": verdict.state,
                        "decision": verdict.decision,
                        "voucher_id": voucher.voucher_id,
                        "routing_digest": routing_digest,
                        "payload": verdict.to_dict(),
                    }
                )
                # 同步镜像到统一审计台账（breaker_vouchers），使 /api/ab/journal
                # 与既有回切凭证查询能一并查清车道级回切依据。
                mirror = {
                    "voucher_id": voucher.voucher_id,
                    "layer_id": str(lane_id),
                    "action": "LANE_ROLLBACK",
                    "from_state": LANE_MODE_TRIAL,
                    "to_state": LANE_MODE_BASELINE,
                    "previous_version": 0,
                    "new_version": 1,
                    "routing_digest": routing_digest,
                    "reason": reason,
                    "actor": actor,
                    "trigger_metrics": {"lane_quote_guard": verdict.evidence},
                    "invalidated_modules": ["quote_guardrail"],
                    "created_at": voucher.created_at,
                    "scope": "lane",
                    "evidence": verdict.evidence,
                }
                self.store.insert_voucher(mirror)

        return verdict

    def decide_portfolio(
        self,
        lanes: Sequence[dict[str, Any]],
        *,
        policy_override: QuoteGuardPolicy | dict[str, Any] | None = None,
        routing_digest: str = "",
        actor: str = "quote_guardrail",
        auto_rollback: bool = True,
    ) -> PortfolioDecision:
        """对一批新线做组合裁决：证据不足时由护栏决定哪些线继续。"""
        verdicts: list[LaneGuardVerdict] = []
        for item in lanes:
            lane_id = str(item["lane_id"])
            observations = item.get("observations") or item.get("empty_run_events") or []
            deal_summary = item.get("deal_summary") or item.get("rate_summary")
            verdict = self.evaluate_lane(
                lane_id,
                observations=observations,
                policy_override=policy_override,
                auto_rollback=auto_rollback,
                actor=str(item.get("actor", actor)),
                routing_digest=str(item.get("routing_digest", routing_digest)),
                force_stop=bool(item.get("force_stop", False)),
                is_new_lane=item.get("is_new_lane"),
                deal_summary=deal_summary,
            )
            verdicts.append(verdict)

        continuing = tuple(v.lane_id for v in verdicts if v.continue_trial)
        rolled = tuple(
            v.lane_id
            for v in verdicts
            if v.should_rollback and v.decision == "ROLLBACK_BASELINE"
        )
        stopped = tuple(
            v.lane_id for v in verdicts if v.decision == "STOP_TRIAL_COST_CAP"
        )
        insufficient = tuple(
            v.lane_id for v in verdicts if v.decision == "CONTINUE_INSUFFICIENT_EVIDENCE"
        )
        return PortfolioDecision(
            decisions=tuple(verdicts),
            continuing_lanes=continuing,
            rolled_back_lanes=rolled,
            stopped_lanes=stopped,
            insufficient_evidence_lanes=insufficient,
            routing_digest=routing_digest,
            evaluated_at=utc_now_iso(),
        )

    # 公开接口别名，兼容不同调用命名习惯
    evaluate = evaluate_lane
    assess_lane = evaluate_lane
    guard_lane = evaluate_lane
    rollback_lane = evaluate_lane
    decide_lanes = decide_portfolio
    decide_continuation = decide_portfolio
    record_observations = ingest_observations
    add_observations = ingest_observations

    # ------------------------------------------------------------------
    # 查询与审计
    # ------------------------------------------------------------------

    def list_lane_vouchers(self, limit: int = 50) -> list[dict[str, Any]]:
        if self.store is not None:
            return self.store.fetch_recent_lane_rollback_vouchers(limit=limit)
        return [v.to_dict() for v in reversed(self._vouchers)][:max(1, int(limit))]

    def list_quote_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        if self.store is not None:
            return self.store.fetch_recent_quote_decisions(limit=limit)
        return []

    def lane_states(self) -> list[dict[str, Any]]:
        if self.store is not None:
            return self.store.list_lane_guard_states()
        return [
            {"lane_id": lane_id, "mode": mode, "voucher_id": self._lane_voucher_ids.get(lane_id)}
            for lane_id, mode in sorted(self._lane_modes.items())
        ]

    def price_isolation_snapshot(self) -> dict[str, Any]:
        return self.price_book.lane_isolation_snapshot()

    def _resolve_policy(
        self, override: QuoteGuardPolicy | dict[str, Any] | None
    ) -> QuoteGuardPolicy:
        if isinstance(override, QuoteGuardPolicy):
            return override
        if isinstance(override, dict):
            return QuoteGuardPolicy.from_dict(override)
        return self.policy

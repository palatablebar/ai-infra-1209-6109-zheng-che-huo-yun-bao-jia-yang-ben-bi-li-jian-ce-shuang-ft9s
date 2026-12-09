"""新线试跑继续/回切裁决：证据不足时由护栏显式决定哪些线继续。

决策优先级（确定性）：

1. 车道已处于回切/止损模式 -> 维持基线（幂等），凭证链可复查；
2. 命中硬性回切规则（多支车队持续放空 / 爽约率绝对越线）->
   ``ROLLBACK_BASELINE``，报价立即回切基准价并生成回切凭证；
3. 空驶赔偿累计触及上限 -> ``STOP_TRIAL_COST_CAP``（先停以少赔空驶费）；
4. 证据充分（曝光与成交均达下限）且指标健康 -> ``CONTINUE_TRIAL``；
5. 证据不足 -> ``CONTINUE_INSUFFICIENT_EVIDENCE``：护栏选择继续试跑以攒够
   样本（一停就再也攒不够），并在证据包中写明样本缺口与继续依据。
"""

from __future__ import annotations

from typing import Any

from ..core.ab_wal_store import utc_now_iso
from .contracts import (
    DECISION_CONTINUE_INSUFFICIENT,
    DECISION_CONTINUE_TRIAL,
    DECISION_ROLLBACK_BASELINE,
    DECISION_STOP_COST_CAP,
    LANE_MODE_BASELINE,
    LANE_MODE_TRIAL,
    LANE_STATE_ROLLED_BACK,
    LANE_STATE_STOPPED,
    LANE_STATE_TRIALING,
    LaneGuardVerdict,
    QuoteGuardPolicy,
)


def build_evidence_bundle(
    lane_id: str,
    signals: dict[str, Any],
    policy: QuoteGuardPolicy,
    decision: str,
    routing_digest: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造可查清依据的证据快照：规则、阈值、指标、车队流水与摘要。"""
    rate = signals.get("rate", {})
    fleets = signals.get("fleet_summaries", [])
    evidence: dict[str, Any] = {
        "schema": "lane_quote_guard_evidence.v1",
        "lane_id": lane_id,
        "decision": decision,
        "policy_thresholds": policy.thresholds_snapshot(),
        "trigger_rules": list(signals.get("trigger_rules", [])),
        "metrics": {
            "observation_count": signals.get("observation_count", 0),
            "exposures": rate.get("exposures", 0),
            "deals": rate.get("deals", 0),
            "noshows": rate.get("noshows", 0),
            "noshow_rate": rate.get("noshow_rate"),
            "noshow_rate_status": rate.get("noshow_rate_status", "UNKNOWN"),
            "noshow_rate_ci_upper": rate.get("noshow_rate_ci_upper"),
            "total_empty_runs": signals.get("total_empty_runs", 0),
            "total_deadhead_compensation": round(
                float(signals.get("total_compensation", 0.0) or 0.0), 2
            ),
        },
        "fleets": [item.to_dict() for item in fleets],
        "persistent_fleet_ids": [item.fleet_id for item in signals.get("persistent_fleets", [])],
        "routing_digest": routing_digest,
        "evaluated_at": utc_now_iso(),
    }
    if extra:
        evidence.update(extra)
    return evidence


def adjudicate_lane_signals(
    lane_id: str,
    signals: dict[str, Any],
    policy: QuoteGuardPolicy,
    *,
    current_mode: str = LANE_MODE_TRIAL,
    routing_digest: str = "",
    voucher_id: str | None = None,
    evaluated_at: str | None = None,
    is_new_lane: bool | None = None,
    force_stop: bool = False,
    actor: str = "quote_guardrail",
) -> LaneGuardVerdict:
    """把信号快照裁决为车道护栏结论（纯函数，不做持久化）。"""
    rate = signals.get("rate", {})
    fleets = tuple(signals.get("fleet_summaries", []))
    persistent = list(signals.get("persistent_fleets", []))
    rules = tuple(signals.get("trigger_rules", []))
    now = evaluated_at or utc_now_iso()

    deals = int(rate.get("deals", 0))
    exposures = int(rate.get("exposures", 0))
    noshows = int(rate.get("noshows", 0))
    noshow_rate = rate.get("noshow_rate")
    noshow_status = str(rate.get("noshow_rate_status", "UNKNOWN"))
    ci_upper = rate.get("noshow_rate_ci_upper")
    total_comp = float(signals.get("total_compensation", 0.0) or 0.0)
    is_new = is_new_lane if is_new_lane is not None else (deals == 0 and exposures == 0)

    reasons: list[str] = []
    decision: str
    mode = current_mode if current_mode in (LANE_MODE_TRIAL, LANE_MODE_BASELINE) else LANE_MODE_TRIAL
    state = LANE_STATE_TRIALING
    should_rollback = False
    continue_trial = True

    multi_fleet_rule = any(r.startswith("multi_fleet_persistent_empty") for r in rules)
    noshow_rule = any(r.startswith("noshow_rate_absolute_breach") for r in rules)
    cost_rule = any(r.startswith("deadhead_compensation_cap") for r in rules)

    if current_mode == LANE_MODE_BASELINE:
        # 已回切/止损的车道维持基线；若本轮仍有硬证据则把规则补进凭证链
        decision = (
            DECISION_STOP_COST_CAP
            if (cost_rule and not (multi_fleet_rule or noshow_rule))
            else DECISION_ROLLBACK_BASELINE
        )
        mode = LANE_MODE_BASELINE
        state = LANE_STATE_STOPPED if decision == DECISION_STOP_COST_CAP else LANE_STATE_ROLLED_BACK
        should_rollback = True
        continue_trial = False
        reasons.append(f"lane_already_in_baseline_mode:{state}")
        if rules:
            reasons.extend(rules)
    elif force_stop:
        decision = DECISION_STOP_COST_CAP
        mode = LANE_MODE_BASELINE
        state = LANE_STATE_STOPPED
        should_rollback = True
        continue_trial = False
        reasons.append(f"forced_stop_by:{actor}")
    elif multi_fleet_rule or noshow_rule:
        decision = DECISION_ROLLBACK_BASELINE
        mode = LANE_MODE_BASELINE
        state = LANE_STATE_ROLLED_BACK
        should_rollback = True
        continue_trial = False
        if multi_fleet_rule:
            reasons.append(
                f"{len(persistent)} 支车队在该车道持续放空，命中多车队回切规则，车道回切基准价"
            )
        if noshow_rule:
            reasons.append("成交后爽约率越过绝对上限，零/低爽约之外的高风险臂必须回切")
        reasons.extend(rules)
    elif cost_rule:
        decision = DECISION_STOP_COST_CAP
        mode = LANE_MODE_BASELINE
        state = LANE_STATE_STOPPED
        should_rollback = True
        continue_trial = False
        reasons.append("空驶赔偿累计触及上限，先停试跑以减少空驶费赔付")
        reasons.extend(rules)
    elif exposures >= policy.min_evidence_exposures and deals >= policy.min_evidence_deals:
        decision = DECISION_CONTINUE_TRIAL
        state = LANE_STATE_TRIALING
        continue_trial = True
        if noshow_status == "KNOWN" and noshow_rate is not None:
            reasons.append(
                "证据充分且爽约率已知"
                f"({noshow_rate:.4f}, Wilson上界={ci_upper})，指标未越线，继续试跑"
            )
        else:
            reasons.append("证据充分，继续试跑")
    else:
        decision = DECISION_CONTINUE_INSUFFICIENT
        state = LANE_STATE_TRIALING
        continue_trial = True
        gap_exposures = max(0, policy.min_evidence_exposures - exposures)
        gap_deals = max(0, policy.min_evidence_deals - deals)
        reasons.append(
            "证据不足（"
            f"曝光 {exposures}/{policy.min_evidence_exposures}，成交 {deals}/{policy.min_evidence_deals}；"
            f"缺口 曝光{gap_exposures}/成交{gap_deals}）；"
            "试跑一旦停止无法继续攒样，护栏裁决该线继续试跑并保持监控"
        )
        if noshow_status == "UNKNOWN":
            reasons.append("当前无成交，爽约率标记为 UNKNOWN，不得按 0% 解读")
        elif noshows == 0 and deals > 0:
            reasons.append(
                f"已有 {deals} 笔成交且零爽约，率值按 KNOWN=0 评估（Wilson 上界 {ci_upper}）"
            )

    evidence = build_evidence_bundle(
        lane_id=lane_id,
        signals=signals,
        policy=policy,
        decision=decision,
        routing_digest=routing_digest,
        extra={
            "is_new_lane": is_new,
            "continue_policy": "insufficient_evidence_continue_to_accumulate_samples",
            "actor": actor,
        },
    )

    return LaneGuardVerdict(
        lane_id=lane_id,
        mode=mode,
        state=state,
        decision=decision,
        continue_trial=continue_trial,
        should_rollback=should_rollback,
        is_new_lane=is_new,
        exposures=exposures,
        deals=deals,
        noshows=noshows,
        noshow_rate=noshow_rate,
        noshow_rate_status=noshow_status,
        noshow_rate_ci_upper=ci_upper,
        distinct_fleets=len({item.fleet_id for item in fleets}),
        persistent_fleet_count=len(persistent),
        fleets=fleets,
        total_empty_runs=int(signals.get("total_empty_runs", sum(item.empty_events for item in fleets))),
        total_compensation=total_comp,
        trigger_rules=rules,
        reasons=tuple(reasons),
        evidence=evidence,
        voucher_id=voucher_id,
        routing_digest=routing_digest,
        evaluated_at=now,
    )

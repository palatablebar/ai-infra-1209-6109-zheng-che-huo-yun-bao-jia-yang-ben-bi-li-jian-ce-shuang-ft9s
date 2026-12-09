"""爽约率可知性判定、Wilson 有界上界与按车道隔离的价格簿。

核心不变量：

* 成交数为 0 时爽约率没有定义，返回 ``None`` + ``UNKNOWN`` 标记，绝不用 0.0 冒充；
* 成交数 > 0 时（含零爽约）率值为已知（``KNOWN``，零爽约即 0.0），并给出 Wilson
  95% 上界作为保守评估，零爽约不等于“无风险”但仍正常进入裁决；
* 价格簿的所有统计状态按 ``lane_id`` 物理隔离，单车天价只在本车道内被识别、
  隔离与钳制，不会进入其他干线的基准价学习。
"""

from __future__ import annotations

import math
import statistics
import threading
from dataclasses import dataclass, field
from typing import Any

from ..noshow_guardrail.guardrail_eval import WelfordAccumulator
from .contracts import (
    NOSHOW_KNOWN,
    NOSHOW_UNKNOWN,
    PRICE_SOURCE_BASELINE,
    PRICE_SOURCE_TRIAL,
    QuoteGuardPolicy,
)

WILSON_Z_95 = 1.959963984540054


def wilson_upper_bound(successes: int, trials: int, z: float = WILSON_Z_95) -> float | None:
    """Wilson 得分区间上界；``trials <= 0`` 时不可计算（返回 None）。

    这里 successes 为爽约数、trials 为成交数。零爽约（successes=0）时上界为
    ``z^2 / (n + z^2)``（约 3.84/(n+3.84)），保证“成交后零爽约仍要评估”。
    """
    if trials <= 0:
        return None
    p_hat = max(0.0, min(1.0, successes / trials))
    denom = 1.0 + (z * z) / trials
    center = p_hat + (z * z) / (2.0 * trials)
    half = z * math.sqrt(p_hat * (1.0 - p_hat) / trials + (z * z) / (4.0 * trials * trials))
    return max(0.0, min(1.0, (center + half) / denom))


def evaluate_noshow_rate(noshows: int, deals: int) -> tuple[float | None, str, float | None]:
    """返回 ``(rate, status, ci_upper)``。

    无成交 -> ``(None, UNKNOWN, None)``；有成交 -> ``(noshows/deals, KNOWN, wilson上界)``。
    """
    if deals <= 0:
        return None, NOSHOW_UNKNOWN, None
    rate = max(0.0, min(1.0, noshows / deals))
    return rate, NOSHOW_KNOWN, wilson_upper_bound(noshows, deals)


@dataclass
class LanePriceState:
    """单条车道独立的价格学习状态（与其他车道无任何共享可变统计）。"""

    lane_id: str
    observed_prices: list[float] = field(default_factory=list)
    welford: WelfordAccumulator = field(default_factory=WelfordAccumulator)
    quarantined_count: int = 0
    sky_price_records: list[dict[str, Any]] = field(default_factory=list)

    def robust_baseline(self) -> float | None:
        """以中位数作为车道基准价，抗单车天价污染；样本不足时回退 Welford 均值。"""
        if not self.observed_prices:
            return None
        try:
            return float(statistics.median(self.observed_prices))
        except statistics.StatisticsError:
            return self.welford.mean if self.welford.count else None


class LanePriceBook:
    """按车道隔离的基准价目录 + 稳健价格学习 + 天价识别。

    线程安全；不同 ``lane_id`` 的状态对象完全独立，一条车道的天价观测只会被
    计入该车道的隔离记录，不会更新任何全局/其他干线基准。
    """

    def __init__(self, policy: QuoteGuardPolicy | None = None) -> None:
        self.policy = policy or QuoteGuardPolicy()
        self._lock = threading.RLock()
        self._states: dict[str, LanePriceState] = {}
        # 外部目录基准（配置/上游车道运价表），同样按车道键控
        self._catalog: dict[str, float] = dict(self.policy.lane_baseline_prices)

    def set_catalog_baseline(self, lane_id: str, price: float) -> None:
        with self._lock:
            self._catalog[str(lane_id)] = float(price)

    def get_state(self, lane_id: str) -> LanePriceState:
        with self._lock:
            state = self._states.get(lane_id)
            if state is None:
                state = LanePriceState(lane_id=str(lane_id))
                self._states[lane_id] = state
            return state

    def catalog_baseline(self, lane_id: str) -> float | None:
        with self._lock:
            value = self._catalog.get(str(lane_id))
            return float(value) if value is not None else None

    def reference_baseline(
        self,
        lane_id: str,
        explicit_baseline: float | None = None,
        learn_from_observations: bool = True,
    ) -> float | None:
        """解析车道适用基准价：显式传入 > 配置目录 > 本车道稳健中位数。"""
        if explicit_baseline is not None and explicit_baseline > 0:
            return float(explicit_baseline)
        catalog = self.catalog_baseline(lane_id)
        if catalog is not None and catalog > 0:
            return catalog
        if learn_from_observations:
            state = self.get_state(lane_id)
            with self._lock:
                return state.robust_baseline()
        return None

    def extreme_assessment(
        self, candidate: float, reference: float | None
    ) -> dict[str, Any]:
        """判断候选报价是否为“单车天价”。

        以相对车道基准的倍数为主判据；无基准时不做天价定性（避免新线首单误杀）。
        """
        if reference is None or reference <= 0 or candidate <= 0:
            return {
                "is_extreme": False,
                "ratio": None,
                "threshold_ratio": self.policy.extreme_quote_ratio,
                "reason": "no_lane_reference",
            }
        ratio = candidate / reference
        is_extreme = ratio >= self.policy.extreme_quote_ratio
        return {
            "is_extreme": bool(is_extreme),
            "ratio": round(ratio, 6),
            "threshold_ratio": self.policy.extreme_quote_ratio,
            "reference_price": round(reference, 6),
            "reason": "sky_high_quote_ratio_exceeded" if is_extreme else "within_ratio",
        }

    def observe_quote(
        self,
        lane_id: str,
        price: float,
        reference: float | None = None,
        driver_id: str = "",
        request_id: str = "",
    ) -> dict[str, Any]:
        """观测一条候选报价；天价记录被隔离，不进入车道基准学习。

        返回该观测的处置结果（accepted_into_baseline / quarantined）。
        """
        assessment = self.extreme_assessment(price, reference)
        state = self.get_state(lane_id)
        with self._lock:
            if assessment["is_extreme"]:
                state.quarantined_count += 1
                state.sky_price_records.append(
                    {
                        "request_id": request_id,
                        "driver_id": driver_id,
                        "quote_price": float(price),
                        "reference_baseline_price": reference,
                        "ratio": assessment["ratio"],
                    }
                )
                return {"accepted_into_baseline": False, "quarantined": True, **assessment}
            state.observed_prices.append(float(price))
            state.welford.add(float(price))
            return {"accepted_into_baseline": True, "quarantined": False, **assessment}

    def lane_isolation_snapshot(self) -> dict[str, Any]:
        """导出各车道独立价格状态，供“天价不波及其他干线”的审计与测试核对。"""
        with self._lock:
            return {
                lane_id: {
                    "catalog_baseline": self._catalog.get(lane_id),
                    "learned_robust_baseline": state.robust_baseline(),
                    "observed_count": len(state.observed_prices),
                    "quarantined_count": state.quarantined_count,
                    "sky_price_records": list(state.sky_price_records),
                }
                for lane_id, state in sorted(self._states.items())
            }


def clamp_to_band(
    price: float, reference: float | None, policy: QuoteGuardPolicy
) -> tuple[float, bool]:
    """把适用价钳制到基准价的允许波动带；无基准时原样返回。"""
    if reference is None or reference <= 0:
        return float(price), False
    lower = reference * policy.price_band_min_ratio
    upper = reference * policy.price_band_max_ratio
    if price < lower:
        return float(lower), True
    if price > upper:
        return float(upper), True
    return float(price), False


def compute_applicable_price(
    policy: QuoteGuardPolicy,
    reference: float | None,
    variant: str,
    experiment_id: str = "",
) -> tuple[float | None, str, str, list[str]]:
    """按裁决命中的变体/实验查找试验价规则，计算新线首单适用价。

    返回 ``(price, price_source, rule_id, actions)``。规则查找顺序：
    变体精确键（含 ``layer::baseline`` 回切形态）-> 实验 ID -> 基准兜底。
    """
    actions: list[str] = []
    rules = policy.trial_price_rules or {}
    rule: dict[str, Any] | None = None
    rule_key = ""
    for key in (variant, f"{variant}::{experiment_id}" if experiment_id else "", experiment_id):
        if key and key in rules:
            rule = rules[key]
            rule_key = key
            break

    if rule is None:
        # 未配置显式试验价规则：裁决到哪个变体就以车道基准价作为适用价
        if reference is None:
            return None, PRICE_SOURCE_BASELINE, "default_baseline", [
                "no_price_rule_fallback_baseline"
            ]
        return float(reference), PRICE_SOURCE_BASELINE, "default_baseline", [
            "no_price_rule_fallback_baseline"
        ]

    kind = str(rule.get("kind", "baseline"))
    rule_id = str(rule.get("rule_id", f"rule:{rule_key or kind}"))

    if kind == "baseline" or not reference:
        if reference is None:
            # 新线且无任何基准：调用方会以候选价作为临时基准，这里返回 None 由上层处理
            return None, PRICE_SOURCE_TRIAL if kind != "baseline" else PRICE_SOURCE_BASELINE, rule_id, [
                "trial_rule_without_reference_use_candidate_baseline"
            ]
        return float(reference), PRICE_SOURCE_BASELINE if kind == "baseline" else PRICE_SOURCE_TRIAL, rule_id, actions

    value = float(rule.get("value", 1.0))
    if kind == "multiplier":
        price = reference * value
    elif kind == "discount":
        price = reference * (1.0 - value)
    elif kind == "adjustment":
        price = reference + value
    elif kind == "fixed":
        price = value
    else:  # pragma: no cover - defensive
        price = reference
        actions.append(f"unknown_price_rule_kind:{kind}_fallback_baseline")

    source = PRICE_SOURCE_BASELINE if kind == "baseline" else PRICE_SOURCE_TRIAL
    return float(price), source, rule_id, actions

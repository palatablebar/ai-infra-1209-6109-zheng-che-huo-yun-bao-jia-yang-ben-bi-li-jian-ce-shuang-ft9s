"""车道/车队放空观测累积与“多支车队持续放空”检测。

判定口径（确定性、可追溯）：

* 观测按 ``(ts, 摄入序号)`` 稳定排序后，按车队计算连续放空最长连串
  ``longest_empty_streak`` 与末尾连串 ``current_empty_streak``；同时间戳保持
  摄入顺序，保证结果可复现；
* 当至少 ``min_distinct_fleets_for_rollback`` 支不同车队各自出现
  ``>= min_persistent_empty_streak`` 的持续放空连串时，车道命中
  ``multi_fleet_persistent_empty`` 回切规则；
* 每条车队摘要保留证据事件 ID 与时间戳，回切凭证可逐条复查依据；
* 成交/爽约计数独立累积，爽约率经 :func:`evaluate_noshow_rate` 标记可知性。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Iterable

from .contracts import EmptyRunObservation, FleetEmptySummary, QuoteGuardPolicy
from .price_book import evaluate_noshow_rate


@dataclass
class FleetEmptyTrack:
    fleet_id: str
    records: list[EmptyRunObservation] = field(default_factory=list)

    def add(self, obs: EmptyRunObservation) -> None:
        self.records.append(obs)

    def ordered_records(self) -> list[EmptyRunObservation]:
        # enumerate 下标即摄入顺序；(ts, 摄入序) 排序对同时间戳事件保持稳定
        indexed = list(enumerate(self.records))
        indexed.sort(key=lambda pair: (int(pair[1].ts), pair[0]))
        return [obs for _, obs in indexed]

    def summarize(self, min_streak: int) -> FleetEmptySummary:
        ordered = self.ordered_records()
        empty_records = [obs for obs in ordered if obs.empty_run]

        longest = 0
        run = 0
        best_streak_events: list[EmptyRunObservation] = []
        current_streak_events: list[EmptyRunObservation] = []
        for obs in ordered:
            if obs.empty_run:
                run += 1
                current_streak_events.append(obs)
                if run > longest:
                    longest = run
                    best_streak_events = list(current_streak_events)
            else:
                run = 0
                current_streak_events = []

        tail = 0
        for obs in reversed(ordered):
            if obs.empty_run:
                tail += 1
            else:
                break

        evidence_events = best_streak_events if best_streak_events else empty_records
        event_ids = tuple(
            (obs.event_id or f"{obs.driver_id or 'DRV'}@{obs.ts}")
            for obs in evidence_events
        )
        timestamps = tuple(int(obs.ts) for obs in evidence_events)
        compensation = sum(float(obs.deadhead_compensation or 0.0) for obs in empty_records)
        return FleetEmptySummary(
            fleet_id=self.fleet_id,
            empty_events=len(empty_records),
            longest_empty_streak=longest,
            current_empty_streak=tail,
            total_compensation=compensation,
            persistent=longest >= min_streak,
            evidence_event_ids=event_ids,
            evidence_timestamps=timestamps,
        )


@dataclass
class LaneTelemetry:
    lane_id: str
    observations: list[EmptyRunObservation] = field(default_factory=list)
    fleets: dict[str, FleetEmptyTrack] = field(default_factory=dict)
    exposures: int = 0
    deals: int = 0
    noshows: int = 0
    total_compensation: float = 0.0

    def ingest(self, obs: EmptyRunObservation) -> None:
        self.observations.append(obs)
        fleet_key = obs.fleet_id or f"__UNASSIGNED__:{obs.driver_id or 'unknown'}"
        track = self.fleets.get(fleet_key)
        if track is None:
            track = FleetEmptyTrack(fleet_id=fleet_key)
            self.fleets[fleet_key] = track
        track.add(obs)

        self.exposures += max(0, int(obs.exposures))
        accepted = max(0, int(obs.accepted))
        if obs.exposures and accepted > int(obs.exposures):
            accepted = int(obs.exposures)
        self.deals += accepted
        self.noshows += min(max(0, int(obs.noshow)), accepted)
        if obs.empty_run:
            self.total_compensation += float(obs.deadhead_compensation or 0.0)

    def record_deal_summary(
        self, exposures: int = 0, deals: int = 0, noshows: int = 0
    ) -> None:
        """直接注入车道级成交/爽约汇总（用于上游台账聚合，无逐条事件时）。"""
        self.exposures += max(0, int(exposures))
        self.deals += max(0, int(deals))
        self.noshows += min(max(0, int(noshows)), max(0, int(deals)))

    def rate_snapshot(self) -> dict[str, Any]:
        rate, status, upper = evaluate_noshow_rate(self.noshows, self.deals)
        return {
            "exposures": self.exposures,
            "deals": self.deals,
            "noshows": self.noshows,
            "noshow_rate": rate,
            "noshow_rate_status": status,
            "noshow_rate_ci_upper": upper,
        }

    def fleet_summaries(self, policy: QuoteGuardPolicy) -> list[FleetEmptySummary]:
        summaries = [
            track.summarize(policy.min_persistent_empty_streak)
            for track in self.fleets.values()
        ]
        return sorted(summaries, key=lambda item: (-item.longest_empty_streak, item.fleet_id))


class LaneEmptyRunTracker:
    """线程安全的车道遥测累积器（纯内存；持久化由服务层可选接入 store）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._lanes: dict[str, LaneTelemetry] = {}

    def ingest(self, observation: EmptyRunObservation) -> LaneTelemetry:
        with self._lock:
            lane = self._lanes.get(observation.lane_id)
            if lane is None:
                lane = LaneTelemetry(lane_id=observation.lane_id)
                self._lanes[observation.lane_id] = lane
            lane.ingest(observation)
            return lane

    def ingest_many(self, observations: Iterable[EmptyRunObservation]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for obs in observations:
            lane = self.ingest(obs)
            counts[lane.lane_id] = counts.get(lane.lane_id, 0) + 1
        return counts

    def record_deal_summary(
        self, lane_id: str, exposures: int = 0, deals: int = 0, noshows: int = 0
    ) -> LaneTelemetry:
        with self._lock:
            lane = self._lanes.get(str(lane_id))
            if lane is None:
                lane = LaneTelemetry(lane_id=str(lane_id))
                self._lanes[lane_id] = lane
            lane.record_deal_summary(exposures, deals, noshows)
            return lane

    def get(self, lane_id: str) -> LaneTelemetry | None:
        with self._lock:
            return self._lanes.get(str(lane_id))

    def lane_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._lanes.keys())

    def evaluate_rollback_signals(self, lane_id: str, policy: QuoteGuardPolicy) -> dict[str, Any]:
        """计算车道回切信号与结构化证据（不产生副作用）。"""
        with self._lock:
            lane = self._lanes.get(str(lane_id))
            if lane is None:
                return {
                    "lane_id": str(lane_id),
                    "has_telemetry": False,
                    "fleet_summaries": [],
                    "persistent_fleets": [],
                    "trigger_rules": [],
                    "rate": {
                        "exposures": 0,
                        "deals": 0,
                        "noshows": 0,
                        "noshow_rate": None,
                        "noshow_rate_status": "UNKNOWN",
                        "noshow_rate_ci_upper": None,
                    },
                    "total_empty_runs": 0,
                    "total_compensation": 0.0,
                    "observation_count": 0,
                }
            fleets = lane.fleet_summaries(policy)
            persistent = [
                item
                for item in fleets
                if item.longest_empty_streak >= policy.min_persistent_empty_streak
            ]
            rules: list[str] = []
            if len(persistent) >= policy.min_distinct_fleets_for_rollback:
                rules.append(
                    "multi_fleet_persistent_empty:"
                    f"fleets={len(persistent)}>={policy.min_distinct_fleets_for_rollback},"
                    f"streak>={policy.min_persistent_empty_streak}"
                )
            rate = lane.rate_snapshot()
            if (
                policy.auto_rollback_on_noshow_spike
                and lane.deals >= policy.min_deals_for_rate_verdict
                and rate["noshow_rate"] is not None
                and rate["noshow_rate"] >= policy.max_noshow_rate_absolute
            ):
                rules.append(
                    "noshow_rate_absolute_breach:"
                    f"rate={rate['noshow_rate']:.4f}>={policy.max_noshow_rate_absolute:.4f}"
                )
            if lane.total_compensation >= policy.max_deadhead_compensation_per_lane:
                rules.append(
                    "deadhead_compensation_cap:"
                    f"compensation={lane.total_compensation:.2f}>="
                    f"{policy.max_deadhead_compensation_per_lane:.2f}"
                )
            return {
                "lane_id": lane.lane_id,
                "has_telemetry": True,
                "fleet_summaries": fleets,
                "persistent_fleets": persistent,
                "trigger_rules": rules,
                "rate": rate,
                "total_empty_runs": sum(item.empty_events for item in fleets),
                "total_compensation": lane.total_compensation,
                "observation_count": len(lane.observations),
            }

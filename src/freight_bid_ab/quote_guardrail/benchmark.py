"""高峰并发性能护栏：尾延迟（p99）与峰值内存增幅上限均为 10%。

测量模型（与业务条款对齐）：在**相同的高峰并发**下配对运行两条真实热路径——

* ``baseline``：护栏上线前的正交分流报价路径（SHA-256 分桶 + 槽位解析）；
* ``guarded``：在同一路径上叠加整车报价护栏裁决（适用价解析 + 车道价格簿 +
  证据裁决）。

分别采集每请求服务耗时的 p99 尾延迟与臂内进程峰值驻留内存（RSS 采样），
增幅 = guarded / baseline - 1，多次重复取中位数后交由
:func:`check_performance_gate` 按“一成”上限裁决。该配对口径消除了并发调度
噪声对两条路径的共同影响，也直接回答“护栏在高峰并发下给尾延迟/峰值内存
带来的增幅是否超过一成”。

纯裁决函数 :func:`check_performance_gate` 可对任意实测/回放指标做阈值判定；
:func:`run_performance_guard_benchmark` 是真实并发压测入口，供 CLI、HTTP
``/api/quote/bench`` 与测试复用。
"""

from __future__ import annotations

import gc
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .contracts import QuoteGuardPolicy


def percentile_linear(values: Sequence[float], q: float) -> float:
    """线性插值百分位（确定性）；``q`` 取 0..1。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return float(ordered[0])
    pos = (n - 1) * q
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return float(ordered[lower])
    frac = pos - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * frac)


# 向后兼容别名（最近秩口径不再用于门限，但保留工具名）
def percentile_nearest_rank(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    rank = max(1, min(n, int(math.ceil(q * n))))
    return float(ordered[rank - 1])


@dataclass(frozen=True)
class PerfGateResult:
    """性能护栏裁决结果。"""

    tail_latency_growth_ratio: float
    peak_memory_growth_ratio: float
    tail_limit: float
    memory_limit: float
    tail_within_limit: bool
    memory_within_limit: bool
    passed: bool
    violations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tail_latency_growth_ratio": round(self.tail_latency_growth_ratio, 6),
            "peak_memory_growth_ratio": round(self.peak_memory_growth_ratio, 6),
            "tail_latency_max_growth": self.tail_limit,
            "peak_memory_max_growth": self.memory_limit,
            "tail_within_limit": self.tail_within_limit,
            "memory_within_limit": self.memory_within_limit,
            "passed": self.passed,
            "violations": list(self.violations),
        }


def check_performance_gate(
    tail_latency_growth_ratio: float,
    peak_memory_growth_ratio: float,
    policy: QuoteGuardPolicy | None = None,
) -> PerfGateResult:
    """按“增幅上限一成”裁决；负值（变快/省内存）视为合规。"""
    policy = policy or QuoteGuardPolicy()
    tail_limit = float(policy.tail_latency_max_growth_ratio)
    mem_limit = float(policy.peak_memory_max_growth_ratio)
    tail_ok = tail_latency_growth_ratio <= tail_limit + 1e-12
    mem_ok = peak_memory_growth_ratio <= mem_limit + 1e-12
    violations: list[str] = []
    if not tail_ok:
        violations.append(
            f"tail_latency_growth={tail_latency_growth_ratio:.4f}>"
            f"{tail_limit:.2f} (p99 尾延迟增幅超过一成)"
        )
    if not mem_ok:
        violations.append(
            f"peak_memory_growth={peak_memory_growth_ratio:.4f}>"
            f"{mem_limit:.2f} (峰值内存增幅超过一成)"
        )
    return PerfGateResult(
        tail_latency_growth_ratio=float(tail_latency_growth_ratio),
        peak_memory_growth_ratio=float(peak_memory_growth_ratio),
        tail_limit=tail_limit,
        memory_limit=mem_limit,
        tail_within_limit=tail_ok,
        memory_within_limit=mem_ok,
        passed=tail_ok and mem_ok,
        violations=tuple(violations),
    )


# 命名别名：部分调用方按“评估性能护栏”语义引用
evaluate_performance_gate = check_performance_gate


class PerformanceGuard:
    """一成尾延迟/峰值内存增幅门限的面向对象封装。"""

    def __init__(self, policy: QuoteGuardPolicy | None = None) -> None:
        self.policy = policy or QuoteGuardPolicy()

    def check(
        self, tail_latency_growth_ratio: float, peak_memory_growth_ratio: float
    ) -> PerfGateResult:
        return check_performance_gate(
            tail_latency_growth_ratio, peak_memory_growth_ratio, self.policy
        )

    evaluate = check


def read_rss_bytes() -> int:
    """读取当前进程常驻内存（Linux /proc；回退 resource.ru_maxrss）。"""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except Exception:  # pragma: no cover - 非 Linux 兜底
        return 0


class _RssSampler:
    """后台高频采样臂内峰值 RSS（字节）。"""

    def __init__(self, interval_s: float = 0.002) -> None:
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak_bytes = 0
        self._lock = threading.Lock()

    def _loop(self) -> None:
        while not self._stop.is_set():
            rss = read_rss_bytes()
            with self._lock:
                if rss > self.peak_bytes:
                    self.peak_bytes = rss
            self._stop.wait(self.interval_s)

    def start(self) -> "_RssSampler":
        self._thread = threading.Thread(target=self._loop, name="rss-sampler", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> int:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        with self._lock:
            return self.peak_bytes


def _run_latency_arm(
    task: Callable[[int], Any],
    requests: int,
    concurrency: int,
    warmup: int,
) -> dict[str, float]:
    """运行一个并发测量臂，返回 p50/p99/max（毫秒，线程内计时）。"""
    for i in range(warmup):
        task(i)

    samples: list[float] = [0.0] * requests
    if concurrency <= 1:
        for i in range(requests):
            t0 = time.perf_counter()
            task(i)
            samples[i] = (time.perf_counter() - t0) * 1000.0
    else:
        lock = threading.Lock()

        def worker(index: int) -> None:
            t0 = time.perf_counter()
            task(index)
            dt = (time.perf_counter() - t0) * 1000.0
            with lock:
                samples[index] = dt

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            list(pool.map(worker, range(requests)))

    return {
        "p50_ms": percentile_linear(samples, 0.50),
        "p99_ms": percentile_linear(samples, 0.99),
        "max_ms": max(samples) if samples else 0.0,
    }


def _run_memory_arm(
    task: Callable[[int], Any], requests: int, concurrency: int, warmup: int
) -> int:
    """运行负载臂并返回臂内采样到的峰值 RSS（字节）。"""
    for i in range(warmup):
        task(i)
    sampler = _RssSampler().start()
    try:
        if concurrency <= 1:
            for i in range(requests):
                task(i)
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                for _ in pool.map(task, range(requests)):
                    pass
        return sampler.stop()
    finally:
        sampler.stop()


@dataclass(frozen=True)
class BenchmarkReport:
    """并发性能护栏压测报告。"""

    concurrency: int
    requests: int
    warmup: int
    repeats: int
    baseline_p99_ms: float
    guarded_p99_ms: float
    baseline_p50_ms: float
    guarded_p50_ms: float
    tail_latency_growth_ratio: float
    baseline_peak_memory_bytes: int
    guarded_peak_memory_bytes: int
    peak_memory_growth_ratio: float
    gate: PerfGateResult
    repeat_growths: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    scenario: str = "quote_guard_paired_peak_concurrency"

    @property
    def passed(self) -> bool:
        return self.gate.passed

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "methodology": "paired_baseline_vs_guarded_at_peak_concurrency",
            "concurrency": self.concurrency,
            "requests": self.requests,
            "warmup": self.warmup,
            "repeats": self.repeats,
            "baseline_p50_ms": round(self.baseline_p50_ms, 6),
            "guarded_p50_ms": round(self.guarded_p50_ms, 6),
            "baseline_p99_ms": round(self.baseline_p99_ms, 6),
            "guarded_p99_ms": round(self.guarded_p99_ms, 6),
            "tail_latency_growth_ratio": round(self.tail_latency_growth_ratio, 6),
            "baseline_peak_memory_bytes": self.baseline_peak_memory_bytes,
            "guarded_peak_memory_bytes": self.guarded_peak_memory_bytes,
            "peak_memory_growth_ratio": round(self.peak_memory_growth_ratio, 6),
            "gate": self.gate.to_dict(),
            "passed": self.gate.passed,
            "repeat_growths": [dict(item) for item in self.repeat_growths],
        }


def build_default_workloads(
    policy: QuoteGuardPolicy | None = None,
) -> tuple[Callable[[int], Any], Callable[[int], Any]]:
    """构造默认配对热路径：正交路由基线 vs 路由+整车报价护栏。"""
    from ..lane_traffic_hasher.service import LaneTrafficHasherService
    from ..mutex_slot_alloc.service import MutexSlotAllocatorService
    from ..ortho_layer_router.contracts import RouteRequest
    from ..ortho_layer_router.service import OrthoLayerRouterService
    from .service import QuoteGuardrailService
    from .contracts import QuoteGuardRequest

    policy = policy or QuoteGuardPolicy()
    router = OrthoLayerRouterService(LaneTrafficHasherService(), MutexSlotAllocatorService())
    topology = [
        {
            "layer_id": policy.pricing_layer_id,
            "domain_id": "dom_ftl_pricing",
            "salt": "ftl_quote_pricing_bench",
            "baseline_variant": "baseline_v0",
            "state": "ACTIVE",
            "version": 1,
            "experiments": [
                {"experiment_id": "exp_baseline_pricing", "variant": "baseline_v0", "weight": 0.5, "prerequisites": []},
                {"experiment_id": "exp_dynamic_surge_bid", "variant": "surge_bid_v2", "weight": 0.3, "prerequisites": []},
                {"experiment_id": "exp_backhaul_discount", "variant": "backhaul_disc_v1", "weight": 0.2, "prerequisites": []},
            ],
        }
    ]
    digest = "bench-routing-digest"
    router.compile_topology(topology, digest)
    guard = QuoteGuardrailService(policy=policy)

    lanes = ["SH-CD", "GZ-WH", "BJ-XA", "SZ-NJ", "CD-CQ", "HZ-ZZ"]
    variants = [
        ("baseline_v0", "exp_baseline_pricing"),
        ("surge_bid_v2", "exp_dynamic_surge_bid"),
        ("backhaul_disc_v1", "exp_backhaul_discount"),
    ]
    scenario_count = 4096
    route_requests = [
        RouteRequest(
            request_id=f"BENCH-R-{i}",
            driver_id=f"DRV-BENCH-{i % 512}",
            lane_id=lanes[i % len(lanes)],
            quote_amount=6000.0 + (i % 400) * 0.5,
        )
        for i in range(scenario_count)
    ]
    guard_requests = [
        QuoteGuardRequest(
            request_id=f"BENCH-Q-{i}",
            driver_id=f"DRV-BENCH-{i % 512}",
            lane_id=lanes[i % len(lanes)],
            quote_amount=route_requests[i].quote_amount,
            baseline_price=float(policy.lane_baseline_prices.get(lanes[i % len(lanes)], 6000.0)),
            variant=variants[i % len(variants)][0],
            experiment_id=variants[i % len(variants)][1],
        )
        for i in range(scenario_count)
    ]

    def baseline_task(index: int) -> Any:
        j = index % scenario_count
        return router.route(route_requests[j], topology, digest)

    def guarded_task(index: int) -> Any:
        j = index % scenario_count
        ticket = router.route(route_requests[j], topology, digest)
        return guard.resolve_quote(guard_requests[j], ticket=ticket)

    return baseline_task, guarded_task


def run_performance_guard_benchmark(
    task: Callable[[int], Any] | None = None,
    policy: QuoteGuardPolicy | None = None,
    *,
    concurrency: int | None = None,
    requests: int | None = None,
    warmup: int | None = None,
    repeats: int | None = None,
    baseline_task: Callable[[int], Any] | None = None,
    guarded_task: Callable[[int], Any] | None = None,
    scenario: str = "quote_guard_paired_peak_concurrency",
) -> BenchmarkReport:
    """运行高峰并发性能护栏基准并按一成上限裁决。

    若未显式提供配对任务，则使用 :func:`build_default_workloads` 构造的
    “路由基线 vs 路由+报价护栏”真实热路径。
    """
    policy = policy or QuoteGuardPolicy()
    concurrency = int(concurrency or policy.bench_concurrency)
    requests = int(requests or policy.bench_requests)
    warmup = int(warmup if warmup is not None else policy.bench_warmup)
    repeats = int(repeats if repeats is not None else policy.bench_repeats)
    concurrency = max(2, concurrency)
    requests = max(32, requests)
    warmup = max(0, min(warmup, requests // 4))
    repeats = max(1, repeats)

    if baseline_task is None or guarded_task is None:
        default_base, default_guarded = build_default_workloads(policy)
        baseline_task = baseline_task or (task or default_base)
        guarded_task = guarded_task or default_guarded

    gc_was_enabled = gc.isenabled()
    gc.disable()
    tail_growths: list[float] = []
    mem_growths: list[float] = []
    repeat_details: list[dict[str, Any]] = []
    base_p99s: list[float] = []
    guard_p99s: list[float] = []
    base_p50s: list[float] = []
    guard_p50s: list[float] = []
    base_mems: list[int] = []
    guard_mems: list[int] = []

    try:
        for _ in range(repeats):
            base_lat = _run_latency_arm(baseline_task, requests, concurrency, warmup)
            base_mem = _run_memory_arm(baseline_task, requests, concurrency, warmup)
            guard_lat = _run_latency_arm(guarded_task, requests, concurrency, warmup)
            guard_mem = _run_memory_arm(guarded_task, requests, concurrency, warmup)

            tail_growth = (
                guard_lat["p99_ms"] / base_lat["p99_ms"] - 1.0
                if base_lat["p99_ms"] > 1e-12
                else 0.0
            )
            mem_growth = (guard_mem / base_mem - 1.0) if base_mem > 0 else 0.0
            tail_growth = max(-1.0, tail_growth)
            mem_growth = max(-1.0, mem_growth)

            tail_growths.append(tail_growth)
            mem_growths.append(mem_growth)
            base_p99s.append(base_lat["p99_ms"])
            guard_p99s.append(guard_lat["p99_ms"])
            base_p50s.append(base_lat["p50_ms"])
            guard_p50s.append(guard_lat["p50_ms"])
            base_mems.append(base_mem)
            guard_mems.append(guard_mem)
            repeat_details.append(
                {
                    "tail_latency_growth_ratio": round(tail_growth, 6),
                    "peak_memory_growth_ratio": round(mem_growth, 6),
                    "baseline_p99_ms": round(base_lat["p99_ms"], 6),
                    "guarded_p99_ms": round(guard_lat["p99_ms"], 6),
                    "baseline_peak_memory_bytes": base_mem,
                    "guarded_peak_memory_bytes": guard_mem,
                }
            )
    finally:
        if gc_was_enabled:
            gc.enable()
        gc.collect()

    tail_growth_median = _median(tail_growths)
    mem_growth_median = _median(mem_growths)
    gate = check_performance_gate(tail_growth_median, mem_growth_median, policy)

    return BenchmarkReport(
        concurrency=concurrency,
        requests=requests,
        warmup=warmup,
        repeats=repeats,
        baseline_p99_ms=_median(base_p99s),
        guarded_p99_ms=_median(guard_p99s),
        baseline_p50_ms=_median(base_p50s),
        guarded_p50_ms=_median(guard_p50s),
        tail_latency_growth_ratio=tail_growth_median,
        baseline_peak_memory_bytes=max(base_mems),
        guarded_peak_memory_bytes=max(guard_mems),
        peak_memory_growth_ratio=mem_growth_median,
        gate=gate,
        repeat_growths=tuple(repeat_details),
        scenario=scenario,
    )


def _median(values: Sequence[float]) -> float:
    return float(sorted(values)[len(values) // 2]) if values else 0.0


# 压测入口命名别名
run_benchmark = run_performance_guard_benchmark


def worker_main(argv: list[str] | None = None) -> int:
    """``python -m ...benchmark --worker`` 子进程入口（预留隔离压测）。"""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="quote guard benchmark worker")
    parser.add_argument("--arm", choices=["baseline", "guarded"], required=True)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--warmup", type=int, default=200)
    args = parser.parse_args(argv)

    policy = QuoteGuardPolicy()
    baseline_task, guarded_task = build_default_workloads(policy)
    task = baseline_task if args.arm == "baseline" else guarded_task
    lat = _run_latency_arm(task, args.requests, args.concurrency, args.warmup)
    mem = _run_memory_arm(task, args.requests, args.concurrency, args.warmup)
    print(
        json.dumps(
            {
                "arm": args.arm,
                "p50_ms": lat["p50_ms"],
                "p99_ms": lat["p99_ms"],
                "max_ms": lat["max_ms"],
                "peak_rss_bytes": mem,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(worker_main())

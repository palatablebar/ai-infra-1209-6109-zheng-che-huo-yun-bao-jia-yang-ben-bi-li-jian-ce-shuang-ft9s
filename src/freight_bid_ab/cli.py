"""freight_bid_ab 命令行工具：提供 demo、degraded、分流、护栏评估与熔断操作。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .breaker_state_ctl.contracts import RecoverCommand, TripCommand
from .core.ab_wal_store import FreightABError, load_json_file
from .noshow_guardrail.contracts import ExposureOutcome, PrePeriodRecord, TemporalLeakageError
from .ortho_layer_router.contracts import CyclicDependencyError, LayerTopology, RouteRequest
from .quote_guardrail.benchmark import run_performance_guard_benchmark
from .quote_guardrail.contracts import QuoteGuardPolicy
from .server import FreightBidABApp, create_app


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _synthesize_arm_samples(
    prefix: str,
    exposures: int,
    deals: int,
    noshows: int,
    base_price: float,
    experiment_start_ts: int,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for idx in range(exposures):
        accepted = 1 if idx < deals else 0
        noshow = 1 if idx < noshows else 0
        samples.append(
            {
                "driver_id": f"{prefix}-{idx:04d}",
                "exposed": 1,
                "accepted": accepted,
                "noshow": noshow,
                "quote_price": base_price + (idx % 7) * 0.001,
                "pre_covariate": 0.025 + (idx % 5) * 0.006,
                "recorded_ts": experiment_start_ts + 600 + idx * 15,
            }
        )
    return samples


def run_demo_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """执行端到端正常业务流程演示：正交分流 -> 爽约飙升检测 -> 乐观锁熔断 -> 回切验证 -> 恢复。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="freight_bid_ab_demo_"))
    resolved_db = Path(db_path) if db_path else tmp_dir / "demo.sqlite3"
    app = create_app(db_path=resolved_db)

    sample_file = _repo_root() / "sample_data" / "freight_exposures.json"
    sample_data = load_json_file(sample_file)
    start_ts = int(sample_data["experiment_start_ts"])

    initial_digest = app.store.get_routing_digest()
    first_req = sample_data["sample_requests"][0]
    _, ticket_before = app.dispatch("POST", "/api/ab/route", first_req)

    ctrl_seed = sample_data["control_summary_seed"]
    trt_seed = sample_data["treatment_spike_seed"]
    ctrl_samples = _synthesize_arm_samples(
        "CTRL",
        ctrl_seed["exposures"],
        ctrl_seed["deals"],
        ctrl_seed["noshows"],
        ctrl_seed["base_quote_price"],
        start_ts,
    )
    trt_samples = _synthesize_arm_samples(
        "TRT",
        trt_seed["exposures"],
        trt_seed["deals"],
        trt_seed["noshows"],
        trt_seed["base_quote_price"],
        start_ts,
    )

    _, guardrail_resp = app.dispatch(
        "POST",
        "/api/ab/guardrail",
        {
            "layer_id": sample_data["layer_id"],
            "experiment_id": sample_data["experiment_id"],
            "experiment_start_ts": start_ts,
            "pre_history": sample_data["pre_history"],
            "control_samples": ctrl_samples,
            "treatment_samples": trt_samples,
            "expected_ratios": {
                "exp_baseline_pricing": 0.50,
                "exp_dynamic_surge_bid": 0.30,
                "exp_backhaul_discount": 0.20,
            },
            "observed_counts": {
                "exp_baseline_pricing": 502,
                "exp_dynamic_surge_bid": 298,
                "exp_backhaul_discount": 200,
            },
            "auto_trip": True,
            "actor": "cli_demo",
        },
    )

    tripped_digest = app.store.get_routing_digest()
    _, ticket_after_trip = app.dispatch(
        "POST",
        "/api/ab/route",
        {**first_req, "request_id": f"{first_req['request_id']}-AFTER-TRIP"},
    )

    layer_after_trip = app.store.get_layer(sample_data["layer_id"])
    _, recover_resp = app.dispatch(
        "POST",
        "/api/breaker/recover",
        {
            "layer_id": sample_data["layer_id"],
            "expected_version": layer_after_trip["version"],
            "reason": "pricing_model_patched_and_verified",
            "actor": "cli_demo",
        },
    )

    export_file = app.journal.export_snapshot(tmp_dir / "demo_journal_snapshot.json")

    # ------------------------------------------------------------------
    # 整车报价护栏演练：新线首单适用价、单车天价车道隔离、多车队持续放空回切、
    # 无成交爽约率 UNKNOWN、成交零爽约仍评估、证据不足由护栏裁决续试。
    # ------------------------------------------------------------------
    q_new_base = app.quote_guard.resolve_quote(
        {
            "request_id": "DEMO-Q-NEW-BASE",
            "driver_id": "DRV-DEMO-N1",
            "lane_id": "LANE-NEW-01",
            "quote_amount": 5600.0,
            "variant": "baseline_v0",
            "experiment_id": "exp_baseline_pricing",
            "is_new_lane": True,
        }
    )
    q_new_trial = app.quote_guard.resolve_quote(
        {
            "request_id": "DEMO-Q-NEW-TRIAL",
            "driver_id": "DRV-DEMO-N2",
            "lane_id": "LANE-NEW-01",
            "quote_amount": 5600.0,
            "variant": "surge_bid_v2",
            "experiment_id": "exp_dynamic_surge_bid",
            "is_new_lane": True,
        }
    )
    q_sky = app.quote_guard.resolve_quote(
        {
            "request_id": "DEMO-Q-SKY",
            "driver_id": "DRV-DEMO-SKY",
            "lane_id": "SH-CD",
            "quote_amount": 100000.0,
            "variant": "baseline_v0",
        }
    )
    q_other_lane = app.quote_guard.resolve_quote(
        {
            "request_id": "DEMO-Q-OTHER",
            "driver_id": "DRV-DEMO-O",
            "lane_id": "GZ-WH",
            "quote_amount": 4920.0,
            "variant": "baseline_v0",
        }
    )
    deadhead_observations = [
        {"event_id": f"DEMO-DH-A-{i}", "fleet_id": "FLEET-HUAYUN", "driver_id": f"DRV-HY-{i}",
         "ts": 1765000100 + i * 100, "empty_run": True, "deadhead_compensation": 420.0}
        for i in range(3)
    ] + [
        {"event_id": f"DEMO-DH-B-{i}", "fleet_id": "FLEET-ZHONGTIE", "driver_id": f"DRV-ZT-{i}",
         "ts": 1765000150 + i * 100, "empty_run": True, "deadhead_compensation": 380.0}
        for i in range(2)
    ] + [
        {"event_id": "DEMO-DH-C-0", "fleet_id": "FLEET-SHUNFENG", "driver_id": "DRV-SF-1",
         "ts": 1765000400, "empty_run": True, "deadhead_compensation": 300.0}
    ]
    lane_rollback = app.quote_guard.evaluate_lane(
        "LANE-DEADHEAD",
        observations=deadhead_observations,
        routing_digest=app.store.get_routing_digest(),
        actor="cli_demo_quote_guard",
    )
    q_after_rollback = app.quote_guard.resolve_quote(
        {
            "request_id": "DEMO-Q-AFTER-RB",
            "driver_id": "DRV-DEMO-DH",
            "lane_id": "LANE-DEADHEAD",
            "quote_amount": 7777.0,
            "variant": "surge_bid_v2",
            "experiment_id": "exp_dynamic_surge_bid",
        }
    )
    unknown_rate = app.quote_guard.evaluate_lane(
        "LANE-DEMO-NO-DEALS",
        observations=[
            {"event_id": "DEMO-ND-1", "fleet_id": "FLEET-NEW", "driver_id": "DRV-ND-1",
             "ts": 1765000600, "empty_run": False, "accepted": 0, "noshow": 0}
        ],
        auto_rollback=False,
    )
    app.quote_guard.record_deal_summary("LANE-DEMO-ZERO-NOSHOW", exposures=42, deals=38, noshows=0)
    zero_noshow = app.quote_guard.evaluate_lane(
        "LANE-DEMO-ZERO-NOSHOW", auto_rollback=False
    )
    portfolio = app.quote_guard.decide_portfolio(
        [
            {"lane_id": "LANE-DEMO-HEALTHY", "deal_summary": {"exposures": 60, "deals": 48, "noshows": 2}},
            {"lane_id": "LANE-DEMO-INSUFFICIENT",
             "observations": [{"fleet_id": "FLEET-TRIAL", "empty_run": False, "accepted": 1}]},
            {"lane_id": "LANE-DEMO-PORT-BAD", "observations": deadhead_observations},
        ],
        routing_digest=app.store.get_routing_digest(),
        actor="cli_demo_portfolio",
    )
    lane_guard_demo = {
        "new_lane_baseline_price": q_new_base.to_dict(),
        "new_lane_trial_price": q_new_trial.to_dict(),
        "sky_price_isolated": q_sky.to_dict(),
        "other_lane_unaffected": q_other_lane.to_dict(),
        "multi_fleet_empty_rollback": lane_rollback.to_dict(),
        "quote_after_lane_rollback": q_after_rollback.to_dict(),
        "no_deal_noshow_unknown": unknown_rate.to_dict(),
        "zero_noshow_still_evaluated": zero_noshow.to_dict(),
        "portfolio": portfolio.to_dict(),
        "lane_vouchers": app.quote_guard.list_lane_vouchers(limit=10),
    }

    return {
        "mode": "demo",
        "initial_digest": initial_digest,
        "tripped_digest": tripped_digest,
        "recovered_digest": app.store.get_routing_digest(),
        "ticket_before_trip": ticket_before,
        "guardrail_auto_trip": guardrail_resp,
        "ticket_after_trip": ticket_after_trip,
        "recover_result": recover_resp,
        "exported_journal_path": str(export_file),
        "lane_guard_demo": lane_guard_demo,
    }


def run_degraded_scenario() -> dict[str, Any]:
    """演练只读阻塞回退、依赖环路拦截、极端 SRM 对数似然、空正样本护栏与时间泄露拦截。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="freight_bid_ab_degraded_"))
    blocker_file = tmp_dir / "readonly_blocker"
    blocker_file.write_text("occupied_by_regular_file", encoding="utf-8")
    blocked_db_path = blocker_file / "state.sqlite3"

    app = create_app(db_path=blocked_db_path)
    dirty = load_json_file(_repo_root() / "sample_data" / "dirty_srm_metrics.json")
    layers_doc = load_json_file(_repo_root() / "sample_data" / "experiment_layers.json")

    cycle_error: dict[str, Any] = {}
    cyclic_layer = LayerTopology.from_dict(
        {
            "layer_id": "layer_cyclic_test",
            "domain_id": "dom_cyclic",
            "salt": "salt_cyclic",
            "baseline_variant": "base",
            "state": "ACTIVE",
            "version": 1,
            "experiments": [
                {
                    "experiment_id": item["experiment_id"],
                    "variant": f"var_{idx}",
                    "weight": 1.0,
                    "prerequisites": item["prerequisites"],
                }
                for idx, item in enumerate(layers_doc["cyclic_invalid_example"])
            ],
        }
    )
    try:
        app.router.compile_topology([cyclic_layer], routing_digest="cyclic_check")
    except CyclicDependencyError as exc:
        cycle_error = exc.to_payload()

    srm_extreme = app.srm.detect(
        layer_id="layer_quote_pricing",
        expected_ratios=dirty["expected_ratios"],
        observed_counts=dirty["observed_counts_severe_srm"],
        override_log_likelihoods=dirty["extreme_log_likelihoods"],
    )

    exposures_doc = load_json_file(_repo_root() / "sample_data" / "freight_exposures.json")
    start_ts = int(exposures_doc["experiment_start_ts"])
    empty_arm_eval = app.guardrail.evaluate(
        layer_id="layer_quote_pricing",
        experiment_id="exp_dynamic_surge_bid",
        experiment_start_ts=start_ts,
        pre_history=exposures_doc["pre_history"],
        control_samples=[],
        treatment_samples=dirty["zero_positive_treatment_arm"],
    )

    leakage_error: dict[str, Any] = {}
    try:
        app.guardrail.fit_cuped(
            pre_history=exposures_doc["pre_history"] + [dirty["leaked_post_covariate_record"]],
            experiment_start_ts=start_ts,
            strict_temporal_guard=True,
        )
    except TemporalLeakageError as exc:
        leakage_error = exc.to_payload()

    return {
        "mode": "degraded",
        "degraded_storage": app.store.degraded_storage,
        "fallback_reason": app.store.fallback_reason,
        "active_storage_path": str(app.store.active_path),
        "cycle_detection": cycle_error,
        "extreme_srm": srm_extreme.to_dict(),
        "empty_positive_guardrail": empty_arm_eval.to_dict(),
        "temporal_leakage_guard": leakage_error,
    }


def _quote_guard_policy() -> QuoteGuardPolicy:
    policy_file = _repo_root() / "configs" / "ab_guardrail_policy.json"
    data = load_json_file(policy_file) if policy_file.is_file() else {}
    return QuoteGuardPolicy.from_dict(data.get("quote_guardrail", {}))


def run_bench_command(args: argparse.Namespace) -> dict[str, Any]:
    """高峰并发性能护栏基准：p99 尾延迟与峰值内存增幅一成上限裁决。"""
    report = run_performance_guard_benchmark(
        policy=_quote_guard_policy(),
        concurrency=args.concurrency,
        requests=args.requests,
        warmup=args.warmup,
        repeats=args.repeats,
    )
    return report.to_dict()


def run_fuzz_command(seed: int, cases: int) -> dict[str, Any]:
    """对抗性模糊演练：随机报价/放空事件注入护栏，断言不崩溃且核心不变量成立。"""
    import random

    from .quote_guardrail import QuoteGuardrailService

    rng = random.Random(seed)
    svc = QuoteGuardrailService(policy=_quote_guard_policy())
    lanes = ["SH-CD", "GZ-WH", "BJ-XA", "SZ-NJ", "LANE-FUZZ"]
    fleet_pool = ["F-A", "F-B", "F-C", "F-D"]
    crashes: list[dict[str, Any]] = []
    quote_count = 0
    lane_count = 0
    rollback_count = 0

    for idx in range(cases):
        lane = rng.choice(lanes)
        try:
            candidate = rng.choice(
                [
                    rng.uniform(1500, 7000),
                    rng.uniform(20000, 120000),  # 随机单车天价
                    0.0,  # 非法值应被契约拒绝
                ]
            )
            variant = rng.choice(["baseline_v0", "surge_bid_v2", "backhaul_disc_v1", ""])
            if candidate <= 0:
                try:
                    svc.resolve_quote(
                        {
                            "request_id": f"FUZZ-Q-{idx}",
                            "driver_id": f"DRV-FZ-{rng.randint(0, 9999)}",
                            "lane_id": lane,
                            "quote_amount": candidate if candidate > 0 else 1.0,
                        }
                    )
                except FreightABError:
                    pass
            else:
                decision = svc.resolve_quote(
                    {
                        "request_id": f"FUZZ-Q-{idx}",
                        "driver_id": f"DRV-FZ-{rng.randint(0, 9999)}",
                        "lane_id": lane,
                        "quote_amount": candidate,
                        "variant": variant,
                        "fleet_id": rng.choice(fleet_pool),
                    }
                )
                assert decision.final_quote_price > 0
                assert decision.price_source in {"BASELINE_PRICE", "TRIAL_PRICE"}
                quote_count += 1

            observations = []
            for _ in range(rng.randint(0, 8)):
                observations.append(
                    {
                        "lane_id": lane,
                        "fleet_id": rng.choice(fleet_pool),
                        "driver_id": f"DRV-FZ-E{rng.randint(0, 999)}",
                        "ts": 1765000000 + idx * 100 + rng.randint(0, 50),
                        "event_id": f"FUZZ-E-{idx}-{len(observations)}",
                        "empty_run": rng.choice([True, True, False]),
                        "deadhead_compensation": rng.uniform(0, 800),
                        "accepted": rng.randint(0, 2),
                        "noshow": rng.randint(0, 2),
                    }
                )
            verdict = svc.evaluate_lane(
                lane, observations=observations, auto_rollback=True,
                routing_digest="fuzz-digest",
            )
            assert verdict.noshow_rate_status in {"UNKNOWN", "KNOWN"}
            if verdict.noshow_rate is not None:
                assert 0.0 <= verdict.noshow_rate <= 1.0
            lane_count += 1
            if verdict.should_rollback:
                rollback_count += 1
                assert verdict.voucher_id
                voucher = svc.list_lane_vouchers(limit=1)[0]
                assert voucher["evidence"]["schema"].startswith("lane_quote_guard_evidence")
        except Exception as exc:  # noqa: BLE001 - fuzz 目标是捕获任何崩溃
            crashes.append({"case": idx, "lane": lane, "error": f"{type(exc).__name__}: {exc}"})

    return {
        "mode": "fuzz",
        "seed": seed,
        "cases": cases,
        "quote_decisions": quote_count,
        "lane_evaluations": lane_count,
        "rollbacks": rollback_count,
        "crash_count": len(crashes),
        "crashes": crashes[:10],
        "passed": len(crashes) == 0,
    }


def run_fault_replay_command(input_path: str, db_path: str | None = None) -> dict[str, Any]:
    """重放对抗场景 JSON（报价请求 + 车道事件步骤），逐步经 HTTP dispatch 验证裁决与凭证。"""
    scenario = load_json_file(input_path)
    app = create_app(db_path=db_path or Path(tempfile.mkdtemp(prefix="freight_bid_ab_replay_")) / "replay.sqlite3")
    steps = scenario.get("steps")
    if not isinstance(steps, list):
        # 兼容场景文件：由 quote_requests / lane_evaluations 组装
        steps = []
        for req in scenario.get("quote_requests", []):
            steps.append({"endpoint": "/api/quote/resolve", "payload": req})
        for ev in scenario.get("lane_evaluations", []):
            steps.append({"endpoint": "/api/lane/evaluate", "payload": ev})

    replay_steps: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        endpoint = str(step.get("endpoint", "/api/quote/resolve"))
        payload = dict(step.get("payload", {}))
        method = str(step.get("method", "POST")).upper()
        status, body = app.dispatch(method, endpoint, payload)
        record = {"index": idx, "endpoint": endpoint, "status": status}
        if endpoint.endswith("/quote/resolve") and status == 200:
            record["final_quote_price"] = body.get("final_quote_price")
            record["price_source"] = body.get("price_source")
            record["lane_mode"] = body.get("lane_mode")
        elif endpoint.endswith("/lane/evaluate") and status == 200:
            verdict = body.get("lane_verdict", {})
            record["decision"] = verdict.get("decision")
            record["voucher_id"] = verdict.get("voucher_id")
            record["noshow_rate_status"] = verdict.get("noshow_rate_status")
        else:
            record["error_code"] = body.get("error_code")
        replay_steps.append(record)
        if status >= 500 or (status >= 400 and step.get("expect_status", 200) == 200):
            failures.append(record)

    vouchers = app.quote_guard.list_lane_vouchers(limit=100)
    return {
        "mode": "fault-replay",
        "scenario": scenario.get("scenario", Path(input_path).name),
        "step_count": len(steps),
        "steps": replay_steps,
        "lane_voucher_count": len(vouchers),
        "lane_vouchers": [
            {"voucher_id": v["voucher_id"], "lane_id": v["lane_id"], "rule": v.get("rule")}
            for v in vouchers
        ],
        "failure_count": len(failures),
        "failures": failures,
        "passed": len(failures) == 0,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freight-bid-ab",
        description="整车货运报价推荐正交实验分流与爽约飙升熔断 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行完整端到端演示（分流、护栏熔断、恢复）")
    p_demo.add_argument("--db", default=None, help="可选 SQLite 状态库路径")

    sub.add_parser("degraded", help="运行只读降级、依赖环检测、极端 SRM 与空样本演练")

    p_route = sub.add_parser("route-request", help="执行单条干线货运报价推荐请求正交分流")
    p_route.add_argument("--request-id", default="REQ-CLI-001")
    p_route.add_argument("--driver", required=True, help="司机 ID")
    p_route.add_argument("--lane", required=True, help="干线 OD（如 SH-CD）")
    p_route.add_argument("--quote", type=float, required=True, help="基准报价（元）")
    p_route.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_guard = sub.add_parser("evaluate-guardrail", help="读取 JSON 输入文件评估爽约率护栏与 SRM")
    p_guard.add_argument("--input", required=True, help="包含评估参数的 JSON 文件路径")
    p_guard.add_argument("--auto-trip", action="store_true", help="命中条件时自动执行熔断")
    p_guard.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_trip = sub.add_parser("trip-breaker", help="手动按乐观锁版本号触发实验层熔断")
    p_trip.add_argument("--layer", required=True)
    p_trip.add_argument("--expected-version", type=int, required=True)
    p_trip.add_argument("--reason", required=True)
    p_trip.add_argument("--actor", default="cli_operator")
    p_trip.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_recover = sub.add_parser("recover-breaker", help="手动按乐观锁版本号恢复已熔断实验层")
    p_recover.add_argument("--layer", required=True)
    p_recover.add_argument("--expected-version", type=int, required=True)
    p_recover.add_argument("--reason", required=True)
    p_recover.add_argument("--actor", default="cli_operator")
    p_recover.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_quote = sub.add_parser("quote-guard", help="读取 JSON 输入执行整车报价护栏裁决（新线试验价/基准价、天价隔离）")
    p_quote.add_argument("--input", required=True, help="包含 QuoteGuardRequest 字段的 JSON 文件")
    p_quote.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_lane = sub.add_parser("lane-guard", help="读取 JSON 输入评估车道护栏（多车队持续放空回切、未知爽约率）")
    p_lane.add_argument("--input", required=True, help="包含 lane_id 与 observations 的 JSON 文件")
    p_lane.add_argument("--no-auto-rollback", action="store_true", help="只评估不生成回切凭证")
    p_lane.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_portfolio = sub.add_parser("lane-portfolio", help="读取 JSON 输入对一批新线做续试/回切组合裁决")
    p_portfolio.add_argument("--input", required=True, help="包含 lanes 列表的 JSON 文件")
    p_portfolio.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_bench = sub.add_parser("bench", help="高峰并发压测：p99 尾延迟与峰值内存增幅一成上限护栏")
    p_bench.add_argument("--concurrency", type=int, default=None)
    p_bench.add_argument("--requests", type=int, default=None)
    p_bench.add_argument("--warmup", type=int, default=None)
    p_bench.add_argument("--repeats", type=int, default=None)
    p_bench.add_argument("--strict", action="store_true", help="性能门限越线时以退出码 1 失败")

    p_fuzz = sub.add_parser("fuzz", help="确定性随机对抗演练报价护栏不变量")
    p_fuzz.add_argument("--seed", type=int, default=20261209)
    p_fuzz.add_argument("--cases", type=int, default=300)

    p_replay = sub.add_parser("fault-replay", help="重放故障/对抗场景 JSON 并核验裁决与回切凭证")
    p_replay.add_argument("--input", required=True)
    p_replay.add_argument("--db", default=None)

    p_run = sub.add_parser("run", help="启动纯标准库 HTTP 诊断与控制服务")
    p_run.add_argument("--host", default="0.0.0.0")
    p_run.add_argument("--port", type=int, default=8000)
    p_run.add_argument("--db", default=None)
    p_run.add_argument("--policy", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            output = run_demo_scenario(db_path=args.db)
        elif args.command == "degraded":
            output = run_degraded_scenario()
        elif args.command == "route-request":
            app = create_app(db_path=args.db)
            _, output = app.dispatch(
                "POST",
                "/api/ab/route",
                {
                    "request_id": args.request_id,
                    "driver_id": args.driver,
                    "lane_id": args.lane,
                    "quote_amount": args.quote,
                },
            )
        elif args.command == "evaluate-guardrail":
            app = create_app(db_path=args.db)
            payload = load_json_file(args.input)
            if args.auto_trip:
                payload["auto_trip"] = True
            _, output = app.dispatch("POST", "/api/ab/guardrail", payload)
        elif args.command == "trip-breaker":
            app = create_app(db_path=args.db)
            voucher, broadcast = app.breaker.trip_layer(
                TripCommand(
                    layer_id=args.layer,
                    expected_version=args.expected_version,
                    reason=args.reason,
                    actor=args.actor,
                )
            )
            output = {"voucher": voucher.to_dict(), "invalidation": broadcast.to_dict()}
        elif args.command == "recover-breaker":
            app = create_app(db_path=args.db)
            voucher, broadcast = app.breaker.recover_layer(
                RecoverCommand(
                    layer_id=args.layer,
                    expected_version=args.expected_version,
                    reason=args.reason,
                    actor=args.actor,
                )
            )
            output = {"voucher": voucher.to_dict(), "invalidation": broadcast.to_dict()}
        elif args.command == "quote-guard":
            app = create_app(db_path=args.db)
            payload = load_json_file(args.input)
            _, output = app.dispatch("POST", "/api/quote/resolve", payload)
        elif args.command == "lane-guard":
            app = create_app(db_path=args.db)
            payload = load_json_file(args.input)
            if args.no_auto_rollback:
                payload["auto_rollback"] = False
            _, output = app.dispatch("POST", "/api/lane/evaluate", payload)
        elif args.command == "lane-portfolio":
            app = create_app(db_path=args.db)
            payload = load_json_file(args.input)
            _, output = app.dispatch("POST", "/api/lane/portfolio", payload)
        elif args.command == "bench":
            output = run_bench_command(args)
            if args.strict and not output["passed"]:
                print(json.dumps(output, ensure_ascii=False, indent=2))
                return 1
        elif args.command == "fuzz":
            output = run_fuzz_command(seed=args.seed, cases=args.cases)
            if not output["passed"]:
                print(json.dumps(output, ensure_ascii=False, indent=2), file=sys.stderr)
                return 1
        elif args.command == "fault-replay":
            output = run_fault_replay_command(args.input, db_path=args.db)
            if not output["passed"]:
                print(json.dumps(output, ensure_ascii=False, indent=2), file=sys.stderr)
                return 1
        elif args.command == "run":
            from .server import main as server_main

            return server_main(
                [
                    "--host",
                    args.host,
                    "--port",
                    str(args.port),
                    *(["--db", args.db] if args.db else []),
                    *(["--policy", args.policy] if args.policy else []),
                ]
            )
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except FreightABError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

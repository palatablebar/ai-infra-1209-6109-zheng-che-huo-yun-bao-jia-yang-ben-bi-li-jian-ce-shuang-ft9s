"""整车报价护栏（quote_guardrail）验收测试。

覆盖任务六条裁决要求：

1. 新线首单拿到适用的试验价或基准价（报价按正交裁决走，绑定 ticket/digest）；
2. 无成交爽约率显式 UNKNOWN，成交后零爽约仍以 KNOWN=0 + Wilson 上界评估；
3. 单车天价按车道隔离不波及其他干线；多支车队持续放空的车道强制回切并留证；
4. 高峰并发尾延迟/峰值内存增幅一成门限（纯裁决函数 + 压测报告结构）；
5. 证据不足时由护栏裁决哪些新线继续（续试 / 回切 / 止损）；
6. 回切凭证内嵌可查清依据的证据快照，并进入统一审计台账与 CLI 回放。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freight_bid_ab.core.ab_wal_store import load_json_file
from freight_bid_ab.cli import main as cli_main
from freight_bid_ab.noshow_guardrail.service import NoshowGuardrailService
from freight_bid_ab.quote_guardrail.benchmark import (
    check_performance_gate,
    run_performance_guard_benchmark,
)
from freight_bid_ab.quote_guardrail.contracts import (
    DECISION_CONTINUE_INSUFFICIENT,
    DECISION_CONTINUE_TRIAL,
    DECISION_ROLLBACK_BASELINE,
    DECISION_STOP_COST_CAP,
    NOSHOW_KNOWN,
    NOSHOW_UNKNOWN,
    PRICE_SOURCE_BASELINE,
    PRICE_SOURCE_TRIAL,
    QuoteGuardPolicy,
)
from freight_bid_ab.quote_guardrail.service import QuoteGuardrailService
from freight_bid_ab.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY = QuoteGuardPolicy.from_dict(
    load_json_file(REPO_ROOT / "configs" / "ab_guardrail_policy.json")["quote_guardrail"]
)
POL = POLICY  # 测试内简写别名


def _expected_rule_price(policy: QuoteGuardPolicy, reference: float, variant: str) -> float:
    """按策略中的试验价规则计算某变体相对基准的适用价。"""
    rule = policy.trial_price_rules.get(variant, {"kind": "baseline"})
    kind = rule.get("kind", "baseline")
    if kind == "multiplier":
        return reference * float(rule["value"])
    if kind == "discount":
        return reference * (1.0 - float(rule["value"]))
    return reference


def _sky_events(lane: str = "LANE-DEADHEAD") -> list[dict]:
    return [
        {"event_id": f"A-{i}", "lane_id": lane, "fleet_id": "FLEET-A", "driver_id": f"DA-{i}",
         "ts": 1765000100 + i * 100, "empty_run": True, "deadhead_compensation": 420.0}
        for i in range(3)
    ] + [
        {"event_id": f"B-{i}", "lane_id": lane, "fleet_id": "FLEET-B", "driver_id": f"DB-{i}",
         "ts": 1765000150 + i * 100, "empty_run": True, "deadhead_compensation": 380.0}
        for i in range(2)
    ] + [
        {"event_id": "C-0", "lane_id": lane, "fleet_id": "FLEET-C", "driver_id": "DC-0",
         "ts": 1765000400, "empty_run": True, "deadhead_compensation": 300.0}
    ]


class TestNewLaneFirstOrderApplicablePrice(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = QuoteGuardrailService(policy=POLICY)

    def test_new_lane_first_order_baseline_variant_gets_baseline_price(self) -> None:
        decision = self.svc.resolve_quote(
            {
                "request_id": "Q-NB-1", "driver_id": "DRV-1", "lane_id": "LANE-NEW-01",
                "quote_amount": 5600.0, "variant": "baseline_v0",
                "experiment_id": "exp_baseline_pricing",
            }
        )
        self.assertTrue(decision.is_new_lane)
        self.assertEqual(decision.price_source, PRICE_SOURCE_BASELINE)
        self.assertEqual(decision.final_quote_price, 5600.0)
        self.assertIsNone(decision.lane_rollback_voucher_id)
        self.assertTrue(any("new_lane_first_order" in a for a in decision.guard_actions))

    def test_new_lane_first_order_trial_variant_gets_deterministic_trial_price(self) -> None:
        surge = self.svc.resolve_quote(
            {
                "request_id": "Q-NT-1", "driver_id": "DRV-2", "lane_id": "LANE-NEW-01",
                "quote_amount": 5600.0, "variant": "surge_bid_v2",
                "experiment_id": "exp_dynamic_surge_bid",
            }
        )
        self.assertEqual(surge.price_source, PRICE_SOURCE_TRIAL)
        self.assertAlmostEqual(surge.final_quote_price, 5600.0 * 1.08, places=6)
        self.assertEqual(surge.price_rule_id, "trial_surge_plus_8pct")

        backhaul = self.svc.resolve_quote(
            {
                "request_id": "Q-NT-2", "driver_id": "DRV-3", "lane_id": "LANE-NEW-01",
                "quote_amount": 5600.0, "variant": "backhaul_disc_v1",
                "experiment_id": "exp_backhaul_discount",
            }
        )
        self.assertEqual(backhaul.price_source, PRICE_SOURCE_TRIAL)
        self.assertAlmostEqual(backhaul.final_quote_price, 5600.0 * 0.92, places=6)

    def test_ticket_adjudication_is_authoritative_and_bound_to_digest(self) -> None:
        # 请求体自称 baseline，但裁决单命中 surge：报价必须按裁决走
        ticket = {
            "ticket_id": "TKT-ADJ-1",
            "routing_digest": "dig-adjudication-xyz",
            "assignments": [
                {"layer_id": "layer_deposit_nudge", "assigned_variant": "deposit_base_v0",
                 "assigned_experiment_id": "exp_deposit_control", "fallback_applied": False},
                {"layer_id": "layer_quote_pricing", "assigned_variant": "surge_bid_v2",
                 "assigned_experiment_id": "exp_dynamic_surge_bid", "fallback_applied": False},
            ],
        }
        decision = self.svc.resolve_quote(
            {
                "request_id": "Q-ADJ-1", "driver_id": "DRV-4", "lane_id": "SH-CD",
                "quote_amount": 6500.0, "variant": "baseline_v0",
            },
            ticket=ticket,
        )
        self.assertEqual(decision.ticket_id, "TKT-ADJ-1")
        self.assertEqual(decision.routing_digest, "dig-adjudication-xyz")
        self.assertEqual(decision.layer_id, "layer_quote_pricing")
        self.assertEqual(decision.assigned_variant, "surge_bid_v2")
        self.assertAlmostEqual(decision.final_quote_price, 6500.0 * 1.08, places=6)

    def test_explicit_baseline_price_overrides_catalog(self) -> None:
        decision = self.svc.resolve_quote(
            {
                "request_id": "Q-BL-1", "driver_id": "DRV-5", "lane_id": "UNKNOWN-LANE",
                "quote_amount": 99999.0, "baseline_price": 3000.0, "variant": "baseline_v0",
            }
        )
        self.assertEqual(decision.reference_baseline_price, 3000.0)
        self.assertEqual(decision.final_quote_price, 3000.0)
        self.assertTrue(decision.outlier_detected)


class TestNoshowRateUnknownAndZeroNoshowEvaluated(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = QuoteGuardrailService(policy=POL)

    def test_no_deals_marks_rate_unknown_not_zero(self) -> None:
        verdict = self.svc.evaluate_lane(
            "LANE-NO-DEALS",
            observations=[
                {"fleet_id": "F1", "empty_run": False, "accepted": 0, "noshow": 0}
            ],
            auto_rollback=False,
        )
        self.assertIsNone(verdict.noshow_rate)
        self.assertEqual(verdict.noshow_rate_status, NOSHOW_UNKNOWN)
        self.assertIsNone(verdict.noshow_rate_ci_upper)
        self.assertIn("UNKNOWN", " ".join(verdict.reasons))
        self.assertEqual(verdict.decision, DECISION_CONTINUE_INSUFFICIENT)
        self.assertTrue(verdict.continue_trial)
        # 序列化后 null + 状态标记，可供 HTTP/台账核对
        payload = verdict.to_dict()
        self.assertIsNone(payload["noshow_rate"])
        self.assertEqual(payload["noshow_rate_status"], "UNKNOWN")

    def test_deals_with_zero_noshow_is_known_and_still_evaluated(self) -> None:
        self.svc.record_deal_summary("LANE-CLEAN", exposures=40, deals=40, noshows=0)
        verdict = self.svc.evaluate_lane("LANE-CLEAN", auto_rollback=False)
        self.assertEqual(verdict.noshow_rate, 0.0)
        self.assertEqual(verdict.noshow_rate_status, NOSHOW_KNOWN)
        self.assertIsNotNone(verdict.noshow_rate_ci_upper)
        self.assertGreater(verdict.noshow_rate_ci_upper, 0.0)
        self.assertLess(verdict.noshow_rate_ci_upper, 1.0)
        self.assertEqual(verdict.decision, DECISION_CONTINUE_TRIAL)
        self.assertTrue(verdict.continue_trial)
        self.assertFalse(verdict.should_rollback)

    def test_legacy_noshow_arm_metrics_additive_unknown_marker(self) -> None:
        guard = NoshowGuardrailService()
        result = guard.evaluate(
            layer_id="layer_x", experiment_id="exp_x", experiment_start_ts=1765000000,
            pre_history=[], control_samples=[],
            treatment_samples=[
                {"driver_id": "D1", "exposed": 5, "accepted": 0, "noshow": 0, "quote_price": 1000.0}
            ],
        )
        # 向后兼容的数值兜底仍为 0.0（既有契约），但率值状态必须是 UNKNOWN
        self.assertEqual(result.treatment.noshow_rate, 0.0)
        self.assertEqual(result.treatment.noshow_rate_status, "UNKNOWN")
        self.assertFalse(result.treatment.noshow_rate_known)
        self.assertIsNone(result.treatment.noshow_rate_ci_upper)
        self.assertEqual(result.treatment.sample_status, "ZERO_POSITIVE")

        clean = guard.evaluate(
            layer_id="layer_x", experiment_id="exp_clean", experiment_start_ts=1765000000,
            pre_history=[], control_samples=[],
            treatment_samples=[
                {"driver_id": f"D{i}", "exposed": 1, "accepted": 1, "noshow": 0, "quote_price": 1000.0}
                for i in range(30)
            ],
        )
        self.assertEqual(clean.treatment.noshow_rate, 0.0)
        self.assertEqual(clean.treatment.noshow_rate_status, "KNOWN")
        self.assertIsNotNone(clean.treatment.noshow_rate_ci_upper)
        self.assertEqual(clean.treatment.sample_status, "ZERO_NOSHOW")


class TestSkyPriceIsolationAndMultiFleetRollback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "quote_guard.sqlite3"
        self.app = create_app(db_path=self.db)
        self.svc = self.app.quote_guard

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_vehicle_sky_price_quarantined_within_lane_only(self) -> None:
        sky = self.svc.resolve_quote(
            {"request_id": "Q-SKY", "driver_id": "DRV-SKY", "lane_id": "SH-CD",
             "quote_amount": 100000.0, "variant": "baseline_v0"}
        )
        self.assertTrue(sky.outlier_detected)
        self.assertEqual(sky.final_quote_price, 6500.0)  # 钳回车道基准，天价不进入报价
        self.assertTrue(any("sky_high_quote_quarantined" in a for a in sky.guard_actions))

        other = self.svc.resolve_quote(
            {"request_id": "Q-OTHER", "driver_id": "DRV-NORM", "lane_id": "GZ-WH",
             "quote_amount": 4920.0, "variant": "baseline_v0"}
        )
        self.assertFalse(other.outlier_detected)
        self.assertEqual(other.final_quote_price, 4900.0)

        snapshot = self.svc.price_isolation_snapshot()
        self.assertEqual(snapshot["SH-CD"]["quarantined_count"], 1)
        self.assertEqual(snapshot["GZ-WH"]["quarantined_count"], 0)
        self.assertEqual(snapshot["GZ-WH"]["learned_robust_baseline"], 4920.0)
        # 天价记录保留在 SH-CD 自己的隔离桶里
        self.assertEqual(snapshot["SH-CD"]["sky_price_records"][0]["quote_price"], 100000.0)

    def test_multi_fleet_persistent_empty_triggers_lane_rollback_voucher(self) -> None:
        verdict = self.svc.evaluate_lane(
            "LANE-DEADHEAD", observations=_sky_events(),
            routing_digest=self.app.store.get_routing_digest(),
            actor="test_guard",
        )
        self.assertEqual(verdict.decision, DECISION_ROLLBACK_BASELINE)
        self.assertTrue(verdict.should_rollback)
        self.assertEqual(verdict.persistent_fleet_count, 2)
        self.assertIsNotNone(verdict.voucher_id)
        rule_blob = " ".join(verdict.trigger_rules)
        self.assertIn("multi_fleet_persistent_empty", rule_blob)

        # 凭证落库且证据可逐条查清依据
        vouchers = self.svc.list_lane_vouchers(limit=10)
        self.assertEqual(len(vouchers), 1)
        voucher = vouchers[0]
        self.assertEqual(voucher["voucher_id"], verdict.voucher_id)
        self.assertEqual(voucher["lane_id"], "LANE-DEADHEAD")
        evidence = voucher["evidence"]
        self.assertEqual(evidence["schema"], "lane_quote_guard_evidence.v1")
        self.assertIn("policy_thresholds", evidence)
        self.assertIn("fleets", evidence)
        persistent_ids = set(evidence["persistent_fleet_ids"])
        self.assertEqual(persistent_ids, {"FLEET-A", "FLEET-B"})
        fleet_a = next(f for f in evidence["fleets"] if f["fleet_id"] == "FLEET-A")
        self.assertEqual(fleet_a["longest_empty_streak"], 3)
        self.assertTrue(fleet_a["evidence_event_ids"])
        self.assertEqual(evidence["routing_digest"], self.app.store.get_routing_digest())

        # 统一审计台账中可查到车道回切镜像凭证及其证据
        status, journal = self.app.dispatch("GET", "/api/ab/journal?limit=50&kind=voucher")
        self.assertEqual(status, 200)
        mirror = [v for v in journal["vouchers"] if v["voucher_id"] == verdict.voucher_id]
        self.assertEqual(len(mirror), 1)
        self.assertEqual(mirror[0]["action"], "LANE_ROLLBACK")
        self.assertIn("lane_quote_guard", mirror[0]["trigger_metrics"])

        # 回切后该车道报价强制基准价，即使命中试验变体
        after = self.svc.resolve_quote(
            {"request_id": "Q-AFTER", "driver_id": "DRV-X", "lane_id": "LANE-DEADHEAD",
             "quote_amount": 7777.0, "variant": "surge_bid_v2"}
        )
        self.assertEqual(after.lane_mode, "BASELINE")
        self.assertEqual(after.price_source, PRICE_SOURCE_BASELINE)
        self.assertEqual(after.final_quote_price, 5200.0)  # 配置的车道基准价
        self.assertEqual(after.lane_rollback_voucher_id, verdict.voucher_id)

    def test_single_fleet_or_single_empty_does_not_rollback(self) -> None:
        one_fleet = self.svc.evaluate_lane(
            "LANE-ONE-FLEET",
            observations=[
                {"fleet_id": "ONLY", "event_id": f"o{i}", "ts": i, "empty_run": True}
                for i in range(5)
            ],
            auto_rollback=False,
        )
        self.assertFalse(one_fleet.should_rollback)
        self.assertEqual(one_fleet.persistent_fleet_count, 1)

        two_fleets_one_empty_each = self.svc.evaluate_lane(
            "LANE-NOT-PERSISTENT",
            observations=[
                {"fleet_id": "F1", "event_id": "x1", "ts": 1, "empty_run": True},
                {"fleet_id": "F2", "event_id": "x2", "ts": 2, "empty_run": True},
            ],
            auto_rollback=False,
        )
        self.assertFalse(two_fleets_one_empty_each.should_rollback)
        self.assertEqual(two_fleets_one_empty_each.persistent_fleet_count, 0)

    def test_compensation_cap_stops_trial(self) -> None:
        policy = QuoteGuardPolicy.from_dict(
            {"max_deadhead_compensation_per_lane": 100.0}
        )
        svc = QuoteGuardrailService(policy=policy)
        verdict = svc.evaluate_lane(
            "LANE-COST",
            observations=[
                {"fleet_id": "F1", "event_id": "c1", "ts": 1, "empty_run": True,
                 "deadhead_compensation": 500.0}
            ],
        )
        self.assertEqual(verdict.decision, DECISION_STOP_COST_CAP)
        self.assertTrue(verdict.should_rollback)
        self.assertIn("deadhead_compensation_cap", " ".join(verdict.trigger_rules))


class TestInsufficientEvidencePortfolioContinuation(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = QuoteGuardrailService(policy=POL)

    def test_portfolio_guard_decides_which_lanes_continue(self) -> None:
        portfolio = self.svc.decide_portfolio(
            [
                {"lane_id": "LANE-HEALTHY",
                 "deal_summary": {"exposures": 60, "deals": 48, "noshows": 2}},
                {"lane_id": "LANE-NEW-TRIAL",
                 "observations": [{"fleet_id": "F1", "empty_run": False, "accepted": 1}]},
                {"lane_id": "LANE-BAD", "observations": _sky_events("LANE-BAD")},
            ],
            routing_digest="dig-portfolio",
        )
        self.assertIn("LANE-HEALTHY", portfolio.continuing_lanes)
        self.assertIn("LANE-NEW-TRIAL", portfolio.continuing_lanes)
        self.assertIn("LANE-NEW-TRIAL", portfolio.insufficient_evidence_lanes)
        self.assertIn("LANE-BAD", portfolio.rolled_back_lanes)
        self.assertEqual(portfolio.rolled_back_lanes, ("LANE-BAD",))
        by_lane = {v.lane_id: v for v in portfolio.decisions}
        self.assertEqual(by_lane["LANE-HEALTHY"].decision, DECISION_CONTINUE_TRIAL)
        self.assertEqual(by_lane["LANE-NEW-TRIAL"].decision, DECISION_CONTINUE_INSUFFICIENT)
        self.assertEqual(by_lane["LANE-BAD"].decision, DECISION_ROLLBACK_BASELINE)

    def test_force_stop_and_pure_evaluation_do_not_mutate_mode(self) -> None:
        stopped = self.svc.evaluate_lane("LANE-FORCE", force_stop=True)
        self.assertEqual(stopped.decision, DECISION_STOP_COST_CAP)
        self.assertEqual(self.svc._lane_mode("LANE-FORCE")[0], "BASELINE")

        pure = self.svc.evaluate_lane(
            "LANE-PURE", observations=_sky_events("LANE-PURE"), auto_rollback=False
        )
        self.assertTrue(pure.should_rollback)
        self.assertIsNone(pure.voucher_id)
        self.assertEqual(self.svc._lane_mode("LANE-PURE")[0], "TRIAL")


class TestPerformanceTenPercentGate(unittest.TestCase):
    def test_gate_allows_up_to_and_including_ten_percent(self) -> None:
        ok = check_performance_gate(0.09, 0.09, POLICY)
        self.assertTrue(ok.passed)
        boundary = check_performance_gate(0.10, 0.10, POLICY)
        self.assertTrue(boundary.passed)
        self.assertEqual(POLICY.tail_latency_max_growth_ratio, 0.10)
        self.assertEqual(POLICY.peak_memory_max_growth_ratio, 0.10)

    def test_gate_rejects_above_ten_percent_per_metric(self) -> None:
        tail_bad = check_performance_gate(0.11, 0.05, POLICY)
        self.assertFalse(tail_bad.passed)
        self.assertTrue(tail_bad.tail_within_limit is False)
        self.assertTrue(any("尾延迟" in v for v in tail_bad.violations))

        mem_bad = check_performance_gate(0.05, 0.11, POLICY)
        self.assertFalse(mem_bad.passed)
        self.assertTrue(mem_bad.memory_within_limit is False)
        self.assertTrue(any("峰值内存" in v for v in mem_bad.violations))

        negative = check_performance_gate(-0.02, -0.05, POLICY)
        self.assertTrue(negative.passed)

    def test_benchmark_report_is_well_formed_and_concurrent_safe(self) -> None:
        report = run_performance_guard_benchmark(
            policy=POLICY, concurrency=4, requests=64, warmup=8, repeats=1
        )
        data = report.to_dict()
        self.assertEqual(data["concurrency"], 4)
        self.assertEqual(data["requests"], 64)
        self.assertIn("gate", data)
        self.assertIn("tail_latency_growth_ratio", data)
        self.assertIn("peak_memory_growth_ratio", data)
        self.assertIsInstance(data["passed"], bool)
        self.assertEqual(data["gate"]["tail_latency_max_growth"], 0.1)
        self.assertEqual(len(data["repeat_growths"]), 1)

    def test_concurrent_quotes_are_thread_safe_and_all_persisted(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = create_app(db_path=Path(tmp.name) / "concurrency.sqlite3")
        errors: list[Exception] = []

        def worker(worker_id: int) -> None:
            try:
                for i in range(40):
                    decision = app.quote_guard.resolve_quote(
                        {
                            "request_id": f"CC-{worker_id}-{i}",
                            "driver_id": f"DRV-CC-{worker_id}-{i % 8}",
                            "lane_id": ["SH-CD", "GZ-WH", "BJ-XA"][i % 3],
                            "quote_amount": 6000.0 + i,
                            "is_new_lane": False,
                            "variant": "baseline_v0",
                        }
                    )
                    self.assertGreater(decision.final_quote_price, 0)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        stored = app.quote_guard.list_quote_decisions(limit=10000)
        self.assertEqual(len(stored), 16 * 40)


class TestHttpAndCliTraceability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_http_quote_resolve_runs_routing_and_binds_ticket(self) -> None:
        app = create_app(db_path=self.tmp_path / "http.sqlite3")
        status, body = app.dispatch(
            "POST", "/api/quote/resolve",
            {"request_id": "HTTP-Q-1", "driver_id": "DRV-H1", "lane_id": "SH-CD",
             "quote_amount": 100000.0},
        )
        self.assertEqual(status, 200)
        # 单车天价被识别隔离，最终报价绝不是 100000，而是按裁决命中变体的适用价
        self.assertTrue(body["outlier_detected"])
        self.assertNotEqual(body["final_quote_price"], 100000.0)
        expected = _expected_rule_price(POLICY, 6500.0, body["assigned_variant"])
        self.assertAlmostEqual(body["final_quote_price"], round(expected, 6), places=5)
        self.assertIn("ticket", body)
        self.assertEqual(body["routing_digest"], body["ticket"]["routing_digest"])
        self.assertEqual(len(body["ticket"]["assignments"]), 3)
        # 报价裁决绑定的变体必须与定价层裁决单一致（报价按裁决走）
        pricing_assignment = next(
            a for a in body["ticket"]["assignments"] if a["layer_id"] == POLICY.pricing_layer_id
        )
        self.assertEqual(body["assigned_variant"], pricing_assignment["assigned_variant"])

        status_d, decisions = app.dispatch("GET", "/api/quote/decisions?limit=10")
        self.assertEqual(status_d, 200)
        self.assertEqual(decisions["count"], 1)
        self.assertEqual(decisions["decisions"][0]["request_id"], "HTTP-Q-1")

        status_404, missing = app.dispatch("POST", "/api/quote/resolve", {"request_id": "x"})
        self.assertEqual(status_404, 400)
        self.assertEqual(missing["error_code"], "ERR_INVALID_PAYLOAD")

    def test_cli_quote_guard_and_fault_replay_sample(self) -> None:
        q_input = self.tmp_path / "q.json"
        q_input.write_text(
            json.dumps({
                "request_id": "CLI-Q-TEST", "driver_id": "DRV-CLI", "lane_id": "SH-CD",
                "quote_amount": 88888.0, "variant": "baseline_v0", "run_routing": False,
            }),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(
                ["quote-guard", "--input", str(q_input), "--db", str(self.tmp_path / "cli.sqlite3")]
            )
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["final_quote_price"], 6500.0)
        self.assertTrue(report["outlier_detected"])

        replay_db = self.tmp_path / "replay.sqlite3"
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            code2 = cli_main(
                [
                    "fault-replay",
                    "--input", str(REPO_ROOT / "sample_data" / "lane_quote_scenarios.json"),
                    "--db", str(replay_db),
                ]
            )
        self.assertEqual(code2, 0)
        replay = json.loads(buf2.getvalue())
        self.assertTrue(replay["passed"])
        self.assertEqual(replay["failure_count"], 0)
        decisions = {s["index"]: s for s in replay["steps"]}
        # 步骤 5（index=5）是回切后报价，必须走基准价 5200
        self.assertEqual(decisions[5]["final_quote_price"], 5200.0)
        self.assertEqual(decisions[5]["price_source"], PRICE_SOURCE_BASELINE)
        # 步骤 4（index=4）命中多车队回切
        self.assertEqual(decisions[4]["decision"], DECISION_ROLLBACK_BASELINE)
        self.assertGreaterEqual(replay["lane_voucher_count"], 1)

    def test_cli_fuzz_has_no_crashes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["fuzz", "--seed", "42", "--cases", "40"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["passed"])
        self.assertEqual(report["crash_count"], 0)


if __name__ == "__main__":
    unittest.main()

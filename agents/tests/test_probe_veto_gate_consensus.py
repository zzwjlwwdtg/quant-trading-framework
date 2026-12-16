"""test_probe_veto_gate_consensus.py — EVO-20261129-2 单元测试

锁死:
  · classify_gate_consensus_bucket 对各 provider/verdict 组合的分桶逻辑
  · 基础设施故障 (ai_gate_available=False) 返回 unknown
  · 双通道 channel_failures 返回 both_veto
  · cohort_ledger open 事件 signal_ctx.claude_gate 被正确读出并落桶
  · trade_log BUY 事件 decision.claude_gate 被正确读出并落桶
  · compute_per_bucket_stats 正确按桶聚合止损率/盈亏/持仓
  · N < MIN_BUCKET_N 的桶标 insufficient_data=True
  · run_tracker 返回 bucket_stats 且不影响原有 live_stats / deviation 字段
  · probe_entry_quality_research.evaluate shadow_records 含 gate_consensus_bucket
  · evaluate 结果 results[period][horizon] 含 gate_bucket_breakdown
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _probe_veto_live_tracker as pvt
import probe_entry_quality_research as peqr


# ── 辅助工厂 ────────────────────────────────────────────────────────────────

def _gate(provider: str, verdict: str, ai_gate_available: bool = True,
          channel_failures: list | None = None) -> dict:
    g: dict = {
        "provider":          provider,
        "verdict":           verdict,
        "ai_gate_available": ai_gate_available,
    }
    if channel_failures is not None:
        g["channel_failures"] = channel_failures
    return g


def _cohort_open_with_gate(cohort_id: str, ticker: str, gate: dict) -> dict:
    return {
        "event":      "open",
        "ts":         "2026-11-01T14:00:00+00:00",
        "ticker":     ticker,
        "cohort_id":  cohort_id,
        "price":      100.0,
        "qty":        10,
        "fired_key":  None,
        "signal_ctx": {
            "action":     "WATCH_BUY_PROBE",
            "confidence": 5,
            "reason":     "sim_active_probe_after_claude_veto: some reason",
            "regime":     "neutral",
            "tag":        "[WATCH_BUY_PROBE]",
            "claude_gate": gate,
        },
    }


def _cohort_close(cohort_id: str, ticker: str, close_reason: str,
                  pnl_pct: float, hold_days: float) -> dict:
    pnl_usd = pnl_pct * 1000.0 / 100.0
    return {
        "event":            "close",
        "ts":               "2026-11-05T14:00:00+00:00",
        "ticker":           ticker,
        "cohort_id":        cohort_id,
        "close_reason":     close_reason,
        "hold_days":        hold_days,
        "realized_pnl_usd": pnl_usd,
        "realized_pnl_pct": pnl_pct,
        "is_winner":        pnl_usd > 0,
        "cohort": {
            "ticker":           ticker,
            "hold_days":        hold_days,
            "realized_pnl_pct": pnl_pct,
            "realized_pnl_usd": pnl_usd,
            "is_winner":        pnl_usd > 0,
        },
    }


def _tradelog_buy_with_gate(ticker: str, order_id: str, gate: dict,
                             price: float = 100.0) -> dict:
    return {
        "ts":       "2026-11-10T14:00:00+00:00",
        "ticker":   ticker,
        "side":     "BUY",
        "qty":      10,
        "price":    price,
        "order_id": order_id,
        "tag":      "[WATCH_BUY_PROBE]",
        "dry_run":  False,
        "decision": {
            "action":     "WATCH_BUY_PROBE",
            "confidence": 5,
            "reason":     "sim_active_probe_after_claude_veto: test",
            "claude_gate": gate,
        },
        "market": {},
    }


def _tradelog_sell(ticker: str, price: float, tag: str = "[TRAILING-STOP]") -> dict:
    return {
        "ts":       "2026-11-14T14:00:00+00:00",
        "ticker":   ticker,
        "side":     "SELL",
        "qty":      10,
        "price":    price,
        "order_id": "999",
        "tag":      tag,
        "dry_run":  False,
        "decision": {},
        "market":   {},
    }


def _write_jsonl(path: Path, records: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _make_sample(bucket: str, pnl_pct: float, is_stop: bool,
                 hold_days: float = 3.0, pnl_usd: float = 0.0) -> dict:
    return {
        "cohort_id":           f"C_{bucket}_{pnl_pct}",
        "ticker":              "US.TEST",
        "close_reason":        "[TRAILING-STOP]" if is_stop else "TAKE-PROFIT",
        "realized_pnl_pct":    pnl_pct,
        "realized_pnl_usd":    pnl_usd,
        "is_winner":           pnl_pct > 0,
        "hold_days":           hold_days,
        "source":              "test",
        "gate_consensus_bucket": bucket,
    }


# ── classify_gate_consensus_bucket 分桶逻辑 ─────────────────────────────────

class ClassifyGateBucketTests(unittest.TestCase):

    def test_claude_hold_returns_claude_only_veto(self):
        ctx = {"claude_gate": _gate("claude", "HOLD")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "claude_only_veto")

    def test_claude_caution_returns_claude_only_veto(self):
        ctx = {"claude_gate": _gate("claude", "CAUTION")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "claude_only_veto")

    def test_codex_hold_returns_codex_only_veto(self):
        ctx = {"claude_gate": _gate("Codex", "HOLD")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "codex_only_veto")

    def test_codex_lowercase_hold(self):
        ctx = {"claude_gate": _gate("codex", "HOLD")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "codex_only_veto")

    def test_approve_returns_both_pass(self):
        ctx = {"claude_gate": _gate("claude", "APPROVE")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "both_pass")

    def test_regime_bypass_returns_both_pass(self):
        ctx = {"claude_gate": _gate("regime_bypass", "APPROVE")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "both_pass")

    def test_infra_failure_returns_unknown(self):
        ctx = {"claude_gate": _gate("claude", "HOLD", ai_gate_available=False)}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "unknown")

    def test_missing_claude_gate_returns_unknown(self):
        ctx = {"action": "WATCH_BUY_PROBE"}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "unknown")

    def test_none_returns_unknown(self):
        self.assertEqual(pvt.classify_gate_consensus_bucket(None), "unknown")

    def test_empty_dict_returns_unknown(self):
        self.assertEqual(pvt.classify_gate_consensus_bucket({}), "unknown")

    def test_unknown_verdict_returns_unknown(self):
        ctx = {"claude_gate": _gate("claude", "WATCH_BUY")}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "unknown")

    def test_both_veto_dual_channel_failures(self):
        """双通道 channel_failures 含 claude 和 codex 时返回 both_veto."""
        failures = [
            {"channel": "claude", "failure_class": "quota"},
            {"channel": "codex",  "failure_class": "timeout"},
        ]
        ctx = {"claude_gate": _gate("codex", "HOLD", channel_failures=failures)}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "both_veto")

    def test_single_channel_failure_not_both_veto(self):
        """只有一个通道在 channel_failures 里不算双 veto."""
        failures = [{"channel": "claude", "failure_class": "quota"}]
        ctx = {"claude_gate": _gate("claude", "HOLD", channel_failures=failures)}
        self.assertEqual(pvt.classify_gate_consensus_bucket(ctx), "claude_only_veto")

    def test_decision_dict_top_level_claude_gate(self):
        """trade_log BUY 事件 decision 顶层带 claude_gate 也能正确分桶."""
        decision = {
            "action": "WATCH_BUY_PROBE",
            "claude_gate": _gate("claude", "HOLD"),
        }
        self.assertEqual(pvt.classify_gate_consensus_bucket(decision), "claude_only_veto")


# ── cohort_ledger gate_consensus_bucket 读取 ───────────────────────────────

class CohortLedgerGateBucketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "cohorts.jsonl"

    def test_claude_veto_bucket_preserved(self):
        gate = _gate("claude", "HOLD")
        records = [
            _cohort_open_with_gate("C1", "US.INTC", gate),
            _cohort_close("C1", "US.INTC", "[TRAILING-STOP]", -8.0, 4.0),
        ]
        _write_jsonl(self.ledger, records)
        result = pvt.load_rule_cohorts_from_ledger(self.ledger)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "claude_only_veto")

    def test_codex_veto_bucket_preserved(self):
        gate = _gate("Codex", "HOLD")
        records = [
            _cohort_open_with_gate("C2", "US.NVDA", gate),
            _cohort_close("C2", "US.NVDA", "TAKE-PROFIT", 5.0, 7.0),
        ]
        _write_jsonl(self.ledger, records)
        result = pvt.load_rule_cohorts_from_ledger(self.ledger)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "codex_only_veto")

    def test_missing_gate_bucket_is_unknown(self):
        """signal_ctx 无 claude_gate 字段时 bucket = unknown."""
        records = [
            {
                "event":      "open",
                "ts":         "2026-11-01T14:00:00+00:00",
                "ticker":     "US.OLD",
                "cohort_id":  "C3",
                "price":      50.0,
                "qty":        5,
                "fired_key":  None,
                "signal_ctx": {
                    "action": "WATCH_BUY_PROBE",
                    "reason": "sim_active_probe_after_claude_veto: legacy",
                },
            },
            _cohort_close("C3", "US.OLD", "[TRAILING-STOP]", -3.0, 2.0),
        ]
        _write_jsonl(self.ledger, records)
        result = pvt.load_rule_cohorts_from_ledger(self.ledger)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "unknown")


# ── trade_log gate_consensus_bucket 读取 ───────────────────────────────────

class TradeLogGateBucketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "trade_log.jsonl"

    def test_claude_veto_from_tradelog(self):
        gate = _gate("claude", "HOLD")
        records = [
            _tradelog_buy_with_gate("US.INTC", "9001", gate, price=25.0),
            _tradelog_sell("US.INTC", price=23.0, tag="[TRAILING-STOP]"),
        ]
        _write_jsonl(self.log, records)
        result = pvt.load_rule_trades_from_tradelog(self.log)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "claude_only_veto")

    def test_codex_veto_from_tradelog(self):
        gate = _gate("Codex", "CAUTION")
        records = [
            _tradelog_buy_with_gate("US.AMD", "9002", gate, price=100.0),
            _tradelog_sell("US.AMD", price=90.0, tag="[SOFTWARE-STOP]"),
        ]
        _write_jsonl(self.log, records)
        result = pvt.load_rule_trades_from_tradelog(self.log)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "codex_only_veto")

    def test_no_gate_field_returns_unknown(self):
        """BUY decision 无 claude_gate 时 bucket = unknown."""
        records = [
            {
                "ts": "2026-11-10T14:00:00+00:00",
                "ticker": "US.LEGACY",
                "side": "BUY",
                "qty": 10,
                "price": 50.0,
                "order_id": "9003",
                "tag": "[WATCH_BUY_PROBE]",
                "dry_run": False,
                "decision": {
                    "action": "WATCH_BUY_PROBE",
                    "reason": "sim_active_probe_after_claude_veto: old data",
                },
                "market": {},
            },
            _tradelog_sell("US.LEGACY", price=48.0, tag="[TRAILING-STOP]"),
        ]
        _write_jsonl(self.log, records)
        result = pvt.load_rule_trades_from_tradelog(self.log)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["gate_consensus_bucket"], "unknown")


# ── compute_per_bucket_stats ────────────────────────────────────────────────

class ComputePerBucketStatsTests(unittest.TestCase):

    def test_all_buckets_present_in_output(self):
        """输出必须包含所有 GATE_BUCKETS 条目."""
        result = pvt.compute_per_bucket_stats([])
        for bucket in pvt.GATE_BUCKETS:
            self.assertIn(bucket, result)

    def test_insufficient_data_when_n_below_min(self):
        """n < MIN_BUCKET_N 的桶标 insufficient_data=True."""
        samples = [
            _make_sample("claude_only_veto", -5.0, True),
            _make_sample("claude_only_veto", -3.0, True),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        bs = result["claude_only_veto"]
        self.assertEqual(bs["n"], 2)
        self.assertTrue(bs["insufficient_data"])
        self.assertNotIn("hit_stop_rate", bs)

    def test_sufficient_data_has_stats(self):
        """n >= MIN_BUCKET_N 的桶有完整统计字段."""
        samples = [
            _make_sample("claude_only_veto", -5.0, True),
            _make_sample("claude_only_veto", -3.0, True),
            _make_sample("claude_only_veto",  2.0, False),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        bs = result["claude_only_veto"]
        self.assertEqual(bs["n"], 3)
        self.assertFalse(bs["insufficient_data"])
        self.assertIn("hit_stop_rate", bs)
        self.assertIn("avg_pnl_pct",   bs)
        self.assertIn("median_pnl_pct", bs)
        self.assertIn("avg_hold_days",  bs)
        self.assertIn("avg_pnl_usd",    bs)

    def test_hit_stop_rate_correct(self):
        samples = [
            _make_sample("codex_only_veto", -5.0, True),
            _make_sample("codex_only_veto", -2.0, True),
            _make_sample("codex_only_veto",  3.0, False),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        bs = result["codex_only_veto"]
        self.assertAlmostEqual(bs["hit_stop_rate"], 2 / 3, places=4)

    def test_empty_samples_all_insufficient(self):
        result = pvt.compute_per_bucket_stats([])
        for bucket in pvt.GATE_BUCKETS:
            self.assertEqual(result[bucket]["n"], 0)
            self.assertTrue(result[bucket]["insufficient_data"])

    def test_independent_buckets_not_mixed(self):
        """两个桶互相独立, 数据不跨桶聚合."""
        samples = [
            _make_sample("claude_only_veto", -5.0, True),
            _make_sample("claude_only_veto", -3.0, True),
            _make_sample("claude_only_veto",  2.0, False),
            _make_sample("codex_only_veto",   8.0, False),
            _make_sample("codex_only_veto",   6.0, False),
            _make_sample("codex_only_veto",   7.0, False),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        self.assertAlmostEqual(result["claude_only_veto"]["hit_stop_rate"],
                               2 / 3, places=4)
        self.assertAlmostEqual(result["codex_only_veto"]["hit_stop_rate"],
                               0.0, places=4)

    def test_avg_pnl_correct(self):
        samples = [
            _make_sample("unknown", -4.0, True),
            _make_sample("unknown",  6.0, False),
            _make_sample("unknown",  2.0, False),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        self.assertAlmostEqual(result["unknown"]["avg_pnl_pct"], 4 / 3, places=3)

    def test_median_pnl_odd(self):
        samples = [
            _make_sample("both_pass", -3.0, False),
            _make_sample("both_pass",  1.0, False),
            _make_sample("both_pass",  5.0, False),
        ]
        result = pvt.compute_per_bucket_stats(samples)
        self.assertAlmostEqual(result["both_pass"]["median_pnl_pct"], 1.0, places=4)


# ── run_tracker bucket_stats 集成 ──────────────────────────────────────────

class RunTrackerBucketStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "cohorts.jsonl"
        self.log    = Path(self.tmp.name) / "trade_log.jsonl"

    def test_run_tracker_has_bucket_stats_key(self):
        with patch("backtest_verdicts.update_live_followup"):
            result = pvt.run_tracker(self.ledger, self.log, verbose=False)
        self.assertIn("bucket_stats", result)

    def test_bucket_stats_has_all_gate_buckets(self):
        with patch("backtest_verdicts.update_live_followup"):
            result = pvt.run_tracker(self.ledger, self.log, verbose=False)
        for bucket in pvt.GATE_BUCKETS:
            self.assertIn(bucket, result["bucket_stats"])

    def test_live_stats_still_present(self):
        """EVO-20261129-2 不影响原有 live_stats / deviation 字段."""
        with patch("backtest_verdicts.update_live_followup"):
            result = pvt.run_tracker(self.ledger, self.log, verbose=False)
        self.assertIn("live_stats",      result)
        self.assertIn("deviation",       result)
        self.assertIn("alert_triggered", result)
        self.assertIn("samples_n",       result)

    def test_tradelog_buckets_aggregated(self):
        """3 笔 claude_only_veto 建仓, bucket_stats 应聚合正确."""
        gate = _gate("claude", "HOLD")
        _write_jsonl(self.log, [
            _tradelog_buy_with_gate("US.A", "1", gate, price=100.0),
            _tradelog_sell("US.A", 92.0, "[TRAILING-STOP]"),
            _tradelog_buy_with_gate("US.B", "2", gate, price=100.0),
            _tradelog_sell("US.B", 95.0, "[SOFTWARE-STOP]"),
            _tradelog_buy_with_gate("US.C", "3", gate, price=100.0),
            _tradelog_sell("US.C", 112.0, "TAKE-PROFIT"),
        ])
        with patch("backtest_verdicts.update_live_followup"):
            result = pvt.run_tracker(self.ledger, self.log, verbose=False)
        bs_claude = result["bucket_stats"]["claude_only_veto"]
        self.assertFalse(bs_claude["insufficient_data"])
        self.assertEqual(bs_claude["n"], 3)
        self.assertAlmostEqual(bs_claude["hit_stop_rate"], 2 / 3, places=4)

    def test_codex_and_claude_buckets_separate(self):
        """claude 和 codex 建仓不混桶."""
        gate_cl = _gate("claude", "HOLD")
        gate_cx = _gate("Codex",  "HOLD")
        _write_jsonl(self.log, [
            _tradelog_buy_with_gate("US.X1", "10", gate_cl, price=100.0),
            _tradelog_sell("US.X1", 90.0, "[TRAILING-STOP]"),
            _tradelog_buy_with_gate("US.X2", "11", gate_cl, price=100.0),
            _tradelog_sell("US.X2", 92.0, "[TRAILING-STOP]"),
            _tradelog_buy_with_gate("US.X3", "12", gate_cl, price=100.0),
            _tradelog_sell("US.X3", 94.0, "[TRAILING-STOP]"),
            _tradelog_buy_with_gate("US.Y1", "20", gate_cx, price=100.0),
            _tradelog_sell("US.Y1", 115.0, "TAKE-PROFIT"),
            _tradelog_buy_with_gate("US.Y2", "21", gate_cx, price=100.0),
            _tradelog_sell("US.Y2", 120.0, "TAKE-PROFIT"),
            _tradelog_buy_with_gate("US.Y3", "22", gate_cx, price=100.0),
            _tradelog_sell("US.Y3", 110.0, "TAKE-PROFIT"),
        ])
        with patch("backtest_verdicts.update_live_followup"):
            result = pvt.run_tracker(self.ledger, self.log, verbose=False)
        bsc = result["bucket_stats"]
        self.assertEqual(bsc["claude_only_veto"]["n"],         3)
        self.assertEqual(bsc["codex_only_veto"]["n"],          3)
        self.assertAlmostEqual(bsc["claude_only_veto"]["hit_stop_rate"], 1.0, places=4)
        self.assertAlmostEqual(bsc["codex_only_veto"]["hit_stop_rate"],  0.0, places=4)


# ── probe_entry_quality_research gate_consensus_bucket ─────────────────────

class ResearchGateBucketTests(unittest.TestCase):
    """EVO-20261129-2: evaluate() shadow_records 含 gate_consensus_bucket 字段."""

    def _minimal_plan_and_events(self):
        """最小化 evaluate() 所需数据 (绕过预注册验证, 直接测试 row 结构)."""
        # _classify_gate_bucket_from_event 和 _gate_bucket_breakdown 是纯函数,
        # 可以不经过 evaluate() 完整流程直接测试.
        pass

    def test_classify_gate_bucket_from_event_claude(self):
        event = {"claude_gate": {"provider": "claude", "verdict": "HOLD",
                                 "ai_gate_available": True}}
        self.assertEqual(peqr._classify_gate_bucket_from_event(event),
                         "claude_only_veto")

    def test_classify_gate_bucket_from_event_codex(self):
        event = {"claude_gate": {"provider": "Codex", "verdict": "HOLD",
                                 "ai_gate_available": True}}
        self.assertEqual(peqr._classify_gate_bucket_from_event(event),
                         "codex_only_veto")

    def test_classify_gate_bucket_from_event_missing(self):
        event = {"ai_gate_status": "HOLD"}
        self.assertEqual(peqr._classify_gate_bucket_from_event(event), "unknown")

    def test_gate_bucket_breakdown_groups_correctly(self):
        """_gate_bucket_breakdown: skip 事件按桶聚合, pass 事件不计入."""
        rows = [
            {"gate": "skip", "gate_consensus_bucket": "claude_only_veto",
             "returns": {"1h": -0.02, "EOD": -0.01, "T+1 EOD": -0.03}},
            {"gate": "skip", "gate_consensus_bucket": "claude_only_veto",
             "returns": {"1h": -0.01, "EOD": -0.02, "T+1 EOD":  0.01}},
            {"gate": "skip", "gate_consensus_bucket": "codex_only_veto",
             "returns": {"1h":  0.01, "EOD":  0.02, "T+1 EOD":  0.03}},
            {"gate": "pass", "gate_consensus_bucket": "claude_only_veto",
             "returns": {"1h":  0.05, "EOD":  0.03, "T+1 EOD":  0.04}},
        ]
        breakdown = peqr._gate_bucket_breakdown(rows, "1h")
        # claude_only_veto 有 2 个 skip 事件 (< MIN_N=3 → insufficient_data)
        self.assertEqual(breakdown["claude_only_veto"]["n"], 2)
        self.assertTrue(breakdown["claude_only_veto"]["insufficient_data"])
        # codex_only_veto 有 1 个 skip 事件
        self.assertEqual(breakdown["codex_only_veto"]["n"], 1)
        # pass 事件 (gate='pass') 不进入任何桶
        # 验证 claude_only_veto n 仅为 skip 事件数 (pass 未计入)

    def test_gate_bucket_breakdown_sufficient_n(self):
        """3 个 skip 事件同一桶时显示比率."""
        rows = [
            {"gate": "skip", "gate_consensus_bucket": "both_veto",
             "returns": {"EOD": -0.05}},
            {"gate": "skip", "gate_consensus_bucket": "both_veto",
             "returns": {"EOD": -0.03}},
            {"gate": "skip", "gate_consensus_bucket": "both_veto",
             "returns": {"EOD":  0.01}},
        ]
        breakdown = peqr._gate_bucket_breakdown(rows, "EOD")
        bv = breakdown["both_veto"]
        self.assertFalse(bv["insufficient_data"])
        self.assertEqual(bv["n"], 3)
        self.assertIn("avg_return",    bv)
        self.assertIn("median_return", bv)
        self.assertIn("win_rate",      bv)

    def test_all_gate_buckets_in_breakdown(self):
        breakdown = peqr._gate_bucket_breakdown([], "1h")
        for b in peqr._GATE_BUCKETS_RESEARCH:
            self.assertIn(b, breakdown)


# ── EVO-20261216-2: 预注册假设 H_trend_contradiction（第一阶段只做研究）──

import _backtest_probe_entry_gate as bpeg


def _tc_sample(date: str, a_group: bool, ret_pct: float, stopped: bool,
               ticker: str = "US.TEST", price: float = 100.0,
               stop_ref: float = 90.0, chase_count: int = 0) -> dict:
    return {
        "ticker": ticker,
        "date": date,
        "market": ({"trend": "down", "ma_stack": "bear"} if a_group
                   else {"trend": "up", "ma_stack": "bull"}),
        "price": price,
        "stop_ref": stop_ref,
        "chase_count": chase_count,
        "ret_pct": ret_pct,
        "stopped": stopped,
    }


def _tc_period_samples(date: str, a_n: int = 30, a_ret: float = -3.0,
                       a_stopped: bool = True, b_n: int = 30,
                       b_ret: float = 2.0, b_stopped: bool = False) -> list:
    return ([_tc_sample(date, True, a_ret, a_stopped) for _ in range(a_n)]
            + [_tc_sample(date, False, b_ret, b_stopped) for _ in range(b_n)])


class TrendContradictionClassifyTests(unittest.TestCase):

    def test_down_and_bear_is_a_group(self):
        self.assertIs(bpeg.is_trend_contradiction(
            {"trend": "down", "ma_stack": "bear"}), True)

    def test_only_one_field_is_b_group(self):
        self.assertIs(bpeg.is_trend_contradiction(
            {"trend": "down", "ma_stack": "bull"}), False)
        self.assertIs(bpeg.is_trend_contradiction(
            {"trend": "up", "ma_stack": "bear"}), False)

    def test_missing_field_returns_none_not_block(self):
        """字段缺失维持现有行为: 返回 None, 不当成趋势矛盾."""
        self.assertIsNone(bpeg.is_trend_contradiction({"trend": "down"}))
        self.assertIsNone(bpeg.is_trend_contradiction({"ma_stack": "bear"}))
        self.assertIsNone(bpeg.is_trend_contradiction(
            {"trend": None, "ma_stack": "bear"}))
        self.assertIsNone(bpeg.is_trend_contradiction(
            {"trend": "", "ma_stack": "bear"}))
        self.assertIsNone(bpeg.is_trend_contradiction(None))

    def test_case_insensitive(self):
        self.assertIs(bpeg.is_trend_contradiction(
            {"trend": "DOWN", "ma_stack": " Bear "}), True)


class ProbeEligibleTests(unittest.TestCase):

    def test_valid_stop_within_18pct(self):
        self.assertTrue(bpeg.probe_eligible(100.0, 90.0, 0))
        self.assertTrue(bpeg.probe_eligible(100.0, 82.0, 1))

    def test_stop_distance_over_18pct_rejected(self):
        self.assertFalse(bpeg.probe_eligible(100.0, 81.0, 0))

    def test_invalid_stop_rejected(self):
        self.assertFalse(bpeg.probe_eligible(100.0, None, 0))
        self.assertFalse(bpeg.probe_eligible(100.0, 0, 0))
        self.assertFalse(bpeg.probe_eligible(100.0, 100.0, 0))
        self.assertFalse(bpeg.probe_eligible(100.0, 105.0, 0))
        self.assertFalse(bpeg.probe_eligible(None, 90.0, 0))

    def test_chase_two_rejected(self):
        self.assertFalse(bpeg.probe_eligible(100.0, 90.0, 2))


class SimulateTrailExitTests(unittest.TestCase):

    def test_trail_8_triggers_from_peak(self):
        out = bpeg.simulate_trail_exit(100.0, [105.0, 110.0, 101.0, 120.0])
        self.assertTrue(out["stopped"])
        self.assertEqual(out["hold_days"], 3)
        self.assertAlmostEqual(out["ret_pct"], 1.0, places=6)

    def test_time_exit_after_10_days(self):
        closes = [100.0 + i for i in range(1, 15)]
        out = bpeg.simulate_trail_exit(100.0, closes)
        self.assertFalse(out["stopped"])
        self.assertEqual(out["hold_days"], 10)
        self.assertAlmostEqual(out["ret_pct"], 10.0, places=6)

    def test_drop_from_entry_triggers_stop(self):
        out = bpeg.simulate_trail_exit(100.0, [95.0, 92.0])
        self.assertTrue(out["stopped"])
        self.assertAlmostEqual(out["ret_pct"], -8.0, places=6)

    def test_bad_input_returns_none(self):
        self.assertIsNone(bpeg.simulate_trail_exit(100.0, []))
        self.assertIsNone(bpeg.simulate_trail_exit(0, [100.0]))
        self.assertIsNone(bpeg.simulate_trail_exit(100.0, [None]))


class EvaluateTrendContradictionTests(unittest.TestCase):

    def test_preregistered_constants_locked(self):
        """判定线开发前写死, 改动必须显式改测试."""
        self.assertEqual(bpeg.H_TC_PERIODS["train"], ("2018-01-01", "2022-12-31"))
        self.assertEqual(bpeg.H_TC_PERIODS["oos"], ("2023-01-01", "2026-11-30"))
        self.assertEqual(bpeg.H_TC_MIN_A_N, 30)
        self.assertAlmostEqual(bpeg.H_TC_MIN_STOP_RATE_GAP, 0.05)
        self.assertAlmostEqual(bpeg.H_TC_MAX_STOP_DISTANCE, 0.18)
        self.assertEqual(bpeg.H_TC_MAX_CHASE_SIGNALS, 2)
        self.assertAlmostEqual(bpeg.H_TC_TRAIL_PCT, 0.08)
        self.assertEqual(bpeg.H_TC_TIME_EXIT_DAYS, 10)
        self.assertIn(("USO", "2026-12-15"), bpeg.H_TC_EXCLUDED_SAMPLES)

    def test_pass_when_both_periods_meet_all(self):
        samples = (_tc_period_samples("2020-03-02")
                   + _tc_period_samples("2024-05-01"))
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["verdict"], "PASS")
        self.assertTrue(result["periods"]["train"]["pass"])
        self.assertTrue(result["periods"]["oos"]["pass"])
        self.assertEqual(result["periods"]["train"]["A"]["n"], 30)

    def test_fail_when_a_n_below_30(self):
        samples = (_tc_period_samples("2020-03-02")
                   + _tc_period_samples("2024-05-01", a_n=29))
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["periods"]["oos"]["checks"]["a_n_ge_30"])

    def test_fail_when_median_not_below(self):
        """均值低但中位数不低于 B 组时不通过."""
        a = ([_tc_sample("2019-06-03", True, 3.0, True) for _ in range(20)]
             + [_tc_sample("2019-06-03", True, -40.0, True) for _ in range(10)])
        b = [_tc_sample("2019-06-03", False, 2.0, False) for _ in range(30)]
        samples = a + b + _tc_period_samples("2024-05-01")
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(
            result["periods"]["train"]["checks"]["a_avg_and_median_below_b"])

    def test_fail_when_stop_gap_below_5pp(self):
        samples = (_tc_period_samples("2020-03-02", b_stopped=True)
                   + _tc_period_samples("2024-05-01"))
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(
            result["periods"]["train"]["checks"]["a_stop_rate_gap_ge_5pp"])

    def test_fail_when_a_total_pnl_not_negative(self):
        samples = (_tc_period_samples("2020-03-02")
                   + _tc_period_samples("2024-05-01", a_ret=0.5, b_ret=2.0))
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(
            result["periods"]["oos"]["checks"]["a_total_pnl_negative"])

    def test_uso_trigger_case_excluded(self):
        samples = (_tc_period_samples("2020-03-02")
                   + _tc_period_samples("2024-05-01")
                   + [_tc_sample("2026-12-15", True, -9.0, True,
                                 ticker="US.USO")])
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["skipped"]["excluded_case"], 1)

    def test_non_eligible_and_out_of_period_skipped(self):
        samples = [
            _tc_sample("2020-03-02", True, -5.0, True, stop_ref=70.0),
            _tc_sample("2020-03-02", True, -5.0, True, chase_count=2),
            _tc_sample("2017-06-01", True, -5.0, True),
            {**_tc_sample("2020-03-02", True, -5.0, True), "market": {}},
        ]
        result = bpeg.evaluate_h_trend_contradiction(samples)
        self.assertEqual(result["skipped"]["not_probe_eligible"], 2)
        self.assertEqual(result["skipped"]["out_of_period"], 1)
        self.assertEqual(result["skipped"]["missing_trend_fields"], 1)
        self.assertEqual(result["periods"]["train"]["A"]["n"], 0)
        self.assertEqual(result["verdict"], "FAIL")

    def test_empty_samples_fail(self):
        result = bpeg.evaluate_h_trend_contradiction([])
        self.assertEqual(result["verdict"], "FAIL")


class TrendContradictionPhaseOneNoLiveChangeTests(unittest.TestCase):
    """第一阶段不得改变下单行为: trend=down & ma_stack=bear 仍照常开试探仓."""

    def test_sim_active_probe_unchanged_for_trend_contradiction(self):
        import claude_gate
        decision = {"action": "BUY", "stop_ref": 90.0, "reason": "rule"}
        market = {"price": 100.0, "trend": "down", "ma_stack": "bear"}
        with patch.object(claude_gate, "is_sim_active_trading", return_value=True), \
             patch.object(claude_gate, "extended_chase_signals", return_value=[]):
            out = claude_gate._sim_active_probe(
                decision, market, {"status": "HOLD", "reason": "veto"})
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "WATCH_BUY_PROBE")


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )

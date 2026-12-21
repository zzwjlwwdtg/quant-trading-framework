"""EVO-20261221-1: 机械止损规则实盘成绩单 (只读监控) — 分桶 / 阈值判定 / n<20 降级."""
import sys
import unittest
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import backtest_verdicts as bv
import trade_postmortem as tp

# 基准: 90 个 0%、10 个 +5% → 卖飞率 10%, 中位 0
BASE = bv.stop_rule_baseline_from_samples([0.0] * 90 + [5.0] * 10)


def rows(values, anchor="trend_anchor", leveraged=False, dq="clean"):
    return [{"t10_ret_pct": v, "anchor": anchor, "leveraged": leveraged, "dq_group": dq} for v in values]


class OutcomeStats(unittest.TestCase):
    def test_definitions_fixed(self):
        # 边界 ±3% 不计入卖飞/避损 (严格大于/小于)
        s = bv.stop_rule_outcome_stats([3.0, 3.01, -3.0, -3.01, 0.0, 1.0])
        self.assertEqual(s["n"], 6)
        self.assertAlmostEqual(s["fly_rate"], 1 / 6, places=3)
        self.assertAlmostEqual(s["avoid_rate"], 1 / 6, places=3)
        self.assertAlmostEqual(s["win_rate"], 3 / 6, places=3)  # 仅 3.0 / 3.01 / 1.0 > 0

    def test_empty_and_nan_ignored(self):
        s = bv.stop_rule_outcome_stats([float("nan"), None, True])
        self.assertEqual(s["n"], 0)
        self.assertIsNone(s["median"])


class Evaluate(unittest.TestCase):
    def test_insufficient_sample(self):
        r = bv.evaluate_stop_rule_scorecard(rows([5.0] * 19), BASE)
        self.assertEqual(r["status"], "insufficient_sample")
        self.assertFalse(r["alert"])
        self.assertIn("样本不足", r["summary"])

    def test_no_baseline(self):
        r = bv.evaluate_stop_rule_scorecard(rows([5.0] * 20), None)
        self.assertEqual(r["status"], "no_baseline")
        self.assertFalse(r["alert"])

    def test_alert_needs_both_conditions(self):
        both = bv.evaluate_stop_rule_scorecard(rows([5.0] * 12 + [-1.0] * 8), BASE)
        self.assertEqual(both["status"], "alert")
        self.assertTrue(both["alert"])
        self.assertIn("不修改止损参数", both["investigation_task"])
        # 卖飞率高但中位数不高 → 不告警
        fly_only = bv.evaluate_stop_rule_scorecard(rows([3.5] * 8 + [-5.0] * 12), BASE)
        self.assertEqual(fly_only["status"], "within_baseline")
        self.assertFalse(fly_only["alert"])
        # 中位数高 2pp 以上但卖飞率未超 95 分位 (全部 +2.5%, 不算卖飞) → 不告警
        gap_only = bv.evaluate_stop_rule_scorecard(rows([2.5] * 20), BASE)
        self.assertEqual(gap_only["status"], "within_baseline")
        self.assertFalse(gap_only["alert"])

    def test_deterministic_band(self):
        a = bv.stop_rule_fly_rate_band(BASE["samples"], 20)
        b = bv.stop_rule_fly_rate_band(BASE["samples"], 20)
        self.assertEqual(a, b)
        self.assertLess(a[0], a[1])

    def test_buckets(self):
        data = (rows([1.0] * 10, anchor="spike_anchor", leveraged=True, dq="clean")
                + rows([-1.0] * 10, anchor="trend_anchor", leveraged=False, dq="degraded"))
        r = bv.evaluate_stop_rule_scorecard(data, BASE)
        self.assertEqual(r["buckets"]["anchor"]["spike_anchor"]["n"], 10)
        self.assertEqual(r["buckets"]["leveraged"]["杠杆ETF"]["n"], 10)
        self.assertEqual(r["buckets"]["data_quality"]["degraded"]["n"], 10)
        self.assertNotIn("samples", r["baseline"])      # 不把基准样本整包带进展示


class LiveRows(unittest.TestCase):
    def test_from_archive(self):
        def rec(oid, tag, ticker, ret, label="spike_anchor", group="clean"):
            prof = {"label": label, "returns_pct": ({"T+10": ret} if ret is not None else {"T+5": 1.0})}
            return {"order_id": oid, "tag": tag, "ticker": ticker, "anchor_profile": prof,
                    "data_quality_timeline": {"group": group}}
        arch = [rec("1", "[TRAILING-STOP]", "US.TQQQ", 4.0),
                rec("2", "[TRAILING-STOP]", "GLD", -2.0, label="trend_anchor"),
                rec("3", "[TRAILING-STOP]", "AAPL", None),            # T+10 未到期 → 排除
                rec("4", "[REBALANCE CASH]", "SHY", 1.0),             # 非机械止损 → 排除
                {"order_id": "5", "tag": "[TRAILING-STOP]", "ticker": "X"}]  # 无画像 → 排除
        out = tp.stop_rule_live_rows(arch)
        self.assertEqual([r["order_id"] for r in out], ["1", "2"])
        self.assertTrue(out[0]["leveraged"])
        self.assertFalse(out[1]["leveraged"])
        self.assertEqual(out[1]["anchor"], "trend_anchor")

    def test_build_scorecard_uses_given_baseline(self):
        arch = [{"order_id": str(i), "tag": "[TRAILING-STOP]", "ticker": "TQQQ",
                 "anchor_profile": {"label": "trend_anchor", "returns_pct": {"T+10": 0.5}}}
                for i in range(5)]
        r = tp.build_stop_rule_scorecard(arch, BASE)
        self.assertEqual(r["status"], "insufficient_sample")
        self.assertEqual(r["live"]["n"], 5)


if __name__ == "__main__":
    unittest.main()

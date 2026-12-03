"""EVO-20261130-1: shadow bearish 候选预注册 OOS 检验 — 单元测试.

全部用合成数据 + 临时 verdict 目录, 不联网、不读写实盘 signals.
"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import backtest_verdicts as bv
import _backtest_bearish_shadow_preregistered as pre

AGENTS_DIR = Path(__file__).resolve().parents[1]


def _events(ticker, start, rets, step=10, label_gap=7):
    d0 = date.fromisoformat(start)
    out = []
    for i, r in enumerate(rets):
        d = d0 + timedelta(days=step * i)
        out.append({"ticker": ticker, "date": d.isoformat(),
                    "label_date": (d + timedelta(days=label_gap)).isoformat(),
                    "ret_t5_pct": r})
    return out


def _baseline():
    # 两期各 100 个样本, 下跌比例 50%
    rets = [-1.0, 1.0] * 50
    return (_events("BASE", "2024-01-02", rets, step=1)
            + _events("BASE", "2026-01-02", rets, step=1))


def _candidate(oos_rets):
    train = [-3.0] * 19 + [1.0] * 6          # 命中 76%, avg -2.04
    return (_events("AAA", "2024-01-10", train)
            + _events("AAA", "2026-01-05", oos_rets))


PASS_OOS = [-3.0] * 9 + [1.0] * 3            # 命中 75%, avg -2.0
FAIL_OOS = [-1.0] * 5 + [1.0] * 7            # 命中 41.7%


class SelectCandidatesTests(unittest.TestCase):
    def test_研究产物缺失返回空(self):
        self.assertEqual(pre.select_candidates(None), [])
        self.assertEqual(pre.select_candidates({"metrics": {}}), [])

    def test_按预注册规则过滤并限两个(self):
        research = {"metrics": {"candidates": [
            {"name": "low_cov", "coverage": 0.40, "t5_sign_stable": True, "t5_sign": "down"},
            {"name": "unstable", "coverage": 0.90, "t5_sign_stable": False, "t5_sign": "down"},
            {"name": "bullish", "coverage": 0.95, "t5_sign_stable": True, "t5_sign": "up"},
            {"name": "b", "coverage": 0.60, "t5_sign_stable": True, "t5_sign": "down"},
            {"name": "a", "coverage": 0.60, "t5_sign_stable": True, "t5_sign": "down"},
            {"name": "top", "coverage": 0.80, "t5_sign_stable": True, "t5_sign": "down"},
        ]}}
        self.assertEqual(pre.select_candidates(research), ["top", "a"])


class EvaluateTests(unittest.TestCase):
    def test_无候选不读OOS(self):
        r = pre.evaluate_preregistered([], {}, None)
        self.assertEqual(r["verdict"], "inconclusive")
        self.assertEqual(r["status"], "no_eligible_candidates")
        self.assertFalse(r["oos_consumed"])
        self.assertEqual(r["live_eligible"], [])
        self.assertFalse(r["trading_authorized"])

    def test_缺重放材料不读OOS(self):
        r = pre.evaluate_preregistered(["x"], {}, _baseline())
        self.assertEqual(r["status"], "replay_unavailable")
        self.assertFalse(r["oos_consumed"])
        r2 = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, None)
        self.assertEqual(r2["status"], "replay_unavailable")

    def test_双期达标为pass(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, _baseline())
        self.assertEqual(r["verdict"], "pass", r["results"]["x"]["failed"])
        self.assertEqual(r["live_eligible"], ["x"])
        self.assertTrue(r["oos_consumed"])
        self.assertFalse(r["trading_authorized"])

    def test_样本外命中率不足为failed并作废OOS(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(FAIL_OOS)}, _baseline())
        self.assertEqual(r["verdict"], "failed")
        self.assertTrue(r["oos_voided"])
        self.assertEqual(r["live_eligible"], [])
        self.assertIn("oos_hit_rate", r["results"]["x"]["failed"])

    def test_live_tracker衰减时不进live(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, _baseline(),
                                       live_tracker={"decayed": True})
        self.assertEqual(r["status"], "pass_but_live_decayed")
        self.assertEqual(r["live_eligible"], [])

    def test_总样本不足30失败(self):
        events = (_events("AAA", "2024-01-10", [-3.0] * 10)
                  + _events("AAA", "2026-01-05", [-3.0] * 5))
        res = pre.evaluate_candidate(events, _baseline())
        self.assertFalse(res["passed"])
        self.assertIn("min_total_n", res["failed"])

    def test_标签越界与重复触发被剔除(self):
        ev = _events("AAA", "2026-06-29", [-1.0])          # label 7/6 越过 OOS 期末
        self.assertEqual(pre.period_events(ev, pre.PREREG["oos"]), [])
        dup = _events("AAA", "2026-02-02", [-1.0, -1.0], step=3)
        self.assertEqual(len(pre.period_events(dup, pre.PREREG["oos"])), 1)

    def test_t5事件构造(self):
        ev = pre.t5_events_from_closes("T", [f"2024-01-{i:02d}" for i in range(1, 8)],
                                       [100, 101, 102, 103, 104, 95, 96])
        self.assertEqual(len(ev), 2)
        self.assertAlmostEqual(ev[0]["ret_t5_pct"], -5.0)
        self.assertEqual(ev[0]["label_date"], "2024-01-06")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._p = patch.object(bv, "_VERDICTS_DIR", Path(self._tmp.name))
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self._tmp.cleanup()

    def test_pass落盘后live名单可读且不自动集成(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, _baseline())
        self.assertTrue(pre.write_result(r)["written"])
        v = bv.read_verdict(pre.VERDICT_NAME)
        self.assertFalse(v["should_integrate"])
        self.assertEqual(v["params"]["prereg_sha256"], pre.prereg_sha256())
        self.assertEqual(pre.live_sell_signals(), ["x"])

    def test_协议改动后旧pass不被认可(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, _baseline())
        pre.write_result(r)
        with patch.object(pre, "prereg_sha256", return_value="0" * 64):
            self.assertEqual(pre.live_sell_signals(), [])

    def test_failed后拒绝重跑覆盖(self):
        r = pre.evaluate_preregistered(["x"], {"x": _candidate(FAIL_OOS)}, _baseline())
        self.assertTrue(pre.write_result(r)["written"])
        self.assertEqual(bv.read_verdict(pre.VERDICT_NAME)["verdict"], "failed")
        again = pre.evaluate_preregistered(["x"], {"x": _candidate(PASS_OOS)}, _baseline())
        self.assertFalse(pre.write_result(again)["written"])
        self.assertEqual(bv.read_verdict(pre.VERDICT_NAME)["verdict"], "failed")
        self.assertEqual(pre.live_sell_signals(), [])

    def test_无研究产物时run落inconclusive且不联网(self):
        with patch.object(pre, "load_universe_baseline",
                          side_effect=AssertionError("不应拉取行情")):
            r = pre.run()
        self.assertEqual(r["status"], "no_eligible_candidates")
        self.assertTrue(r["written"])
        v = bv.read_verdict(pre.VERDICT_NAME)
        self.assertEqual(v["verdict"], "inconclusive")
        self.assertFalse(v["params"]["oos_consumed"])
        self.assertEqual(pre.live_sell_signals(), [])

    def test_backtest_verdicts接受failed并映射为failed(self):
        bv.write_verdict("tmp_failed", "failed", conclusion="EVO-20261130-1")
        banner = bv.format_verdict_banner(bv.read_verdict("tmp_failed"))
        self.assertEqual(banner["passed_state"], "failed")


class IsolationTests(unittest.TestCase):
    def test_交易路径不读取本模块(self):
        for fname in ("decision_agent.py", "paper_trader.py", "orchestrator.py"):
            text = (AGENTS_DIR / fname).read_text(encoding="utf-8", errors="ignore")
            self.assertNotIn("bearish_shadow_preregistered", text, fname)


if __name__ == "__main__":
    unittest.main()

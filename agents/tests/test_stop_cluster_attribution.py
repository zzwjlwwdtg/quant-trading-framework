"""EVO-20261206-1: 止损时间聚集 + 共同因子归因 (只读研究) 及 postmortem banner."""
import json
import math
import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import stop_gap_research as research
import trade_postmortem as tp


def _days(n, start=date(2026, 1, 5)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _path(days, rets):
    p, out = 100.0, {}
    for d, r in zip(days, rets):
        p *= math.exp(r)
        out[d] = p
    return out


def _market(n=100, seed=7, shock_idx=79):
    """合成行情: 因子独立正态; shock_idx 当天 SPY 大跌 5% (共同冲击)."""
    rng = random.Random(seed)
    days = _days(n)
    f = {k: [rng.gauss(0, 0.01) for _ in days] for k in ("SPY", "QQQX", "DXY", "MKT", "AI", "CAPEX")}
    f["SPY"][shock_idx] = -0.05
    closes = {
        "SPY": _path(days, f["SPY"]),
        "QQQ": _path(days, [a + b for a, b in zip(f["SPY"], f["QQQX"])]),
        "DXY": _path(days, f["DXY"]),
    }
    # 纯 beta 标的: 几乎全由因子驱动
    closes["BETA"] = _path(days, [1.2 * f["SPY"][i] + 0.8 * f["QQQX"][i] + 1.5 * f["MKT"][i]
                                  + rng.gauss(0, 0.0005) for i in range(n)])
    # 个股特异标的: 低 beta, shock 日自身额外暴跌 10%
    idio = [0.3 * f["SPY"][i] + rng.gauss(0, 0.002) for i in range(n)]
    idio[shock_idx] += -0.10
    closes["IDIO"] = _path(days, idio)
    sox = {d: {"MKT": f["MKT"][i], "AI": f["AI"][i], "CAPEX": f["CAPEX"][i]} for i, d in enumerate(days)}
    return days, closes, sox


def _stop(oid, ticker, d, amount=1000.0):
    return {"order_id": oid, "ticker": ticker, "date": d, "amount": amount}


class StopClusterAttributionTests(unittest.TestCase):
    def setUp(self):
        self.days, self.closes, self.sox = _market()

    def test_empty_stops(self):
        r = research.stop_cluster_attribution([], self.closes, self.sox)
        self.assertEqual(r["clusters"], [])
        s = r["summary"]
        self.assertEqual(s["total_stops"], 0)
        self.assertIsNone(s["coverage_full"])
        self.assertIsNone(s["coverage_ok"])
        self.assertIsNone(s["common_dominated_share"])
        self.assertTrue(r["read_only"])
        self.assertFalse(r["trading_authorized"])

    def test_single_stop_cluster_full_attribution(self):
        r = research.stop_cluster_attribution(
            [_stop("1", "US.BETA", self.days[90])], self.closes, self.sox)
        self.assertEqual(len(r["clusters"]), 1)
        c = r["clusters"][0]
        self.assertEqual(c["n_stops"], 1)
        rec = c["stops"][0]
        self.assertEqual(rec["ticker"], "BETA")
        self.assertEqual(rec["status"], "full")
        self.assertEqual(rec["window"], [self.days[88], self.days[90]])
        self.assertAlmostEqual(rec["betas"]["SPY"], 1.2, delta=0.1)
        self.assertEqual(r["summary"]["multi_stop_clusters"], 0)
        self.assertEqual(r["summary"]["coverage_full"], 1.0)
        self.assertTrue(r["summary"]["coverage_ok"])

    def test_common_vs_idiosyncratic_split_and_nav_share(self):
        stops = [_stop("a", "BETA", self.days[80], 3000), _stop("b", "IDIO", self.days[81], 2000)]
        nav = {self.days[79]: 100000.0, self.days[80]: 50000.0}
        r = research.stop_cluster_attribution(stops, self.closes, self.sox, nav)
        self.assertEqual(len(r["clusters"]), 1)
        c = r["clusters"][0]
        self.assertEqual(c["n_stops"], 2)
        self.assertEqual(c["notional_usd"], 5000.0)
        self.assertEqual(c["nav_date"], self.days[79])        # 簇首日之前, 不用当天
        self.assertEqual(c["nav_share"], 0.05)
        by = {s["order_id"]: s for s in c["stops"]}
        self.assertGreater(by["a"]["common_share"], 0.8)
        self.assertTrue(by["a"]["common_dominated"])
        self.assertLess(by["b"]["common_share"], 0.5)
        self.assertFalse(by["b"]["common_dominated"])
        # 实际 = 共同 + 残差
        for s in c["stops"]:
            self.assertAlmostEqual(s["actual_log_return"],
                                   s["common_log_return"] + s["residual_log_return"], places=5)
        self.assertEqual(r["summary"]["common_dominated_share"], 0.5)
        self.assertEqual(r["summary"]["common_dominated_share_multi"], 0.5)
        self.assertEqual(r["summary"]["stops_in_multi_clusters"], 2)

    def test_cluster_window_boundary_and_non_trading_day(self):
        stops = [_stop("1", "BETA", self.days[80]), _stop("2", "BETA", self.days[82]),
                 _stop("3", "BETA", self.days[83])]
        r = research.stop_cluster_attribution(stops, self.closes, self.sox)
        self.assertEqual([c["order_ids"] for c in r["clusters"]], [["1", "2"], ["3"]])
        # 周六止损 → 映射到下周一
        i = next(i for i in range(70, 95) if date.fromisoformat(self.days[i]).weekday() == 0)
        sat = (date.fromisoformat(self.days[i]) - timedelta(days=2)).isoformat()
        r2 = research.stop_cluster_attribution([_stop("s", "BETA", sat)], self.closes, self.sox)
        self.assertEqual(r2["clusters"][0]["stops"][0]["trade_date"], self.days[i])

    def test_factor_missing_degrades_and_lists_reasons(self):
        closes = {k: v for k, v in self.closes.items() if k != "DXY"}
        stops = [_stop("1", "BETA", self.days[80]), _stop("2", "NODATA", self.days[80])]
        r = research.stop_cluster_attribution(stops, closes, None)
        s = r["summary"]
        self.assertEqual(s["attributed_full"], 0)
        self.assertEqual(s["attributed_partial"], 1)
        self.assertEqual(s["coverage_full"], 0.0)
        self.assertEqual(s["coverage_any"], 0.5)
        self.assertFalse(s["coverage_ok"])
        missing = {m["group"] for m in s["factor_missing"][0]["missing"]}
        self.assertEqual(missing, {"dxy", "pca_sox"})
        self.assertEqual(s["uncovered"][0]["order_id"], "2")
        self.assertIn("日 K", s["uncovered"][0]["reason"])

    def test_short_history_and_missing_calendar_and_source_issues(self):
        closes = dict(self.closes)
        closes["NEW"] = {d: v for d, v in self.closes["BETA"].items() if d >= self.days[60]}
        r = research.stop_cluster_attribution(
            [_stop("n", "NEW", self.days[80])], closes, self.sox,
            source_issues=[{"order_id": "x", "ticker": "Q", "reason": "时间缺失"}])
        reasons = [u["reason"] for u in r["summary"]["uncovered"]]
        self.assertEqual(r["summary"]["total_stops"], 2)
        self.assertIn("时间缺失", reasons)
        self.assertTrue(any("估计期有效样本不足" in x for x in reasons))
        r2 = research.stop_cluster_attribution([_stop("1", "BETA", self.days[80])], {}, None)
        self.assertEqual(r2["clusters"], [])
        self.assertIn("SPY", r2["summary"]["uncovered"][0]["reason"])


class StopClusterBannerTests(unittest.TestCase):
    def setUp(self):
        days, closes, sox = _market()
        self.report = research.stop_cluster_attribution(
            [_stop("a", "BETA", days[80]), _stop("b", "IDIO", days[81]),
             _stop("c", "BETA", days[90])], closes, sox)

    def test_banner_states(self):
        b = tp.stop_cluster_banner({"order_id": "a", "tag": "[TRAILING-STOP]"}, report=self.report)
        self.assertEqual(b["status"], "in_cluster")
        self.assertEqual(b["other_stops"], 1)
        self.assertRegex(b["banner_text"], r"^同窗口另有 1 笔止损，共同因子解释 \d+%$")
        single = tp.stop_cluster_banner({"order_id": "c", "tag": "[SOFTWARE-STOP]"}, report=self.report)
        self.assertEqual(single["status"], "single_stop")
        self.assertIsNone(single["banner_text"])
        self.assertEqual(tp.stop_cluster_banner({"order_id": "z", "tag": "[SOFTWARE-STOP]"},
                                                report=self.report)["status"], "not_found")
        self.assertEqual(tp.stop_cluster_banner({"order_id": "a", "tag": "[SELL conf=4]"},
                                                report=self.report)["status"], "not_stop")
        with tempfile.TemporaryDirectory() as td:
            missing = tp.stop_cluster_banner({"order_id": "a", "tag": "[SOFTWARE-STOP]"},
                                             report_path=Path(td) / "none.json")
        self.assertEqual(missing["status"], "report_missing")

    def test_banner_unknown_share(self):
        rep = {"clusters": [{"cluster_id": "C001", "order_ids": ["a", "b"], "n_stops": 2,
                             "common_share_mean": None}]}
        b = tp.stop_cluster_banner({"order_id": "b", "tag": "[SOFTWARE-STOP]"}, report=rep)
        self.assertIn("未知", b["banner_text"])

    def test_review_one_adds_field_only(self):
        good = {"context": {"technical": "t", "news": "n"},
                "reasons": [{"type": "技术面", "reason": f"r{i}", "evidence": "e"} for i in range(5)],
                "limitations": [{"limitation": f"l{i}", "why": "w"} for i in range(3)],
                "hindsight": {"summary": "s", "verdict": "难判断"}}
        sell = {"order_id": "a", "ticker": "US.BETA", "qty": 1, "price": 1,
                "ts": "2026-05-01T14:00:00+00:00", "decision_ts": "2026-05-01T14:00:00+00:00",
                "tag": "[TRAILING-STOP]", "decision": {}}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "stop_cluster_attribution.json").write_text(
                json.dumps(self.report, ensure_ascii=False), encoding="utf-8")
            with patch.object(tp, "OUT_DIR", out), patch.object(tp, "LOGS", out), \
                 patch.object(tp, "news_from_cache", return_value=[]):
                r = tp.review_one(sell, ai=lambda _: (json.dumps(good, ensure_ascii=False), "ok", "Claude", ""),
                                  live_fetch=False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["stop_cluster_banner"]["status"], "in_cluster")
        for key in ("entry_chain", "relative_strength", "research_verdict_banner", "event_direction_banner"):
            self.assertIn(key, r)


if __name__ == "__main__":
    unittest.main()

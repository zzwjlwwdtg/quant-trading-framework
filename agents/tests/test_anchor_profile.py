"""EVO-20261206-2: 尾随止损锚点画像 (只读诊断) 测试."""
import unittest
from datetime import date, timedelta

from trade_postmortem import (anchor_profile_for, compute_anchor_profile,
                              summarize_anchor_profiles)


def _bars(closes, start=date(2026, 1, 5), rng=1.0, vol=100.0):
    out = []
    d = start
    for c in closes:
        out.append({"date": d.isoformat(), "high": c + rng / 2, "low": c - rng / 2,
                    "close": c, "volume": vol})
        d += timedelta(days=1)
    return out


def _d(bars, i):
    return bars[i]["date"]


class AnchorProfileTest(unittest.TestCase):
    def _series(self, tail):
        # 25 根平盘 (ATR≈1) + tail
        return _bars([100.0] * 25 + list(tail))

    def test_spike_anchor(self):
        bars = self._series([103.0, 100.5, 100.0, 99.0])   # 涨 3×ATR, 次日回吐 83%
        p = compute_anchor_profile(bars, _d(bars, 20), _d(bars, 28), 100.0, 98.0)
        self.assertEqual(p["label"], "spike_anchor")
        self.assertEqual(p["anchor_date"], _d(bars, 25))
        self.assertGreaterEqual(p["gain_atr_mult"], 2.0)
        self.assertGreaterEqual(p["next_day_giveback"], 0.5)

    def test_trend_anchor_when_no_giveback(self):
        bars = self._series([103.0, 103.0, 102.0])          # 次日无回吐
        p = compute_anchor_profile(bars, _d(bars, 20), _d(bars, 27), 100.0, 98.0)
        self.assertEqual(p["label"], "trend_anchor")

    def test_threshold_boundary_is_inclusive(self):
        bars = self._series([102.0, 101.0, 100.0])          # 恰好 2×ATR 与 50% 回吐
        p = compute_anchor_profile(bars, _d(bars, 20), _d(bars, 27), 100.0, 98.0)
        self.assertEqual(p["label"], "spike_anchor")

    def test_anchor_is_entry_price_not_yet_moved_up(self):
        bars = self._series([99.0, 98.0])                   # 入场后从未收在建仓价之上
        p = compute_anchor_profile(bars, _d(bars, 25), _d(bars, 26), 100.0, 97.0)
        self.assertEqual(p["label"], "entry_anchor")
        self.assertTrue(p["anchor_is_entry"])
        self.assertEqual(p["anchor_close"], 100.0)

    def test_anchor_on_last_bar_is_unclassified(self):
        bars = self._series([103.0])
        p = compute_anchor_profile(bars, _d(bars, 20), "2099-01-01", 100.0, 98.0)
        self.assertEqual(p["label"], "unclassified")
        self.assertEqual(p["status"], "no_next_day")

    def test_insufficient_history(self):
        bars = _bars([100.0, 103.0, 100.0, 99.0])
        p = compute_anchor_profile(bars, _d(bars, 0), _d(bars, 3), 99.0, 98.0)
        self.assertEqual(p["label"], "unclassified")

    def test_post_exit_returns(self):
        bars = self._series([103.0, 100.5] + [100.0] * 12)
        sell = _d(bars, 28)
        p = compute_anchor_profile(bars, _d(bars, 20), sell, 100.0, 100.0)
        self.assertEqual(set(p["returns_pct"]), {"T+5", "T+10"})

    def test_not_trailing_stop_and_missing_entry(self):
        self.assertEqual(anchor_profile_for({"tag": "[SIGNAL]"}, {}, live_fetch=False)["status"],
                         "not_trailing_stop")
        r = anchor_profile_for({"tag": "[TRAILING-STOP]", "decision_ts": "2026-02-10T15:00:00Z"},
                               {"entry_ts": "missing"}, live_fetch=False)
        self.assertEqual(r["status"], "entry_missing")

    def test_summary_share_and_small_sample(self):
        rows = [{"anchor_profile": {"label": "spike_anchor", "returns_pct": {"T+5": 1.0}}},
                {"anchor_profile": {"label": "trend_anchor", "returns_pct": {"T+5": -1.0}}},
                {"anchor_profile": {"label": "entry_anchor"}},
                {"anchor_profile": {"label": None}}, {}]
        s = summarize_anchor_profiles(rows)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["spike_share"], 0.5)
        row = next(r for r in s["distributions"]["spike_anchor"] if r["horizon"] == "T+5")
        self.assertEqual(row["status"], "样本不足")
        self.assertIsNone(summarize_anchor_profiles([])["spike_share"])


if __name__ == "__main__":
    unittest.main()

"""EVO-20261125-2: 个股 vs 板块 ETF vs SPY 相对强弱复盘注释 — 单元测试.

覆盖:
  - instrument_registry.sector_etf_for: 正常映射 / 退化 / 未注册
  - trade_postmortem.compute_relative_strength: 三类 tag + 退化 + 数据异常
  - trade_postmortem.review_one 包含 relative_strength 块
  - _trade_postmortem.load_relative_strength_index: 读 archive
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import instrument_registry as ir
import trade_postmortem as tp
import _trade_postmortem as _tp


# ── 辅助: 构造 mock yfinance DataFrame ──────────────────────────────────────

def _make_prices_df(sym_prices: dict, start: str = "2026-10-01"):
    """{sym: [close_list]} → 多列 DataFrame, 索引为 Business Day."""
    import pandas as pd
    n = max(len(v) for v in sym_prices.values())
    dates = pd.date_range(start, periods=n, freq="B")
    return pd.DataFrame(
        {sym: (vals + [vals[-1]] * (n - len(vals))) for sym, vals in sym_prices.items()},
        index=dates,
    )


def _make_yf_mock(sym_prices: dict, start: str = "2026-10-01"):
    """返回一个 patch 用的 mock yf, Ticker(sym).history() 返回含 Close 列的 DF."""
    import pandas as pd

    full_df = _make_prices_df(sym_prices, start)

    def _ticker(sym):
        m = MagicMock()
        if sym in full_df.columns:
            prices = list(full_df[sym])
        else:
            prices = [100.0] * len(full_df)
        n = len(prices)
        dates = pd.date_range(start, periods=n, freq="B")
        m.history.return_value = pd.DataFrame({"Close": prices}, index=dates)
        return m

    mock_yf = MagicMock()
    mock_yf.Ticker.side_effect = _ticker
    return mock_yf


# ── 1. instrument_registry.sector_etf_for ───────────────────────────────────

class TestSectorEtfFor(unittest.TestCase):

    def test_semi_equity_maps_to_smh(self):
        self.assertEqual(ir.sector_etf_for("NVDA"), "SMH")
        self.assertEqual(ir.sector_etf_for("US.NVDA"), "SMH")

    def test_nxpi_maps_to_smh(self):
        # EVO-20261125-2 新增 NXPI
        self.assertEqual(ir.sector_etf_for("NXPI"), "SMH")
        self.assertEqual(ir.sector_etf_for("US.NXPI"), "SMH")

    def test_tech_equity_maps_to_qqq(self):
        self.assertEqual(ir.sector_etf_for("MSFT"), "QQQ")
        self.assertEqual(ir.sector_etf_for("TQQQ"), "QQQ")  # leveraged ETF → underlying bucket

    def test_semi_leveraged_etf_maps_to_smh(self):
        self.assertEqual(ir.sector_etf_for("SOXL"), "SMH")
        self.assertEqual(ir.sector_etf_for("SOXS"), "SMH")  # inverse 也归 SMH

    def test_healthcare_equity_maps_to_xlv(self):
        self.assertEqual(ir.sector_etf_for("VST"), "XLV")

    def test_degenerate_sector_etf_itself_returns_none(self):
        # XLV, GLD, SMH, QQQ 本身就是板块 ETF → 退化
        self.assertIsNone(ir.sector_etf_for("XLV"))
        self.assertIsNone(ir.sector_etf_for("GLD"))
        self.assertIsNone(ir.sector_etf_for("US.SMH"))
        self.assertIsNone(ir.sector_etf_for("QQQ"))
        self.assertIsNone(ir.sector_etf_for("IEI"))
        self.assertIsNone(ir.sector_etf_for("TLT"))

    def test_spy_bucket_returns_none(self):
        # SPY 比较基准 = SPY 本身 → 退化
        self.assertIsNone(ir.sector_etf_for("SPY"))
        self.assertIsNone(ir.sector_etf_for("UPRO"))  # 3x SPY → bucket=SPY

    def test_unregistered_ticker_returns_none(self):
        self.assertIsNone(ir.sector_etf_for("ZZUNKNOWN999"))

    def test_nxpi_in_registry(self):
        inst = ir.get("NXPI")
        self.assertIsNotNone(inst)
        self.assertEqual(inst.sector_bucket, "SMH")
        self.assertEqual(inst.canonical, "US.NXPI")


# ── 2. trade_postmortem.compute_relative_strength ───────────────────────────

class TestComputeRelativeStrength(unittest.TestCase):

    # T-0 = 2026-10-24 (Business Day, 24 business days after 2026-10-01)
    _STOP_TS = datetime(2026, 10, 24, 20, 0, 0, tzinfo=timezone.utc)

    def _run(self, sym_prices: dict, ticker: str = "NVDA") -> dict:
        mock_yf = _make_yf_mock(sym_prices)
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            # pandas は実際に使うのでimport不要
            return tp.compute_relative_strength(ticker, self._STOP_TS)

    def test_tag3_stock_fails_sector_ok(self):
        """个股独立失败板块仍强: sector ≈ SPY, stock 大跌."""
        # 25 日数据: stock 下跌约 14%, sector/SPY 均 flat
        n = 25
        stock   = [100.0 * (1 - 0.006 * i) for i in range(n)]  # -14%
        sector  = [100.0] * n
        spy_prices = [100.0] * n
        result = self._run({"NVDA": stock, "SMH": sector, "SPY": spy_prices})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tag"], "个股独立失败板块仍强")
        t0 = result["checkpoints"]["T-0"]
        self.assertLess(t0["stock_vs_sector"], -3.0)
        self.assertGreater(t0["sector_vs_spy"], -3.0)

    def test_tag2_both_track_sector_underperform_spy(self):
        """个股和板块一起输SPY: stock ≈ sector, 两者都跑输 SPY."""
        n = 25
        # sector 和 stock 一起跌 10%, SPY flat
        stock  = [100.0 * (1 - 0.004 * i) for i in range(n)]
        sector = [100.0 * (1 - 0.004 * i) for i in range(n)]
        spy_prices = [100.0] * n
        result = self._run({"NVDA": stock, "SMH": sector, "SPY": spy_prices})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tag"], "个股和板块一起输SPY")
        t0 = result["checkpoints"]["T-0"]
        self.assertLess(t0["sector_vs_spy"], -3.0)
        self.assertLess(abs(t0["stock_vs_sector"]), 3.0)

    def test_tag1_stock_underperforms_sector_and_sector_underperforms_spy(self):
        """个股跑输板块>板块跑输SPY: sector 跑输 SPY, stock 进一步跑输 sector."""
        n = 25
        # sector 跌 8% vs SPY; stock 再多跌 10% vs sector
        spy_prices = [100.0] * n
        sector  = [100.0 * (1 - 0.0032 * i) for i in range(n)]  # -7.7%
        # stock = sector * (1 - 10% over 25 days)
        stock   = [100.0 * (1 - 0.0032 * i) * (1 - 0.004 * i) for i in range(n)]
        result = self._run({"NVDA": stock, "SMH": sector, "SPY": spy_prices})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tag"], "个股跑输板块>板块跑输SPY")
        t0 = result["checkpoints"]["T-0"]
        self.assertLess(t0["stock_vs_sector"], -3.0)
        self.assertLess(t0["sector_vs_spy"], -3.0)

    def test_no_significant_underperformance(self):
        """无显著跑输: stock/sector/SPY 几乎同步小幅波动."""
        n = 25
        base = [100.0 * (1 - 0.001 * i) for i in range(n)]  # 均匀小跌 ~2.4%
        result = self._run({"NVDA": base, "SMH": base, "SPY": base})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tag"], "未显著跑输")

    def test_degenerate_ticker_returns_skipped(self):
        """XLV 退化 → skipped."""
        result = tp.compute_relative_strength("US.XLV", self._STOP_TS)
        self.assertEqual(result["status"], "skipped")
        self.assertTrue(result["read_only"])
        self.assertEqual(result["proposal"], "EVO-20261125-2")

    def test_empty_dataframe_returns_skipped(self):
        """yfinance 返回空 DataFrame → skipped."""
        import pandas as pd
        empty_df = pd.DataFrame({"Close": []})
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = empty_df
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = tp.compute_relative_strength("NVDA", self._STOP_TS)
        self.assertEqual(result["status"], "skipped")

    def test_yfinance_exception_returns_error(self):
        """yfinance 抛出异常 → status=error."""
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.side_effect = RuntimeError("network error")
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = tp.compute_relative_strength("NVDA", self._STOP_TS)
        self.assertEqual(result["status"], "error")
        self.assertIn("network error", result["reason"])

    def test_checkpoints_structure(self):
        """checkpoints 有 T-20/T-10/T-5/T-0, 每个都有 stock_vs_sector + sector_vs_spy."""
        n = 25
        flat = [100.0] * n
        result = self._run({"NVDA": flat, "SMH": flat, "SPY": flat})
        self.assertEqual(result["status"], "ok")
        for label in ("T-20", "T-10", "T-5", "T-0"):
            self.assertIn(label, result["checkpoints"])
            cp = result["checkpoints"][label]
            for key in ("date", "stock_cum_pct", "sector_cum_pct", "spy_cum_pct",
                        "stock_vs_sector", "sector_vs_spy", "actual_days_before_t0"):
                self.assertIn(key, cp, f"{label}.{key} missing")
        # T-20 anchor: cum = 0 (all three)
        t20 = result["checkpoints"]["T-20"]
        self.assertEqual(t20["stock_cum_pct"], 0.0)
        self.assertEqual(t20["sector_cum_pct"], 0.0)
        self.assertEqual(t20["spy_cum_pct"], 0.0)

    def test_read_only_and_proposal_markers(self):
        """返回值必须有 read_only=True, proposal=EVO-20261125-2."""
        n = 25
        flat = [100.0] * n
        result = self._run({"NVDA": flat, "SMH": flat, "SPY": flat})
        self.assertTrue(result["read_only"])
        self.assertEqual(result["proposal"], "EVO-20261125-2")

    def test_unregistered_ticker_returns_skipped(self):
        """未注册 ticker → sector_etf_for 返回 None → skipped."""
        result = tp.compute_relative_strength("ZZUNKNOWN999", self._STOP_TS)
        self.assertEqual(result["status"], "skipped")


# ── 3. trade_postmortem.review_one 包含 relative_strength 块 ─────────────────

GOOD_AI = {
    "context": {"technical": "t", "news": "n"},
    "reasons": [{"type": "技术面", "reason": f"r{i}", "evidence": "e"} for i in range(4)]
               + [{"type": "消息面", "reason": "r4", "evidence": "e"}],
    "limitations": [{"limitation": f"l{i}", "why": "w"} for i in range(3)],
    "hindsight": {"summary": "反弹", "verdict": "不合理"},
}


class TestReviewOneIncludesRS(unittest.TestCase):

    def test_live_fetch_true_includes_rs(self):
        """live_fetch=True 时 review_one 输出包含 relative_strength 块."""
        sell = {
            "order_id": "88", "ticker": "US.NVDA",
            "qty": 100, "price": 50.0,
            "ts": "2026-10-24T20:00:00+00:00",
            "decision_ts": "2026-10-24T20:00:00+00:00",
            "tag": "[TRAILING-STOP]", "decision": {},
        }
        fake_rs = {"proposal": "EVO-20261125-2", "read_only": True,
                   "status": "ok", "tag": "个股独立失败板块仍强"}

        def ai(_):
            return (json.dumps(GOOD_AI, ensure_ascii=False), "ok", "Claude", "")

        td = Path(tempfile.mkdtemp())
        with patch.object(tp, "LOGS", td), \
             patch.object(tp, "SIGNALS", td), \
             patch.object(tp, "news_from_cache", return_value=[]), \
             patch.object(tp, "closes_after", return_value=[]), \
             patch.object(tp, "collect_news_structured_for",
                          return_value={"items": [], "fetched": 0, "fallback": None}), \
             patch.object(tp, "compute_relative_strength", return_value=fake_rs):
            r = tp.review_one(sell, ai=ai, live_fetch=True)

        self.assertIn("relative_strength", r)
        rs = r["relative_strength"]
        self.assertTrue(rs["read_only"])
        self.assertEqual(rs["proposal"], "EVO-20261125-2")
        self.assertEqual(rs["tag"], "个股独立失败板块仍强")

    def test_live_fetch_false_rs_skipped(self):
        """live_fetch=False 时 relative_strength.status = skipped."""
        sell = {
            "order_id": "89", "ticker": "US.NVDA",
            "qty": 100, "price": 50.0,
            "ts": "2026-10-24T20:00:00+00:00",
            "decision_ts": "2026-10-24T20:00:00+00:00",
            "tag": "[TRAILING-STOP]", "decision": {},
        }

        def ai(_):
            return (json.dumps(GOOD_AI, ensure_ascii=False), "ok", "Claude", "")

        td = Path(tempfile.mkdtemp())
        with patch.object(tp, "LOGS", td), \
             patch.object(tp, "SIGNALS", td), \
             patch.object(tp, "news_from_cache", return_value=[]), \
             patch.object(tp, "collect_news_structured_for") as mock_cns, \
             patch.object(tp, "compute_relative_strength") as mock_rs:
            r = tp.review_one(sell, ai=ai, live_fetch=False)

        mock_rs.assert_not_called()
        self.assertIn("relative_strength", r)
        self.assertEqual(r["relative_strength"]["status"], "skipped")
        self.assertEqual(r["relative_strength"]["reason"], "live_fetch=False")


# ── 4. _trade_postmortem.load_relative_strength_index ───────────────────────

class TestLoadRelativeStrengthIndex(unittest.TestCase):

    def test_index_built_from_archive(self):
        """archive.jsonl に RS 付き record があれば order_id でインデックス."""
        td = Path(tempfile.mkdtemp())
        archive = td / "archive.jsonl"
        records = [
            {"order_id": "101", "ticker": "US.NVDA",
             "relative_strength": {"proposal": "EVO-20261125-2", "status": "ok",
                                   "tag": "个股独立失败板块仍强"}},
            {"order_id": "102", "ticker": "US.XLV",
             "relative_strength": {"proposal": "EVO-20261125-2", "status": "skipped"}},
            {"order_id": "103", "ticker": "US.TQQQ"},  # RS 없음
        ]
        archive.write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )
        idx = _tp.load_relative_strength_index(archive)
        self.assertIn("101", idx)
        self.assertIn("102", idx)
        self.assertNotIn("103", idx)   # RS フィールドなし → インデックス不入
        self.assertEqual(idx["101"]["tag"], "个股独立失败板块仍强")

    def test_missing_archive_returns_empty(self):
        td = Path(tempfile.mkdtemp())
        idx = _tp.load_relative_strength_index(td / "nonexistent.jsonl")
        self.assertEqual(idx, {})


# ── 5. _trade_postmortem.backfill_relative_strength ─────────────────────────

class TestBackfillRelativeStrength(unittest.TestCase):

    def test_backfill_writes_verdict_file(self):
        """backfill 对 archive 中的 STOP 事件批量处理, 输出 verdict JSON."""
        td = Path(tempfile.mkdtemp())
        archive = td / "archive.jsonl"
        # 2 笔 STOP 事件, 1 笔 NON-STOP
        records = [
            {"order_id": "201", "ticker": "US.NVDA",
             "ts": "2026-10-24T20:00:00+00:00",
             "tag": "[TRAILING-STOP from $55]",
             "analysis": {"hindsight": {"verdict": "不合理"}}},
            {"order_id": "202", "ticker": "US.TQQQ",
             "ts": "2026-10-20T20:00:00+00:00",
             "tag": "[SOFTWARE-STOP trigger]",
             "analysis": {"hindsight": {"verdict": "合理"}}},
            {"order_id": "203", "ticker": "US.GLD",
             "ts": "2026-10-18T14:00:00+00:00",
             "tag": "[REBALANCE drift]",    # 非 STOP → 不入统计
             "analysis": {}},
        ]
        archive.write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )
        out_file = td / "rs_backfill_test.json"

        # compute_relative_strength をモックして実際の yfinance を呼ばない
        fake_rs_nvda = {"proposal": "EVO-20261125-2", "read_only": True,
                        "status": "ok", "ticker": "NVDA", "sector_etf": "SMH",
                        "tag": "个股独立失败板块仍强",
                        "checkpoints": {"T-0": {"stock_vs_sector": -8.0, "sector_vs_spy": 0.5}}}
        fake_rs_tqqq = {"proposal": "EVO-20261125-2", "read_only": True,
                        "status": "ok", "ticker": "TQQQ", "sector_etf": "QQQ",
                        "tag": "个股和板块一起输SPY",
                        "checkpoints": {"T-0": {"stock_vs_sector": -1.0, "sector_vs_spy": -6.0}}}

        def mock_rs(ticker, stop_ts):
            if "NVDA" in ticker:
                return fake_rs_nvda
            if "TQQQ" in ticker:
                return fake_rs_tqqq
            return {"status": "skipped"}

        with patch("trade_postmortem.compute_relative_strength", side_effect=mock_rs):
            result = _tp.backfill_relative_strength(archive_path=archive, out_path=out_file)

        self.assertTrue(out_file.exists())
        saved = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["proposal"], "EVO-20261125-2")
        self.assertTrue(saved["read_only"])
        self.assertEqual(saved["sample"]["n_stops_found"], 2)  # GLD 非 STOP 不计入
        self.assertEqual(saved["sample"]["n_rs_ok"], 2)
        self.assertIn("个股独立失败板块仍强", saved["tag_distribution"])
        self.assertIn("个股和板块一起输SPY", saved["tag_distribution"])
        # hindsight 交叉
        self.assertIn("个股独立失败板块仍强", saved["hindsight_by_tag"])
        self.assertEqual(saved["hindsight_by_tag"]["个股独立失败板块仍强"]["不合理"], 1)


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )

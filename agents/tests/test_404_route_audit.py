"""EVO-20261126-1 (2026-11-29): 核验日股/台股 404 修复的运行版本和残余调用链.

验证计划覆盖:
  · classify_fetch_error  — routing_error / transient / not_found / unknown 分类
  · record_fetch_error    — 路由错误走 record_routing_error，暂时性故障不计入 miss_days
  · audit_yahoo_route     — 只读路由审计（不发任何网络请求）
  · exchange_for          — 市场推断: registry > 格式推断
  · TRANSIENT_STATUS_CODES 常量存在性
  · 其他市场路由未改变（EVO-20261122-2 regression）

设计原则 (EVO-20261126-1):
  - 以可控的成功/404/暂时性故障响应验证状态记录及路由行为
  - 无法重现时保留 unknown 状态，不将问题标记为已解决
  - 单次 404 本身不能证明标的无效或数据供应商不可用
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import _data_source_health as dsh
import data_feeds as df
import instrument_registry as ir


# ─────────────────────────────────────────────────────────────────────────────
# TRANSIENT_STATUS_CODES 常量
# ─────────────────────────────────────────────────────────────────────────────

class TransientStatusCodeConstantTests(unittest.TestCase):

    def test_constant_exported(self):
        self.assertTrue(hasattr(dsh, "TRANSIENT_STATUS_CODES"))

    def test_all_expected_codes_present(self):
        for code in (429, 500, 502, 503, 504):
            self.assertIn(code, dsh.TRANSIENT_STATUS_CODES, f"{code} 应在 TRANSIENT_STATUS_CODES")

    def test_404_not_transient(self):
        """404 是明确 not_found，语义不同于暂时性故障."""
        self.assertNotIn(404, dsh.TRANSIENT_STATUS_CODES)


# ─────────────────────────────────────────────────────────────────────────────
# classify_fetch_error — 只读分类，不写文件
# ─────────────────────────────────────────────────────────────────────────────

class ClassifyFetchErrorTests(unittest.TestCase):
    """验证错误分类函数，确保四种情形覆盖完整."""

    def test_non_us_to_yahoo_is_routing_error(self):
        """3688.T / 6488.TW 被路由到 Yahoo → routing_error（regression 核验）."""
        for sym in ("3688.T", "6488.TW", "JP.3688", "TW.6488", "00700.HK"):
            with self.subTest(sym=sym):
                info = dsh.classify_fetch_error(sym, routed_to="yahoo", http_status=404)
                self.assertEqual(info["error_type"], "routing_error", sym)
                self.assertFalse(info["safe_for_yahoo"], sym)

    def test_transient_5xx_classified_as_transient(self):
        """5xx 错误不应计入连续失败天数."""
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                info = dsh.classify_fetch_error("SPY", routed_to="yahoo", http_status=status)
                self.assertEqual(info["error_type"], "transient", f"HTTP {status}")

    def test_rate_limit_429_is_transient(self):
        """429 Too Many Requests 属于暂时性限速，不计入连续失败."""
        info = dsh.classify_fetch_error("TQQQ", routed_to="yahoo", http_status=429)
        self.assertEqual(info["error_type"], "transient")

    def test_us_ticker_404_is_not_found(self):
        """美股符号 404 → not_found，不是路由错误."""
        info = dsh.classify_fetch_error("NONEXISTENT_ZZZ", routed_to="yahoo", http_status=404)
        self.assertEqual(info["error_type"], "not_found")
        self.assertTrue(info["safe_for_yahoo"])

    def test_no_status_code_is_unknown(self):
        """状态码缺失时保留 unknown，不强制标记为已解决."""
        info = dsh.classify_fetch_error("SPY", routed_to="yahoo", http_status=None)
        self.assertEqual(info["error_type"], "unknown")

    def test_routing_error_takes_precedence_over_404(self):
        """路由错误优先于 not_found：非美符号送到 Yahoo，无论状态码如何都是 routing_error."""
        info = dsh.classify_fetch_error("3688.T", routed_to="yahoo", http_status=404)
        self.assertEqual(info["error_type"], "routing_error")

    def test_us_ticker_no_routing_error(self):
        """美股符号不产生 routing_error."""
        for sym in ("NVDA", "TQQQ", "^VIX", "BTC-USD"):
            with self.subTest(sym=sym):
                info = dsh.classify_fetch_error(sym, routed_to="yahoo", http_status=404)
                self.assertNotEqual(info["error_type"], "routing_error", sym)


# ─────────────────────────────────────────────────────────────────────────────
# record_fetch_error — 状态文件写入路径验证
# ─────────────────────────────────────────────────────────────────────────────

class RecordFetchErrorTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = Path(self.tmp) / "retired_symbols.json"
        self._patch = patch.object(dsh, "_retired_state_path", return_value=self.path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _now(self) -> datetime:
        return datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)

    def test_routing_error_writes_retired_symbols(self):
        """非美市场符号路由到 Yahoo → 写入 retired_symbols.json (threshold=1)."""
        result = dsh.record_fetch_error(
            "3688.T", http_status=404, routed_to="yahoo", now=self._now(), path=self.path,
        )
        self.assertEqual(result["error_type"], "routing_error")
        self.assertTrue(self.path.exists(), "retired_symbols.json 应被写入")
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIn("3688.T", state["symbols"])
        self.assertIn("routing_error", state["symbols"]["3688.T"]["reason"])

    def test_6488_tw_routing_error_recorded(self):
        """6488.TW regression — 路由错误应被记录."""
        result = dsh.record_fetch_error(
            "6488.TW", http_status=404, routed_to="yahoo", now=self._now(), path=self.path,
        )
        self.assertEqual(result["error_type"], "routing_error")
        self.assertTrue(dsh.is_retired("6488.TW", self.path))

    def test_transient_5xx_does_not_write_state(self):
        """暂时性故障（5xx/429）不写入状态文件，不累积 miss_days."""
        for status in (500, 503, 429):
            with self.subTest(status=status):
                p = Path(self.tmp) / f"retired_{status}.json"
                result = dsh.record_fetch_error(
                    "SPY", http_status=status, routed_to="yahoo", now=self._now(), path=p,
                )
                self.assertEqual(result["error_type"], "transient")
                self.assertIsNone(result["miss_days"],
                                   f"HTTP {status} 不应计入 miss_days")
                self.assertFalse(result["newly_retired"])
                self.assertFalse(p.exists(), f"HTTP {status} 不应写入状态文件")

    def test_us_404_records_miss_not_routing_error(self):
        """美股符号 404 → 记录 miss，累积 miss_days，不混淆为路由错误."""
        result = dsh.record_fetch_error(
            "NONEXISTENT_ZZZ", http_status=404, routed_to="yahoo",
            now=self._now(), path=self.path,
        )
        self.assertEqual(result["error_type"], "not_found")
        self.assertGreaterEqual(result["miss_days"], 1)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        entry = state["symbols"].get("NONEXISTENT_ZZZ", {})
        self.assertNotIn("routing_error", entry.get("reason", ""),
                          "美股 404 不应被标记为 routing_error")

    def test_unknown_error_records_miss_with_prefix(self):
        """状态码未知 → 记录 miss，reason 携带 unknown: 前缀，不标记为已解决."""
        result = dsh.record_fetch_error(
            "GLD", http_status=None, routed_to="yahoo",
            now=self._now(), path=self.path,
        )
        self.assertEqual(result["error_type"], "unknown")
        self.assertGreaterEqual(result["miss_days"], 1)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        entry = state["symbols"].get("GLD", {})
        self.assertIn("unknown", entry.get("reason", ""),
                       "unknown 错误的 reason 应含 'unknown' 前缀")

    def test_success_clears_miss_days(self):
        """成功拉取后 miss_days 归零（通过 record_fetch_result 验证路径完整性）."""
        # 先记一次失败
        dsh.record_fetch_error(
            "TQQQ", http_status=404, routed_to="yahoo", now=self._now(), path=self.path,
        )
        # 再记一次成功
        ok_result = dsh.record_fetch_result("TQQQ", ok=True, now=self._now(), path=self.path)
        self.assertEqual(ok_result["status"], "ok")
        self.assertEqual(ok_result["miss_days"], 0)


# ─────────────────────────────────────────────────────────────────────────────
# data_feeds.audit_yahoo_route — 只读路由审计
# ─────────────────────────────────────────────────────────────────────────────

class AuditYahooRouteTests(unittest.TestCase):

    def test_us_tickers_no_issues(self):
        """美股符号 audit: safe=True, source=yahoo, issues 空."""
        for sym in ("NVDA", "TQQQ", "SPY", "^VIX", "BTC-USD", "GLD"):
            with self.subTest(sym=sym):
                info = df.audit_yahoo_route(sym)
                self.assertTrue(info["safe_for_yahoo"], sym)
                self.assertEqual(info["source"], "yahoo", sym)
                self.assertEqual(info["issues"], [], sym)

    def test_jp_ticker_has_issues(self):
        """3688.T regression: audit 应报告路由问题."""
        info = df.audit_yahoo_route("3688.T")
        self.assertFalse(info["safe_for_yahoo"])
        self.assertEqual(info["source"], "moomoo")
        self.assertGreater(len(info["issues"]), 0)
        self.assertEqual(info["market"], "JP")

    def test_tw_ticker_has_issues(self):
        """6488.TW regression: audit 应报告路由问题."""
        info = df.audit_yahoo_route("6488.TW")
        self.assertFalse(info["safe_for_yahoo"])
        self.assertEqual(info["source"], "moomoo")
        self.assertGreater(len(info["issues"]), 0)
        self.assertEqual(info["market"], "TW")

    def test_hk_ticker_has_issues(self):
        info = df.audit_yahoo_route("00700.HK")
        self.assertFalse(info["safe_for_yahoo"])
        self.assertEqual(info["source"], "moomoo")

    def test_opend_prefix_has_issues(self):
        """已带 openD 前缀的非美符号也应报告路由问题."""
        info = df.audit_yahoo_route("JP.3688")
        self.assertFalse(info["safe_for_yahoo"])
        self.assertEqual(info["source"], "moomoo")

    def test_audit_does_not_make_network_requests(self):
        """audit_yahoo_route 是纯本地函数，不应触发任何 HTTP 请求."""
        import urllib.request
        with patch.object(urllib.request, "urlopen",
                          side_effect=AssertionError("audit_yahoo_route 不应发 HTTP 请求")):
            with patch("yfinance.Ticker",
                       side_effect=AssertionError("audit_yahoo_route 不应调用 yfinance")):
                info = df.audit_yahoo_route("3688.T")
        self.assertIsNotNone(info)

    def test_audit_result_has_required_keys(self):
        """audit_yahoo_route 返回值结构完整."""
        info = df.audit_yahoo_route("SOXL")
        for key in ("ticker", "safe_for_yahoo", "source", "market", "issues"):
            self.assertIn(key, info, f"缺少字段 {key}")


# ─────────────────────────────────────────────────────────────────────────────
# instrument_registry.exchange_for — 市场推断
# ─────────────────────────────────────────────────────────────────────────────

class ExchangeForTests(unittest.TestCase):

    def test_registered_us_tickers_return_us(self):
        for sym in ("SOXL", "US.TQQQ", "NVDA", "GLD", "US.SOXL"):
            with self.subTest(sym=sym):
                self.assertEqual(ir.exchange_for(sym), "US", sym)

    def test_jp_format_returns_jp(self):
        self.assertEqual(ir.exchange_for("3688.T"), "JP")
        self.assertEqual(ir.exchange_for("JP.3688"), "JP")
        self.assertEqual(ir.exchange_for("6762.T"), "JP")

    def test_tw_format_returns_tw(self):
        self.assertEqual(ir.exchange_for("6488.TW"), "TW")
        self.assertEqual(ir.exchange_for("TW.6488"), "TW")
        self.assertEqual(ir.exchange_for("2330.TW"), "TW")

    def test_hk_format_returns_hk(self):
        self.assertEqual(ir.exchange_for("00700.HK"), "HK")
        self.assertEqual(ir.exchange_for("HK.00700"), "HK")

    def test_cn_format_returns_market(self):
        self.assertEqual(ir.exchange_for("600000.SS"), "SH")
        self.assertEqual(ir.exchange_for("SH.600000"), "SH")
        self.assertEqual(ir.exchange_for("000001.SZ"), "SZ")

    def test_kr_format_returns_kr(self):
        self.assertEqual(ir.exchange_for("005930.KS"), "KR")
        self.assertEqual(ir.exchange_for("293490.KQ"), "KR")

    def test_au_format_returns_au(self):
        self.assertEqual(ir.exchange_for("BHP.AX"), "AU")

    def test_empty_returns_unknown(self):
        self.assertEqual(ir.exchange_for(""), "UNKNOWN")

    def test_registered_tickers_use_registry_exchange_field(self):
        """注册过的标的通过 registry.exchange 字段返回（registry 优先于格式推断）."""
        inst = ir.get("US.SOXL")
        self.assertEqual(inst.exchange, "US")
        self.assertEqual(ir.exchange_for("SOXL"), "US")
        self.assertEqual(ir.exchange_for("US.SOXL"), "US")

    def test_regression_3688_T_not_classified_us(self):
        """3688.T 不能被归类为 US（regression）."""
        result = ir.exchange_for("3688.T")
        self.assertNotEqual(result, "US",
                             "3688.T 是日本股票，不能被归类为 US 市场")
        self.assertEqual(result, "JP")

    def test_regression_6488_TW_not_classified_us(self):
        """6488.TW 不能被归类为 US（regression）."""
        result = ir.exchange_for("6488.TW")
        self.assertNotEqual(result, "US",
                             "6488.TW 是台湾股票，不能被归类为 US 市场")
        self.assertEqual(result, "TW")


# ─────────────────────────────────────────────────────────────────────────────
# regression: EVO-20261122-2 其他市场路由未改变
# ─────────────────────────────────────────────────────────────────────────────

class OtherMarketRouteRegressionTests(unittest.TestCase):
    """EVO-20261126-1 验证计划: 确认已合并修复（EVO-20261122-2）的路由未发生退化."""

    def test_us_etf_routes_unchanged(self):
        """US ETF/Index 仍然路由到 yahoo，EVO-20261122-2 修复未破坏美股路由."""
        for sym in ("TQQQ", "SOXL", "GLD", "SPY", "QQQ", "^VIX", "BTC-USD", "CL=F"):
            with self.subTest(sym=sym):
                self.assertEqual(df.get_datasource_for(sym), "yahoo", sym)
                self.assertTrue(df.is_yahoo_safe(sym), sym)

    def test_jp_routes_unchanged(self):
        """JP 市场符号仍然路由到 moomoo (3688.T / 6762.T regression)."""
        for sym in ("3688.T", "6762.T", "7203.T", "JP.3688"):
            with self.subTest(sym=sym):
                self.assertEqual(df.get_datasource_for(sym), "moomoo", sym)
                self.assertFalse(df.is_yahoo_safe(sym), sym)

    def test_tw_routes_unchanged(self):
        """TW 市场符号仍然路由到 moomoo (6488.TW regression)."""
        for sym in ("6488.TW", "2330.TW", "TW.6488"):
            with self.subTest(sym=sym):
                self.assertEqual(df.get_datasource_for(sym), "moomoo", sym)
                self.assertFalse(df.is_yahoo_safe(sym), sym)

    def test_hk_routes_unchanged(self):
        for sym in ("00700.HK", "9988.HK", "HK.00700"):
            with self.subTest(sym=sym):
                self.assertEqual(df.get_datasource_for(sym), "moomoo", sym)

    def test_cn_routes_unchanged(self):
        for sym in ("600000.SS", "000001.SZ", "SH.600000", "SZ.000001"):
            with self.subTest(sym=sym):
                self.assertEqual(df.get_datasource_for(sym), "moomoo", sym)

    def test_registry_normalize_regression(self):
        """instrument_registry.normalize 对 JP/TW 格式推断未退化."""
        self.assertEqual(ir.normalize("3688.T"), "JP.3688")
        self.assertEqual(ir.normalize("6488.TW"), "TW.6488")
        self.assertFalse(ir.normalize("6488.TW").startswith("US."),
                          "6488.TW 不应归类为 US（regression）")


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )

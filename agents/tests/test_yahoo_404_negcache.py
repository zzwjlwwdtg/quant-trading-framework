"""EVO-20261210-1: 台湾上柜后缀映射 + Yahoo 404 负缓存 (24h, 落盘)."""
import json
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import data_feeds as df
import _data_source_health as dsh
import instrument_registry as ir


class ResolveYahooSymbolTests(unittest.TestCase):

    def test_tw_board_suffix(self):
        self.assertEqual(ir.resolve_yahoo_symbol("6488")["symbol"], "6488.TWO")
        self.assertEqual(ir.resolve_yahoo_symbol("6488.TW")["symbol"], "6488.TWO")
        self.assertEqual(ir.resolve_yahoo_symbol("TW.6488")["symbol"], "6488.TWO")
        self.assertEqual(ir.resolve_yahoo_symbol("2330")["symbol"], "2330.TW")
        self.assertEqual(ir.resolve_yahoo_symbol("2330.TW")["exchange"], "TW")

    def test_jp_3688_marked_unavailable(self):
        for s in ("3688.T", "JP.3688"):
            r = ir.resolve_yahoo_symbol(s)
            self.assertEqual(r["status"], "unavailable", s)
            self.assertIsNone(r["symbol"])

    def test_other_symbols(self):
        self.assertEqual(ir.resolve_yahoo_symbol("6762.T")["symbol"], "6762.T")
        self.assertEqual(ir.resolve_yahoo_symbol("nvda")["symbol"], "NVDA")
        self.assertEqual(ir.resolve_yahoo_symbol("1234")["status"], "unknown")
        self.assertEqual(ir.resolve_yahoo_symbol("")["status"], "unknown")


class NegCacheTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for p in (patch.object(df, "YAHOO_404_CACHE_PATH", Path(self.tmp) / "c.json"),
                  patch.object(df, "_BLOCKED_SEEN", set()),
                  patch.object(dsh, "ROUTING_EVENTS_PATH", Path(self.tmp) / "ev.jsonl"),
                  patch.object(dsh, "_retired_state_path",
                               return_value=Path(self.tmp) / "retired.json")):
            p.start()
            self.addCleanup(p.stop)

    def test_ttl_and_first_flag(self):
        self.assertFalse(df.yahoo_404_cached("ZZZZ", now=1000))
        self.assertTrue(df.record_yahoo_404("zzzz", now=1000))       # 首次
        self.assertFalse(df.record_yahoo_404("ZZZZ", now=1100))      # 重复不再算首次
        self.assertTrue(df.yahoo_404_cached("ZZZZ", now=1000 + 86399))
        self.assertFalse(df.yahoo_404_cached("ZZZZ", now=1000 + 86400 + 200))

    def test_persisted_to_disk(self):
        df.record_yahoo_404("ZZZZ")
        data = json.loads(df.YAHOO_404_CACHE_PATH.read_text(encoding="utf-8"))
        self.assertIn("ZZZZ", data)

    def test_second_request_within_24h_not_sent(self):
        """mock Yahoo 404: 第一次请求触发 404 日志 → 登记; 之后同符号不再创建 Ticker."""
        dsh.install_yahoo_404_hook()
        msg = ('HTTP Error 404: {"quoteSummary":{"error":{"description":'
               '"Quote not found for symbol: ZZZZ"}}}')
        with patch("yfinance.Ticker") as ticker:
            self.assertIsNotNone(df.safe_yf_ticker("ZZZZ", caller="t"))
            with self.assertLogs("yfinance", level="ERROR"):
                logging.getLogger("yfinance").error(msg)
            for _ in range(3):
                self.assertIsNone(df.safe_yf_ticker("ZZZZ", caller="t"))
        self.assertEqual(ticker.call_count, 1)

    def test_filter_skips_unknown_symbol(self):
        dsh.install_yahoo_404_hook()
        with self.assertLogs("yfinance", level="ERROR"):
            logging.getLogger("yfinance").error("HTTP Error 404: no symbol here")
        self.assertFalse(df.YAHOO_404_CACHE_PATH.exists())


class PeerPeLabelTests(unittest.TestCase):

    def test_registry_skip_no_yahoo_request(self):
        import webui
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "supply_chain_TDK.json").write_text(
            json.dumps({"peers": [{"ticker": "6488"}, {"ticker": "3688.T"}]}),
            encoding="utf-8")
        with patch.object(webui, "_WEBUI_CACHE_DIR", tmp), \
             patch("data_feeds.peer_valuation_info") as call:
            out = webui._fetch_peer_median_pe("TDK")
        call.assert_not_called()
        self.assertEqual(out["skipped"], {"unsupported": 2})
        self.assertEqual(out["skipped_detail"], {"3688.T": "数据源无此符号"})


if __name__ == "__main__":
    unittest.main()

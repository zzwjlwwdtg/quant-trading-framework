"""EVO-20261217-2: 复盘新闻按相关度分层 (direct / proxy / market), 只读诊断."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import option_flow
import trade_postmortem as tp

PROXY = {"TQQQ": [{"source": "QQQ"}, {"source": "NVDA"}], "XLV": [{"source": "IHI"}]}
SELL = {"ticker": "US.MSFT", "qty": 1, "price": 1.0, "decision_ts": "2026-10-07T15:00:00Z",
        "tag": "[SOFTWARE-STOP]", "order_id": "o1"}


class NewsTiers(unittest.TestCase):
    def test_tiers_msft_xlv_tqqq(self):
        with patch.object(option_flow, "POSITION_PROXY_MAP", PROXY):
            self.assertEqual(tp.news_symbol_tiers("US.MSFT"),
                             {"MSFT": "direct", "QQQ": "market", "SPY": "market"})
            t = tp.news_symbol_tiers("XLV")
            self.assertEqual((t["XLV"], t["IHI"], t["SPY"]), ("direct", "proxy", "market"))
            t = tp.news_symbol_tiers("US.TQQQ")
            self.assertEqual((t["TQQQ"], t["NVDA"]), ("direct", "proxy"))
            self.assertEqual(t["QQQ"], "proxy")   # 代理映射优先于大盘, 不抬升为 direct

    def test_qqq_itself_is_direct(self):
        self.assertEqual(tp.news_symbol_tiers("QQQ")["QQQ"], "direct")

    def test_rss_items_carry_tier(self):
        t = datetime(2026, 10, 7, 15, 0, tzinfo=timezone.utc)
        pub = "Wed, 07 Oct 2026 12:00:00 +0000"

        def fake(sym):
            return [{"pubDate": pub, "title": f"news-{sym}"}]

        with patch.object(option_flow, "POSITION_PROXY_MAP", PROXY), \
                patch("news_analyzer.fetch_yahoo_rss", fake):
            out = tp.news_from_rss("US.TQQQ", t)
        by = {n["source_symbol"]: n["relevance_tier"] for n in out}
        self.assertEqual(by, {"TQQQ": "direct", "QQQ": "proxy", "NVDA": "proxy", "SPY": "market"})

    def test_cache_items_carry_tier(self):
        td = Path(tempfile.mkdtemp())
        ts = datetime(2026, 10, 7, 12, 0).isoformat()
        items = [{"event_type": "EARNINGS", "tickers_affected": ["MSFT"]},
                 {"event_type": "MACRO", "tickers_affected": ["SPY"]},
                 {"event_type": "NOISE", "tickers_affected": ["MSFT"]}]
        (td / "news_parsed_1.json").write_text(json.dumps({"ts": ts, "items": items, "source": "x"}),
                                               encoding="utf-8")
        t = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc).astimezone(tp.JST)
        with patch.object(option_flow, "POSITION_PROXY_MAP", PROXY):
            out = tp.news_from_cache("US.MSFT", t, cache_dir=td)
        self.assertEqual([(n["source_symbol"], n["relevance_tier"]) for n in out],
                         [("MSFT", "direct"), ("SPY", "market")])

    def test_prompt_sections_and_rule(self):
        news = [{"title": "a", "relevance_tier": "direct", "source_symbol": "MSFT"},
                {"title": "b", "relevance_tier": "market", "source_symbol": "SPY"}]
        p = tp.build_prompt(SELL, [], news, [], [])
        self.assertIn("### direct", p)
        self.assertIn("消息面结论只能引用 direct 层", p)
        self.assertEqual(tp.count_news_direct(news), 1)
        p0 = tp.build_prompt(SELL, [], [news[1]], [], [])
        self.assertIn("无个股直接消息，消息面不作归因", p0)

    def test_weekly_aggregation(self):
        def rec(n, v):
            return {"news_direct_count": n, "analysis": {"hindsight": {"verdict": v}}}

        s = tp.summarize_news_direct([rec(0, "难判断"), rec(0, "合理"), rec(2, "难判断"), {"x": 1}])
        self.assertEqual((s["reviews"], s["direct_zero"], s["direct_zero_hard"]), (3, 2, 1))
        self.assertEqual(s["direct_zero_hard_ratio"], 0.5)
        self.assertIsNone(tp.summarize_news_direct([])["direct_zero_hard_ratio"])


if __name__ == "__main__":
    unittest.main()

"""EVO-20261129-1: 超卖/反弹 narrative 自动挂 verdict banner 的单元测试.

检验方案 (提案原文):
  单元: 构造 passed / failed / inconclusive / 无匹配 四组场景,
        验证 banner 文本与 verdict 字段一致.
  回归: 不含超卖/反弹/指标关键词的 analysis 不产生任何 banner (防误报).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import backtest_verdicts as bv
import trade_postmortem as pm


# ── 测试夹具 ─────────────────────────────────────────────────────────────────

def _verdict(name: str, verdict_str: str, *, n_oos: int = 0,
             evo_in_conclusion: str = "") -> dict:
    """构造最小 verdict dict."""
    return {
        "name":            name,
        "verdict":         verdict_str,
        "run_at":          "2026-10-28T00:00:00+00:00",
        "conclusion":      f"{evo_in_conclusion} {name}".strip(),
        "metrics":         {"n_oos": n_oos} if n_oos else {},
        "params":          {},
        "next_review_days": 60,
        "should_integrate": False,
        "recommendation":  "",
    }


def _analysis(technical: str, news: str = "材料不足") -> dict:
    """构造最小 AI analysis dict."""
    return {
        "context": {"technical": technical, "news": news},
        "reasons": [{"type": "技术面", "reason": "规则触发", "evidence": "日志"}
                    for _ in range(5)],
        "limitations": [{"limitation": "缺报价", "why": "无 bid/ask"}
                        for _ in range(3)],
        "hindsight": {"summary": "止损合理", "verdict": "合理"},
    }


# ── backtest_verdicts 工具函数单元测试 ──────────────────────────────────────

class VerdictPassedStateTests(unittest.TestCase):
    def test_pass_maps_to_passed(self):
        self.assertEqual(bv._verdict_passed_state("pass"), "passed")

    def test_reject_maps_to_failed(self):
        self.assertEqual(bv._verdict_passed_state("reject"), "failed")

    def test_edge_maps_to_failed(self):
        self.assertEqual(bv._verdict_passed_state("edge"), "failed")

    def test_inconclusive_maps_to_inconclusive(self):
        self.assertEqual(bv._verdict_passed_state("inconclusive"), "inconclusive")

    def test_keep_baseline_maps_to_inconclusive(self):
        self.assertEqual(bv._verdict_passed_state("keep_baseline"), "inconclusive")


class ExtractEvoIdTests(unittest.TestCase):
    def test_extracts_from_conclusion(self):
        v = {"conclusion": "EVO-20261028-1 超卖研究", "name": "oversold_bounce"}
        self.assertEqual(bv._extract_evo_id(v), "EVO-20261028-1")

    def test_extracts_from_name(self):
        v = {"name": "EVO-20261028-1-oversold", "conclusion": "no id here"}
        self.assertEqual(bv._extract_evo_id(v), "EVO-20261028-1")

    def test_returns_none_when_absent(self):
        v = {"conclusion": "no evo id", "name": "some_verdict"}
        self.assertIsNone(bv._extract_evo_id(v))


class ExtractOosNTests(unittest.TestCase):
    def test_extracts_n_oos(self):
        v = {"metrics": {"n_oos": 42}}
        self.assertEqual(bv._extract_oos_n(v), 42)

    def test_extracts_n_trades_fallback(self):
        v = {"metrics": {"n_trades": 15}}
        self.assertEqual(bv._extract_oos_n(v), 15)

    def test_returns_none_when_zero(self):
        v = {"metrics": {"n_oos": 0}}
        self.assertIsNone(bv._extract_oos_n(v))

    def test_returns_none_when_missing(self):
        v = {"metrics": {}}
        self.assertIsNone(bv._extract_oos_n(v))


class FormatVerdictBannerTests(unittest.TestCase):
    def test_passed_banner_policy_note(self):
        v = _verdict("oversold_bounce", "pass", n_oos=42,
                     evo_in_conclusion="EVO-20261028-1")
        b = bv.format_verdict_banner(v)
        self.assertEqual(b["passed_state"], "passed")
        self.assertIn("passed", b["banner_text"])
        self.assertIn("OOS N=42", b["banner_text"])
        self.assertIn("EVO-20261028-1", b["banner_text"])
        self.assertIn("均值差不证明个别卖出可避免", b["banner_text"])

    def test_failed_banner_policy_note(self):
        v = _verdict("oversold_bounce", "reject", n_oos=12)
        b = bv.format_verdict_banner(v)
        self.assertEqual(b["passed_state"], "failed")
        self.assertIn("failed", b["banner_text"])
        self.assertIn("不构成止损例外理由", b["banner_text"])

    def test_inconclusive_banner_no_oos_n(self):
        v = _verdict("oversold_bounce", "inconclusive")
        b = bv.format_verdict_banner(v)
        self.assertEqual(b["passed_state"], "inconclusive")
        self.assertIsNone(b["oos_n"])
        self.assertNotIn("OOS N=", b["banner_text"])

    def test_read_only_and_proposal_fields(self):
        v = _verdict("oversold_bounce", "pass")
        b = bv.format_verdict_banner(v)
        self.assertTrue(b["read_only"])
        self.assertEqual(b["proposal"], "EVO-20261129-1")


class FindOversoldRelatedVerdictsTests(unittest.TestCase):
    def _mock(self, verdicts):
        return patch.object(bv, "all_verdicts", return_value=verdicts)

    def test_no_trigger_in_text_returns_empty(self):
        narrative = "持仓7天, 现金纪律触发, 技术面中性"
        with self._mock([_verdict("oversold_bounce", "reject")]):
            result = bv.find_oversold_related_verdicts(narrative)
        self.assertEqual(result, [])

    def test_trigger_in_text_no_matching_verdict_returns_empty(self):
        narrative = "RSI 24 超卖, 触发止损"
        # verdict name/conclusion/recommendation 里没有超卖相关词
        with self._mock([_verdict("premarket_gap", "pass")]):
            result = bv.find_oversold_related_verdicts(narrative)
        self.assertEqual(result, [])

    def test_trigger_in_text_matching_verdict_returns_it(self):
        narrative = "RSI 24 超卖, CCI -180, ★★★ 极强多头共振"
        v = _verdict("oversold_bounce", "reject")
        with self._mock([v]):
            result = bv.find_oversold_related_verdicts(narrative)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "oversold_bounce")

    def test_english_keywords_also_trigger(self):
        narrative = "RSI 22 oversold bounce expected"
        v = _verdict("oversold_bounce_oos", "pass", n_oos=30)
        with self._mock([v]):
            result = bv.find_oversold_related_verdicts(narrative)
        self.assertEqual(len(result), 1)


# ── research_verdict_banners 四组场景检验 ──────────────────────────────────

class ResearchVerdictBannersTests(unittest.TestCase):
    """提案检验方案: passed / failed / inconclusive / 无匹配 四组场景."""

    def _mock(self, verdicts):
        return patch.object(bv, "all_verdicts", return_value=verdicts)

    # 场景1: passed verdict
    def test_passed_scenario(self):
        analysis = _analysis("RSI 22 超卖, 高概率反弹被止损触发")
        v = _verdict("oversold_bounce", "pass", n_oos=35,
                     evo_in_conclusion="EVO-20261028-1")
        with self._mock([v]):
            banners = pm.research_verdict_banners(analysis)
        self.assertEqual(len(banners), 1)
        self.assertEqual(banners[0]["passed_state"], "passed")
        self.assertIn("passed", banners[0]["banner_text"])
        self.assertIn("OOS N=35", banners[0]["banner_text"])

    # 场景2: failed verdict
    def test_failed_scenario(self):
        analysis = _analysis("CCI -150 超卖共振, 卖在底部嫌疑")
        v = _verdict("oversold_bounce", "reject", n_oos=12)
        with self._mock([v]):
            banners = pm.research_verdict_banners(analysis)
        self.assertEqual(len(banners), 1)
        self.assertEqual(banners[0]["passed_state"], "failed")
        self.assertIn("不构成止损例外理由", banners[0]["banner_text"])

    # 场景3: inconclusive — 有触发词但无对应 verdict 文件
    def test_inconclusive_no_registered_verdict(self):
        analysis = _analysis("RSI 18 超卖, ★★★ 极强多头共振信号")
        with self._mock([]):
            banners = pm.research_verdict_banners(analysis)
        self.assertEqual(len(banners), 1)
        self.assertEqual(banners[0]["passed_state"], "inconclusive")
        self.assertIn("尚无对应", banners[0]["banner_text"])
        self.assertTrue(banners[0]["read_only"])

    # 场景4: 无触发词 → 防误报
    def test_no_narrative_no_banner(self):
        analysis = _analysis("持仓期间技术面平稳, 趋势中性, 无明显止损信号")
        with self._mock([_verdict("oversold_bounce", "reject")]):
            banners = pm.research_verdict_banners(analysis)
        self.assertEqual(banners, [])

    def test_none_analysis_returns_empty(self):
        self.assertEqual(pm.research_verdict_banners(None), [])

    def test_banner_text_matches_verdict_passed_field(self):
        """banner_text 中的 passed_state 与 verdict 的 passed 映射必须一致."""
        for verdict_str, expected_state in [
            ("pass", "passed"), ("reject", "failed"), ("inconclusive", "inconclusive"),
        ]:
            analysis = _analysis("超卖 bounce RSI 20 共振")
            v = _verdict("oversold_study", verdict_str, n_oos=20)
            with self._mock([v]), self.subTest(verdict_str=verdict_str):
                banners = pm.research_verdict_banners(analysis)
                self.assertEqual(len(banners), 1)
                self.assertEqual(banners[0]["passed_state"], expected_state)
                self.assertIn(expected_state, banners[0]["banner_text"])

    def test_star_star_star_triggers_banner(self):
        """★★★ 极强多头共振 是提案里明确列出的触发词."""
        analysis = _analysis("★★★ 极强多头共振, 机械止损卖出")
        with self._mock([]):
            banners = pm.research_verdict_banners(analysis)
        self.assertEqual(len(banners), 1)
        self.assertEqual(banners[0]["passed_state"], "inconclusive")


# ── load_verdict_banner_index 回归测试 ─────────────────────────────────────

class LoadVerdictBannerIndexTests(unittest.TestCase):
    def test_index_built_from_archive(self):
        import json
        import tempfile
        from _trade_postmortem import load_verdict_banner_index

        rec_with_banner = {
            "order_id": "111",
            "ticker": "INTC",
            "research_verdict_banner": [{"passed_state": "failed", "banner_text": "test"}],
        }
        rec_without_banner = {"order_id": "222", "ticker": "NVDA"}

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", encoding="utf-8", delete=False
        ) as fh:
            fh.write(json.dumps(rec_with_banner) + "\n")
            fh.write(json.dumps(rec_without_banner) + "\n")
            tmp = Path(fh.name)

        try:
            idx = load_verdict_banner_index(tmp)
        finally:
            tmp.unlink(missing_ok=True)

        self.assertIn("111", idx)
        self.assertNotIn("222", idx)
        self.assertEqual(idx["111"][0]["passed_state"], "failed")

    def test_missing_archive_returns_empty(self):
        from _trade_postmortem import load_verdict_banner_index
        idx = load_verdict_banner_index(Path("/nonexistent/archive.jsonl"))
        self.assertEqual(idx, {})


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )

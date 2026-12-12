"""字段时效影子记录的回归测试。"""
import unittest

from data_quality import assess_field_freshness_shadow
from decision_agent import _attach_freshness_shadow


class FreshnessShadowTests(unittest.TestCase):
    def test_按标的和字段比较并保留边界值(self):
        result = assess_field_freshness_shadow(
            "US.USO",
            {"reference_price": 11, "signal_score": 10, "atr": 2, "quote": 1},
            {"US.USO": {
                "reference_price": 10, "signal_score": 10, "atr": 5, "quote": 5,
            }},
        )
        self.assertEqual(result["stale_fields"], ["reference_price"])
        self.assertEqual(result["fields"]["signal_score"]["state"], "fresh")
        self.assertEqual(result["event"], "stale_skip")

    def test_缺失和无效数据不伪装为新鲜(self):
        result = assess_field_freshness_shadow(
            "US.USO",
            {"reference_price": -1, "signal_score": float("nan")},
            {"US.USO": {"reference_price": 10, "signal_score": 10}},
        )
        self.assertEqual(len(result["unknown_fields"]), 4)
        self.assertIsNone(result["event"])

    def test_影子记录不改变决策(self):
        original = {"action": "SELL", "stop_ref": 100, "reason": "保护"}
        market = {
            "ticker": "US.USO",
            "field_age_seconds": {"quote": 20},
            "field_max_age_seconds": {"US.USO": {"quote": 10}},
        }
        result = _attach_freshness_shadow(original, market)
        self.assertEqual(result["action"], original["action"])
        self.assertEqual(result["stop_ref"], original["stop_ref"])
        self.assertEqual(result["reason"], original["reason"])
        self.assertEqual(result["freshness_shadow"]["stale_fields"], ["quote"])
        self.assertNotIn("freshness_shadow", original)


if __name__ == "__main__":
    raise SystemExit("Run discovery from agents to enable isolation")

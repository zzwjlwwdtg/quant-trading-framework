"""EVO-20261220-1: 卖后 T+10 确定性事后标签 (只读, 不覆盖 hindsight_verdict)."""
import copy
import sys
import unittest
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

from _trade_postmortem import post_exit_label, post_exit_label_crosstab


def rec(**kw):
    base = {"order_id": "A", "price": 100.0, "entry_price": 110.0, "initial_stop": 100.0,
            "cost": {"anomalies": []}}   # R = 10
    base.update(kw)
    return base


def tr(t10, oid="A"):
    return [{"order_id": oid, "returns_pct": {"T+10": t10} if t10 is not None else {}}]


class PostExitLabel(unittest.TestCase):
    def test_pending_when_t10_missing(self):
        r = post_exit_label(rec(), tr(None))
        self.assertEqual(r["status"], "pending")
        self.assertIsNone(r["label"])

    def test_pending_when_r_missing(self):
        self.assertEqual(post_exit_label(rec(initial_stop=None), tr(10.0))["status"], "pending")

    def test_up_boundary_plus_1r(self):
        r = post_exit_label(rec(), tr(10.0))   # 100*10%=10 = +1R
        self.assertEqual((r["status"], r["label"], r["r_multiple"]), ("complete", "卖后显著反弹", 1.0))

    def test_down_boundary_minus_half_r(self):
        r = post_exit_label(rec(), tr(-5.0))   # -5 = -0.5R
        self.assertEqual(r["label"], "卖后继续下跌")

    def test_neutral(self):
        self.assertEqual(post_exit_label(rec(), tr(3.0))["label"], "中性")

    def test_invalid_on_cost_anomaly(self):
        r = post_exit_label(rec(cost={"anomalies": ["x"]}), tr(10.0))
        self.assertEqual(r["status"], "invalid")
        self.assertIsNone(r["label"])

    def test_crosstab_total_and_no_mutation(self):
        rows = [{"hindsight_verdict": "难判断", "post_exit_label": post_exit_label(rec(), tr(10.0))},
                {"hindsight_verdict": "难判断", "post_exit_label": post_exit_label(rec(), tr(None))},
                {"hindsight_verdict": "合理", "post_exit_label": post_exit_label(rec(), tr(-5.0))}]
        before = copy.deepcopy(rows)
        ct = post_exit_label_crosstab(rows)
        self.assertEqual(ct["total"], ct["n"])
        self.assertEqual(ct["table"]["难判断"], {"卖后显著反弹": 1, "pending": 1})
        self.assertEqual(rows, before)


if __name__ == "__main__":
    unittest.main()

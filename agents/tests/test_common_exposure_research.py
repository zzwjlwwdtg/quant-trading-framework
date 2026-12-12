"""共同暴露研究的固定样本检验。"""
import unittest
from datetime import date, timedelta

from portfolio_analytics import common_exposure_day


class CommonExposureDayTests(unittest.TestCase):
    def fixture(self):
        start = date(2024, 1, 1)
        rows = {}
        for i in range(121):
            day = (start + timedelta(days=i)).isoformat()
            market = ((i % 11) - 5) / 1000
            sector = ((i % 7) - 3) / 2000
            rows[day] = {
                "SPY": market,
                "SOXX": 0.0002 + 1.1 * market + sector,
                "SOXL": 0.0003 + 2 * market + 3 * sector,
            }
        return rows, day

    def test_decomposition_and_repeatability(self):
        rows, day = self.fixture()
        positions = [{"ticker": "SOXL", "weight": 0.4}]
        result = common_exposure_day(day, positions, rows)
        self.assertEqual(result["status"], "已估计")
        self.assertAlmostEqual(
            result["market_contribution"] + result["sector_contribution"]
            + result["residual_contribution"], result["portfolio_return"])
        self.assertEqual(result, common_exposure_day(day, positions, rows))

    def test_future_data_does_not_change_event(self):
        rows, day = self.fixture()
        positions = [{"ticker": "SOXL", "weight": 0.4}]
        before = common_exposure_day(day, positions, rows)
        rows["2026-01-01"] = {"SPY": 0.5, "SOXX": -0.5, "SOXL": 0.9}
        self.assertEqual(before, common_exposure_day(day, positions, rows))

    def test_missing_history_is_not_filled(self):
        rows, day = self.fixture()
        for key in sorted(rows)[:21]:
            del rows[key]["SOXL"]
        result = common_exposure_day(day, [{"ticker": "SOXL", "weight": 0.4}], rows)
        self.assertEqual(result["status"], "不可估计")
        self.assertIsNone(result["common_factor_loss"])


if __name__ == "__main__":
    raise SystemExit("Run discovery from agents to enable isolation")

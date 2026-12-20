"""EVO-20261220-2: dormant (不活跃且长期没更新) 文件不计入数据质量总状态.

· 不在 universe、无持仓、stale  → dormant, allow_new_risk 仍为 False
· 有持仓/挂单且 stale          → critical, 计入总状态
· 在 universe、无持仓、stale   → critical
· 状态文件读取失败             → 退回旧行为 (全部计入)
"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import data_quality  # noqa: E402

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def _signal(age_hours: float) -> dict:
    ts = (datetime.now(timezone.utc).astimezone() - timedelta(hours=age_hours)).isoformat()
    return {"market": {"price": 10.0, "bid": 9.99, "ask": 10.01, "quote_ts": ts,
                       "rsi_14": 50, "ma20": 1, "ma50": 1, "vol_ratio": 1}}


class DormantAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.agents = self.tmp / "agents"
        self.sig = self.agents / "signals"
        self.sig.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, ticker, age):
        (self.sig / f"{ticker}_latest.json").write_text(
            json.dumps(_signal(age)), encoding="utf-8")

    def _ctx(self, universe=(), held=()):
        return {"universe": set(universe), "held": set(held)}

    def _by_file(self, report):
        return {f["file"]: f for f in report["files"]}

    def test_inactive_stale_is_dormant_and_not_counted(self):
        self._write("AMAT", 3028.7)
        report = data_quality.audit_latest_signal_files(
            self.sig, active_context=self._ctx())
        f = self._by_file(report)["AMAT_latest.json"]
        self.assertEqual(f["status"], "dormant")
        self.assertFalse(f["allow_new_risk"])           # 不放松风控门
        self.assertTrue(any(i["code"] == "stale_price" for i in f["issues"]))
        self.assertEqual(report["dormant_files"], 1)
        self.assertEqual(report["critical_files"], 0)
        self.assertEqual(report["status"], "ok")

    def test_held_stale_stays_critical(self):
        self._write("AVGO", 679.3)
        report = data_quality.audit_latest_signal_files(
            self.sig, active_context=self._ctx(held={"AVGO"}))
        self.assertEqual(self._by_file(report)["AVGO_latest.json"]["status"], "critical")
        self.assertEqual(report["critical_files"], 1)
        self.assertEqual(report["dormant_files"], 0)
        self.assertEqual(report["status"], "critical")

    def test_in_universe_stale_stays_critical(self):
        self._write("MCHP", 607.3)
        report = data_quality.audit_latest_signal_files(
            self.sig, active_context=self._ctx(universe={"MCHP"}))
        self.assertEqual(self._by_file(report)["MCHP_latest.json"]["status"], "critical")
        self.assertEqual(report["status"], "critical")

    def test_stale_below_dormant_threshold_stays_critical(self):
        self._write("KLAC", 40)   # 超过 36h 但未到 72h
        report = data_quality.audit_latest_signal_files(
            self.sig, active_context=self._ctx())
        self.assertEqual(self._by_file(report)["KLAC_latest.json"]["status"], "critical")
        self.assertEqual(report["dormant_files"], 0)

    def test_dormant_does_not_mask_real_critical(self):
        self._write("AMAT", 3000)
        self._write("NVDA", 50)
        report = data_quality.audit_latest_signal_files(
            self.sig, active_context=self._ctx(held={"NVDA"}))
        self.assertEqual(report["dormant_files"], 1)
        self.assertEqual(report["dormant_list"], ["AMAT_latest.json"])
        self.assertEqual(report["critical_files"], 1)
        self.assertEqual(report["status"], "critical")

    def test_unreadable_state_falls_back_to_all_counted(self):
        self._write("AMAT", 3028.7)
        # agents/ 下没有 trader_state.json / universe_state.json → 读不到
        report = data_quality.audit_latest_signal_files(self.sig)
        self.assertEqual(self._by_file(report)["AMAT_latest.json"]["status"], "critical")
        self.assertEqual(report["dormant_files"], 0)
        self.assertEqual(report["status"], "critical")

    def test_corrupt_trader_state_falls_back(self):
        self._write("AMAT", 3028.7)
        (self.agents / "trader_state.json").write_text("{bad", encoding="utf-8")
        (self.agents / "universe_state.json").write_text(
            json.dumps({"date": NOW.date().isoformat(), "picks": []}), encoding="utf-8")
        self.assertIsNone(data_quality.load_active_context(
            self.agents, now=NOW, extra_universe=set()))
        report = data_quality.audit_latest_signal_files(self.sig)
        self.assertEqual(report["status"], "critical")

    def test_load_active_context_reads_state_files(self):
        (self.agents / "trader_state.json").write_text(json.dumps({
            "US.AVGO": {"entry_qty": 5, "entry_price": 300.0},
            "US.AMAT": {"last_side": "SELL"},      # 已平仓只剩历史字段
            "US.QRVO": {"managed_entry_order_id": "123"},
        }), encoding="utf-8")
        (self.agents / "universe_state.json").write_text(json.dumps({
            "date": NOW.date().isoformat(),
            "picks": [{"ticker_full": "US.MCHP"}],
        }), encoding="utf-8")
        ctx = data_quality.load_active_context(self.agents, now=NOW, extra_universe={"US.SPY"})
        self.assertEqual(ctx["held"], {"AVGO", "QRVO"})
        self.assertEqual(ctx["universe"], {"MCHP", "SPY"})

    def test_stale_universe_date_falls_back(self):
        (self.agents / "trader_state.json").write_text("{}", encoding="utf-8")
        (self.agents / "universe_state.json").write_text(json.dumps({
            "date": "2026-12-01", "picks": []}), encoding="utf-8")
        self.assertIsNone(data_quality.load_active_context(
            self.agents, now=NOW, extra_universe=set()))


if __name__ == "__main__":
    unittest.main()

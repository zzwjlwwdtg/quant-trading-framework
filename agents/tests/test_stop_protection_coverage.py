"""EVO-20261203-1: 券商侧止损保护覆盖核验; 脱敏合成快照, 只读."""
import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import _stop_fail_monitor as monitor

NOW = "2026-12-04T15:00:00+00:00"


def stop_order(oid="O1", qty=10, dealt=0, status="SUBMITTED", side="SELL", otype="STOP_LIMIT", code="US.AAA"):
    return {"order_id": oid, "code": code, "trd_side": side, "order_type": otype,
            "order_status": status, "qty": qty, "dealt_qty": dealt}


class StopProtectionCoverageTests(unittest.TestCase):
    def snapshot(self, orders=None, qty=10, scope=True):
        return {"ts": NOW, "trd_env": "SIMULATE", "orders_scope_complete": scope,
                "positions_queried_at": NOW, "orders_queried_at": NOW,
                "positions": [{"code": "US.AAA", "qty": qty, "position_side": "LONG"}],
                "orders_today": [stop_order()] if orders is None else orders}

    def row(self, snap):
        return monitor.broker_coverage(snap, now=NOW)["rows"][0]

    def test_active_stop_covers_full_position(self):
        snap = self.snapshot()
        before = copy.deepcopy(snap)
        result = monitor.broker_coverage(snap, now=NOW)
        row = result["rows"][0]
        self.assertEqual(row["status"], "covered")
        self.assertEqual(row["account"], "SIMULATE")
        self.assertEqual(row["active_stop_qty_in_sample"], 10)
        self.assertEqual(row["orders_sampled_at"], NOW)
        self.assertEqual(result["alerts"], [])
        self.assertEqual(snap, before)

    def test_partial_quantity_is_insufficient(self):
        row = self.row(self.snapshot([stop_order(qty=10, dealt=4)]))
        self.assertEqual(row["status"], "insufficient")
        self.assertEqual(row["active_stop_qty_in_sample"], 6)

    def test_dead_orders_and_limit_orders_do_not_count(self):
        orders = [stop_order(status=s, oid=s) for s in ("CANCELLED_ALL", "FAILED", "FILLED_ALL")]
        orders.append({**stop_order(oid="L1"), "order_type": "NORMAL"})
        row = self.row(self.snapshot(orders))
        self.assertEqual(row["status"], "uncovered")
        self.assertTrue(any("已失效" in r for r in row["reasons"]))
        self.assertEqual(len(row["orders"]), 3)

    def test_wrong_side_does_not_count(self):
        self.assertEqual(self.row(self.snapshot([stop_order(side="BUY")]))["status"], "uncovered")

    def test_transitional_status_is_unknown(self):
        for status in ("WAITING_SUBMIT", "CANCELLING_ALL", "UNKNOWN", "WEIRD"):
            with self.subTest(status=status):
                self.assertEqual(self.row(self.snapshot([stop_order(status=status)]))["status"], "unknown")

    def test_unverified_order_scope_never_claims_uncovered(self):
        row = self.row(self.snapshot([], scope=None))
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["observed_in_sample"], "uncovered")
        # 覆盖足够时与范围无关
        self.assertEqual(self.row(self.snapshot(scope=None))["status"], "covered")

    def test_interface_failure_keeps_reason(self):
        snap = self.snapshot()
        snap["orders_today"] = "error: simulate not supported"
        snap["orders_queried_at"] = None
        result = monitor.broker_coverage(snap, now=NOW)
        self.assertEqual(result["rows"][0]["status"], "unknown")
        self.assertTrue(any("simulate not supported" in r for r in result["blockers"]))
        self.assertEqual(len(result["alerts"]), 1)
        snap["positions"] = "error: disconnected"
        result = monitor.broker_coverage(snap, now=NOW)
        self.assertEqual(result["rows"], [])
        self.assertIn("disconnected", result["alerts"][0])

    def test_time_inconsistency_stale_future_and_env_are_unknown(self):
        cases = {
            "skew": {"orders_queried_at": "2026-12-04T14:55:00+00:00"},
            "stale": {"positions_queried_at": "2026-12-04T10:00:00+00:00",
                      "orders_queried_at": "2026-12-04T10:00:00+00:00"},
            "future": {"positions_queried_at": "2026-12-04T15:05:00+00:00"},
            "naive": {"orders_queried_at": "2026-12-04T15:00:00"},
            "env": {"trd_env": "REAL"},
        }
        for name, patch_ in cases.items():
            with self.subTest(case=name):
                snap = {**self.snapshot(), **patch_}
                row = self.row(snap)
                self.assertEqual(row["status"], "unknown")
                self.assertTrue(row["reasons"])

    def test_duplicates_and_bad_numbers_are_unknown(self):
        snap = self.snapshot()
        snap["positions"] *= 2
        self.assertEqual(self.row(snap)["status"], "unknown")
        conflict = [stop_order(qty=10), stop_order(qty=5)]
        self.assertEqual(self.row(self.snapshot(conflict))["status"], "unknown")
        same = [stop_order(), stop_order()]
        self.assertEqual(self.row(self.snapshot(same))["active_stop_qty_in_sample"], 10)
        self.assertEqual(self.row(self.snapshot([stop_order(qty="x")]))["status"], "unknown")
        self.assertEqual(self.row(self.snapshot(qty=float("nan")))["status"], "unknown")

    def test_short_position_needs_buy_side_and_flat(self):
        snap = self.snapshot([stop_order(side="BUY_BACK")])
        snap["positions"][0]["position_side"] = "SHORT"
        self.assertEqual(self.row(snap)["status"], "covered")
        self.assertEqual(self.row(self.snapshot([], qty=0))["status"], "flat")

    def test_missing_snapshot_is_unknown_not_covered(self):
        result = monitor.broker_coverage(None, now=NOW)
        self.assertEqual(result["rows"], [])
        self.assertTrue(result["alerts"])
        self.assertEqual(result["counts"]["covered"], 0)

    def test_report_from_files_reads_snapshot_without_writing_or_trading(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "run_20261205.log").write_text(
                "2026-12-04 23:59:00 [trader] STOP FAIL US.AAA @ 90: stop market unsupported", encoding="utf-8")
            (root / "account_snapshot_last.json").write_text(json.dumps(self.snapshot([])), encoding="utf-8")
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            with patch.object(Path, "write_text", side_effect=AssertionError("不得写盘")):
                report = monitor.report_from_files(
                    logs_dir=root, state_path=root / "none.json", positions_path=root / "none.json",
                    now=datetime.fromisoformat(NOW))
            self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir()})
        cov = report["broker_coverage"]
        self.assertEqual(cov["rows"][0]["status"], "uncovered")
        self.assertEqual(cov["rows"][0]["stop_fail_events_in_window"], 1)
        self.assertEqual(cov["evidence_source"], "account_snapshot_last.json")
        self.assertTrue(cov["read_only"])
        self.assertNotIn("acc_id", json.dumps(cov))

    def test_monitor_has_no_trading_calls(self):
        src = Path(monitor.__file__).read_text(encoding="utf-8")
        for name in ("place_order", "modify_order", "cancel_order", "unlock_trade", "OpenSecTradeContext"):
            self.assertNotIn(name, src)


if __name__ == "__main__":
    unittest.main()

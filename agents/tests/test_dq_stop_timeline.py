"""EVO-20261213-1: 止损样本 × 数据质量状态时间线 (只读诊断) 的回归测试.

覆盖:
  · replay_quality_timeline 的四个分组 + 无记录边界
  · 入场时刻无记录但持仓期间有记录 → no_record (不猜测)
  · retired/legacy 状态不算"有记录"
  · summarize_data_quality_groups: 每笔唯一归组, 无记录占比单列, 偏离/判定分布
  · 历史 jsonl 读取 (含坏行) 与 append_audit_history
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import data_quality  # noqa: E402
import trade_postmortem  # noqa: E402


def _rec(at: str, ticker: str, status: str, codes=()):
    return {"generated_at": at, "files": [{
        "file": f"{ticker}_latest.json", "status": status,
        "issues": [{"level": "critical", "code": c} for c in codes]}]}


ENTRY = "2026-12-01T14:00:00+00:00"
STOP = "2026-12-05T15:00:00+00:00"


class TimelineGroupTests(unittest.TestCase):
    def replay(self, records, ticker="NVDA"):
        return data_quality.replay_quality_timeline(ticker, ENTRY, STOP, records=records)

    def test_entry_critical(self):
        r = self.replay([_rec("2026-12-01T13:00:00+00:00", "NVDA", "critical", ["stale_price"])])
        self.assertEqual(r["group"], "entry_critical")
        self.assertEqual(r["entry_issue_codes"], ["stale_price"])

    def test_turned_critical_in_hold(self):
        r = self.replay([
            _rec("2026-12-01T13:00:00+00:00", "NVDA", "ok"),
            _rec("2026-12-03T13:00:00+00:00", "NVDA", "critical", ["missing_timestamp"]),
        ])
        self.assertEqual(r["group"], "turned_critical_in_hold")
        self.assertEqual(r["holding_issue_codes"], ["missing_timestamp"])

    def test_all_ok_with_warning(self):
        r = self.replay([
            _rec("2026-12-01T13:00:00+00:00", "NVDA", "ok"),
            _rec("2026-12-03T13:00:00+00:00", "NVDA", "warning"),
        ])
        self.assertEqual(r["group"], "all_ok")

    def test_no_record_at_all(self):
        r = self.replay([_rec("2026-12-02T00:00:00+00:00", "AMD", "critical")])
        self.assertEqual(r["group"], "no_record")

    def test_entry_unknown_but_hold_records_is_no_record(self):
        r = self.replay([_rec("2026-12-03T13:00:00+00:00", "NVDA", "critical")])
        self.assertEqual(r["group"], "no_record")

    def test_record_after_stop_ignored(self):
        r = self.replay([
            _rec("2026-12-01T13:00:00+00:00", "NVDA", "ok"),
            _rec("2026-12-06T13:00:00+00:00", "NVDA", "critical"),
        ])
        self.assertEqual(r["group"], "all_ok")

    def test_retired_not_counted_and_us_prefix_matches(self):
        r = self.replay([_rec("2026-12-01T13:00:00+00:00", "NVDA", "retired")])
        self.assertEqual(r["group"], "no_record")
        r = self.replay([_rec("2026-12-01T13:00:00+00:00", "US.NVDA", "critical")])
        self.assertEqual(r["group"], "entry_critical")

    def test_invalid_window(self):
        r = data_quality.replay_quality_timeline("NVDA", STOP, ENTRY, records=[])
        self.assertEqual(r["group"], "no_record")
        self.assertEqual(r["reason"], "window_invalid")


class HistoryFileTests(unittest.TestCase):
    def test_file_roundtrip_with_bad_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "h.jsonl"
            self.assertTrue(data_quality.append_audit_history(
                _rec("2026-12-01T13:00:00+00:00", "NVDA", "critical"), p))
            with open(p, "a", encoding="utf-8") as fh:
                fh.write("not json\n")
            r = data_quality.replay_quality_timeline("NVDA", ENTRY, STOP, history_path=p)
            self.assertEqual(r["group"], "entry_critical")

    def test_missing_history_file_is_no_record(self):
        with tempfile.TemporaryDirectory() as d:
            r = data_quality.replay_quality_timeline(
                "NVDA", ENTRY, STOP, history_path=Path(d) / "nope.jsonl")
            self.assertEqual(r["group"], "no_record")


class SummaryTests(unittest.TestCase):
    def test_each_order_in_exactly_one_group(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "h.jsonl"
            for rec in (
                _rec("2026-12-01T13:00:00+00:00", "AAA", "critical"),
                _rec("2026-12-01T13:00:00+00:00", "BBB", "ok"),
                _rec("2026-12-03T13:00:00+00:00", "BBB", "critical"),
                _rec("2026-12-01T13:00:00+00:00", "CCC", "ok"),
            ):
                data_quality.append_audit_history(rec, p)
            rows = [
                {"order_id": "1", "ticker": "AAA", "sort_ts": STOP,
                 "hindsight_verdict": "合理",
                 "trailing_stop_measurement": {"deviation_bps": 10.0}},
                {"order_id": "2", "ticker": "BBB", "sort_ts": STOP,
                 "hindsight_verdict": "不合理",
                 "trailing_stop_measurement": {"deviation_bps": 30.0}},
                {"order_id": "3", "ticker": "CCC", "sort_ts": STOP,
                 "hindsight_verdict": "unknown", "trailing_stop_measurement": "unknown"},
                {"order_id": "4", "ticker": "DDD", "sort_ts": STOP,
                 "hindsight_verdict": "难判断", "trailing_stop_measurement": {}},
                {"order_id": "5", "ticker": "CCC", "sort_ts": STOP,
                 "hindsight_verdict": "合理", "trailing_stop_measurement": {}},
            ]
            entry = {"1": ENTRY, "2": ENTRY, "3": ENTRY, "4": ENTRY, "5": "missing"}
            s = trade_postmortem.summarize_data_quality_groups(rows, entry, history_path=p)
        g = s["groups"]
        self.assertEqual(sum(x["orders"] for x in g.values()), 5)
        self.assertEqual(g["entry_critical"]["order_ids"], ["1"])
        self.assertEqual(g["turned_critical_in_hold"]["order_ids"], ["2"])
        self.assertEqual(g["all_ok"]["order_ids"], ["3"])
        self.assertEqual(sorted(g["no_record"]["order_ids"]), ["4", "5"])
        self.assertAlmostEqual(s["no_record_rate"], 0.4)
        self.assertTrue(s["entry_critical_nonempty"])
        self.assertEqual(g["entry_critical"]["deviation_bps_avg"], 10.0)
        self.assertEqual(g["all_ok"]["deviation_bps_known"], 0)
        self.assertIsNone(g["all_ok"]["deviation_bps_avg"])
        self.assertEqual(g["no_record"]["verdicts"], {"难判断": 1, "合理": 1})
        self.assertFalse(s["trading_authorized"])

    def test_empty_records(self):
        s = trade_postmortem.summarize_data_quality_groups([], {})
        self.assertEqual(s["total"], 0)
        self.assertIsNone(s["no_record_rate"])


if __name__ == "__main__":
    unittest.main()

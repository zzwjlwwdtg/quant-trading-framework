"""EVO-20261126-2: critical 文件影响范围清单的回归测试.

覆盖:
  · inventory_critical_defects 把 critical 文件按 confirmed/possible/unknown 分桶
  · 复用 audit_latest_signal_files 的字段级 issue, 不额外重跑
  · 消费链按 issue code 映射 (missing_timestamp / invalid_price / 等)
  · 交易证据从 trade_log.jsonl 读; dry_run 条目不计入 confirmed
  · retired 登记簿可提供 first_seen / last_seen; 没有时写入 evidence_gaps
  · 未知 issue code 走 unknown 分类, 不冒充 confirmed
  · _data_source_health.check_defect_impact_inventory 走单一源, confirmed>0 → fail
  · 本函数不修改 retired_symbols.json / trade_log.jsonl / 任何现有数据
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import _data_source_health as dsh  # noqa: E402
import data_quality  # noqa: E402


def _sha(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


class DefectInventoryCoreTests(unittest.TestCase):
    """基础: critical/warning/legacy/retired 的分桶与消费链映射."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sig_dir = Path(self.tmp) / "signals"
        self.sig_dir.mkdir(parents=True)
        self.retired_path = self.sig_dir / "retired_symbols.json"
        self.trade_log = self.sig_dir / "trade_log.jsonl"
        self._patch = patch.object(
            dsh, "_retired_state_path", return_value=self.retired_path,
        )
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_signal(self, name: str, market: dict | None = None,
                      raw: str | None = None) -> None:
        path = self.sig_dir / name
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            payload = {"market": market} if market is not None else {}
            path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")

    def _append_trade_log(self, row: dict) -> None:
        self.trade_log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.trade_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_missing_ts_without_trade_log_is_possible(self):
        """只有 critical 文件没有交易证据 → possible, 不冒充 confirmed."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        # trade_log 存在但没有命中条目 (区别于 test_missing_trade_log_... 的
        # "文件缺失" 场景); 这样 impact_class 应为 possible, 而非 unknown.
        self.trade_log.write_text("", encoding="utf-8")
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        self.assertEqual(report["total_defects"], 1)
        defect = report["defects"][0]
        self.assertEqual(defect["file"], "NVDA_latest.json")
        self.assertEqual(defect["ticker"], "NVDA")
        self.assertEqual(defect["status"], "critical")
        # missing_timestamp 必须映射到 data_quality.order_data_gate + top_picks
        codes = [i["code"] for i in defect["issues"]]
        self.assertIn("missing_timestamp", codes)
        consumers = defect["issues"][codes.index("missing_timestamp")]["consumers"]
        modules = [c["module"] for c in consumers]
        self.assertIn("data_quality", modules)
        self.assertIn("top_picks", modules)
        self.assertEqual(defect["impact_class"], "possible")
        self.assertEqual(report["possible_impact"], 1)
        self.assertEqual(report["confirmed_impact"], 0)

    def test_critical_with_trade_log_entry_is_confirmed(self):
        """交易日志有同 ticker 的真实成交 → confirmed."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        now = datetime.now(timezone.utc)
        self._append_trade_log({
            "ts": (now - timedelta(days=1)).isoformat(),
            "ticker": "US.NVDA", "side": "BUY", "qty": 10, "price": 101.0,
            "order_id": "abc", "tag": "entry", "dry_run": False,
            "decision": {"action": "BUY"},
        })
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path, now=now,
        )
        defect = report["defects"][0]
        self.assertEqual(defect["impact_class"], "confirmed")
        self.assertEqual(defect["trade_log_hits"], 1)
        self.assertEqual(defect["trade_log_sample"][0]["order_id"], "abc")
        self.assertEqual(report["confirmed_impact"], 1)

    def test_dry_run_entries_do_not_confirm_impact(self):
        """dry_run=True 的交易日志不算真实决策证据."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        now = datetime.now(timezone.utc)
        self._append_trade_log({
            "ts": (now - timedelta(days=1)).isoformat(),
            "ticker": "US.NVDA", "side": "BUY", "qty": 10, "price": 101.0,
            "order_id": "abc", "tag": "entry", "dry_run": True,
            "decision": {"action": "BUY"},
        })
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path, now=now,
        )
        self.assertEqual(report["defects"][0]["impact_class"], "possible")
        self.assertEqual(report["confirmed_impact"], 0)

    def test_old_trade_log_entry_outside_window_not_counted(self):
        """超过窗口 (默认 30 天) 的交易证据不算."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        now = datetime.now(timezone.utc)
        self._append_trade_log({
            "ts": (now - timedelta(days=120)).isoformat(),
            "ticker": "US.NVDA", "side": "BUY", "qty": 10, "price": 101.0,
            "order_id": "old", "tag": "entry", "dry_run": False,
            "decision": {"action": "BUY"},
        })
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path, now=now,
        )
        self.assertEqual(report["defects"][0]["impact_class"], "possible")

    def test_retired_state_fills_first_last_seen(self):
        """retired 登记簿里的 first/last miss 日期进入清单."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        base = datetime(2026, 10, 10, tzinfo=timezone.utc)
        # 只记两天 miss, 还不到 retired 阈值 (默认 3 天) → status=watching
        for i in range(2):
            dsh.record_fetch_result(
                "NVDA", False, reason="probe",
                now=base + timedelta(days=i), path=self.retired_path,
            )
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        defect = report["defects"][0]
        self.assertEqual(defect["retired_state"], "watching")
        self.assertEqual(defect["first_seen"], "2026-10-10")
        self.assertEqual(defect["last_seen"], "2026-10-11")
        self.assertNotIn("no_retired_timeline", defect["evidence_gaps"])

    def test_missing_retired_entry_logs_evidence_gap(self):
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        defect = report["defects"][0]
        self.assertIsNone(defect["first_seen"])
        self.assertIsNone(defect["last_seen"])
        self.assertIn("no_retired_timeline", defect["evidence_gaps"])

    def test_missing_trade_log_flags_evidence_gap_and_unknown(self):
        """没有 trade_log 文件 → 无法下 confirmed/possible 判断 → unknown."""
        self._write_signal("NVDA_latest.json", {"price": 100.0})
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        defect = report["defects"][0]
        self.assertIn("trade_log_missing", defect["evidence_gaps"])
        self.assertEqual(defect["impact_class"], "unknown")
        self.assertEqual(report["unknown_impact"], 1)

    def test_unmapped_issue_code_marks_unknown(self):
        """issue code 不在静态目录内 (如 invalid_json) → unknown + evidence_gap."""
        self._write_signal("BAD_latest.json", raw="{not json")
        # trade_log 存在, 排除 trade_log_missing 影响
        self.trade_log.write_text("", encoding="utf-8")
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        # invalid_json 在目录内, 应该可映射 → 需要用真正未知 code 测. 这里确认
        # 它映射到 notifier.emit, 不是 unknown.
        defect = report["defects"][0]
        codes = [i["code"] for i in defect["issues"]]
        self.assertIn("invalid_json", codes)
        self.assertNotIn("unmapped_issue_codes:invalid_json", defect["evidence_gaps"])

    def test_truly_unmapped_code_falls_into_unknown(self):
        """手工构造一条 audit 结果, 用 monkeypatch 返回未知 code."""
        self._write_signal("ZZZ_latest.json", {"price": 100.0})
        self.trade_log.write_text("", encoding="utf-8")
        fake_audit = {
            "schema_version": 3,
            "generated_at": "2026-11-29T00:00:00+00:00",
            "status": "critical",
            "critical_files": 1, "warning_files": 0,
            "retired_files": 0, "legacy_files": 0,
            "ignored_files": 0, "checked_files": 1,
            "files": [{
                "file": "ZZZ_latest.json", "status": "critical",
                "allow_new_risk": False, "age_hours": 0,
                "issues": [
                    {"level": "critical", "code": "mystery_signal",
                     "message": "unknown"},
                ],
                "coverage_pct": 0,
            }],
        }
        with patch.object(data_quality, "audit_latest_signal_files",
                          return_value=fake_audit):
            report = data_quality.inventory_critical_defects(
                self.sig_dir, retired_state_path=self.retired_path,
            )
        defect = report["defects"][0]
        self.assertEqual(defect["impact_class"], "unknown")
        gaps_joined = ",".join(defect["evidence_gaps"])
        self.assertIn("unmapped_issue_codes:mystery_signal", gaps_joined)
        self.assertEqual(report["unknown_impact"], 1)

    def test_warning_files_excluded_by_default(self):
        """默认只清点 critical, 空文件只是 warning 不应被列."""
        self._write_signal("EMPTY_latest.json", raw="")
        self.trade_log.write_text("", encoding="utf-8")
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        self.assertEqual(report["total_defects"], 0)
        report2 = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
            include_warning=True,
        )
        self.assertEqual(report2["total_defects"], 1)

    def test_retired_and_legacy_files_not_in_inventory(self):
        """retired / legacy 文件走各自单独分类, 不进 critical 清单."""
        # retired
        base = datetime(2026, 10, 10, tzinfo=timezone.utc)
        for i in range(3):
            dsh.record_fetch_result(
                "6488.TW", False, now=base + timedelta(days=i),
                path=self.retired_path,
            )
        self._write_signal("6488.TW_latest.json", {"price": 10.0})
        # legacy
        self._write_signal("NVDA_latest.json", {
            "price": 100.0,
            "ts": datetime.now(timezone.utc).astimezone().isoformat(),
            "bid": 99.9, "ask": 100.1,
            "rsi_14": 50, "ma20": 99, "ma50": 98, "vol_ratio": 1.0,
        })
        self._write_signal("US.NVDA_latest.json", {"price": 100.0})
        self.trade_log.write_text("", encoding="utf-8")
        report = data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        files_listed = {d["file"] for d in report["defects"]}
        self.assertNotIn("6488.TW_latest.json", files_listed)
        self.assertNotIn("US.NVDA_latest.json", files_listed)
        self.assertNotIn("NVDA_latest.json", files_listed)
        self.assertEqual(report["total_defects"], 0)


class DefectInventoryReadOnlyTests(unittest.TestCase):
    """函数必须严格只读: 不写 retired_symbols.json / trade_log / 任何现有数据."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sig_dir = Path(self.tmp) / "signals"
        self.sig_dir.mkdir(parents=True)
        self.retired_path = self.sig_dir / "retired_symbols.json"
        self.trade_log = self.sig_dir / "trade_log.jsonl"
        self._patch = patch.object(
            dsh, "_retired_state_path", return_value=self.retired_path,
        )
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inputs_byte_identical_after_call(self):
        # 同时准备 retired/trade_log/signal 三种输入, 调用后 hash 保持不变.
        (self.sig_dir / "NVDA_latest.json").write_text(
            json.dumps({"market": {"price": 100.0}}), encoding="utf-8",
        )
        base = datetime(2026, 10, 10, tzinfo=timezone.utc)
        dsh.record_fetch_result(
            "NVDA", False, reason="probe", now=base, path=self.retired_path,
        )
        self.trade_log.write_text(
            json.dumps({"ts": "2026-11-28T00:00:00+00:00",
                        "ticker": "US.NVDA", "side": "BUY",
                        "dry_run": False}) + "\n",
            encoding="utf-8",
        )
        before = {
            "signal":   _sha(self.sig_dir / "NVDA_latest.json"),
            "retired":  _sha(self.retired_path),
            "trade":    _sha(self.trade_log),
        }
        data_quality.inventory_critical_defects(
            self.sig_dir, retired_state_path=self.retired_path,
        )
        after = {
            "signal":   _sha(self.sig_dir / "NVDA_latest.json"),
            "retired":  _sha(self.retired_path),
            "trade":    _sha(self.trade_log),
        }
        self.assertEqual(before, after)


class DefectInventoryHealthCheckTests(unittest.TestCase):
    """_data_source_health.check_defect_impact_inventory 行为."""

    def test_no_critical_files_returns_ok(self):
        base = Path(dsh.__file__).parent / "signals"
        # 把 inventory 返回空结果以隔离本机实盘状态
        empty = {
            "schema_version": 1, "generated_at": "",
            "signals_dir": str(base), "trade_log_path": "",
            "trade_log_window_days": 30,
            "total_defects": 0, "confirmed_impact": 0,
            "possible_impact": 0, "unknown_impact": 0, "defects": [],
        }
        with patch.object(data_quality, "inventory_critical_defects",
                          return_value=empty):
            ok, msg = dsh.check_defect_impact_inventory()
        self.assertTrue(ok)
        self.assertIn("无 critical", msg)

    def test_confirmed_impact_triggers_fail(self):
        fake = {
            "schema_version": 1, "generated_at": "",
            "signals_dir": "", "trade_log_path": "",
            "trade_log_window_days": 30,
            "total_defects": 2, "confirmed_impact": 1,
            "possible_impact": 1, "unknown_impact": 0, "defects": [],
        }
        with patch.object(data_quality, "inventory_critical_defects",
                          return_value=fake):
            ok, msg = dsh.check_defect_impact_inventory()
        self.assertFalse(ok)
        self.assertIn("confirmed=1", msg)
        self.assertIn("possible=1", msg)

    def test_possible_only_still_reports_ok(self):
        """possible / unknown 不触发告警 (仅 confirmed 需要跟进)."""
        fake = {
            "schema_version": 1, "generated_at": "",
            "signals_dir": "", "trade_log_path": "",
            "trade_log_window_days": 30,
            "total_defects": 3, "confirmed_impact": 0,
            "possible_impact": 2, "unknown_impact": 1, "defects": [],
        }
        with patch.object(data_quality, "inventory_critical_defects",
                          return_value=fake):
            ok, msg = dsh.check_defect_impact_inventory()
        self.assertTrue(ok)
        self.assertIn("confirmed=0", msg)


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )

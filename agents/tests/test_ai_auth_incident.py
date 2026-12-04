"""EVO-20261203-2: 认证过期事件的状态转换、切换留痕、恢复检查、告警去重与脱敏."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import _ai_cli_diag as diag
import ai_channel_monitor as mon
import ai_prompt
import notifications

NOW = datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
AUTH = "error: exit=1 stderr=Failed to authenticate. API Error: 401 OAuth access token has expired."
PLACEHOLDER = "TEST-PLACEHOLDER-TOKEN"


def _at(minutes):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def _claude(minutes, status=AUTH):
    return {"ts": _at(minutes), "provider": "claude", "status": status, "caller": "gate"}


def _codex(minutes, status="ok"):
    return {"ts": _at(minutes), "provider": "codex", "status": status, "caller": "gate",
            "fallback_reason": f"claude: {AUTH}"}


class AuthIncidentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for module, attr, name in (
            (mon, "STATE_PATH", "state.json"),
            (mon, "INCIDENT_PATH", "incidents.json"),
            (mon, "PROBE_LOG_PATH", "probes.jsonl"),
            (ai_prompt, "AI_CALL_LOG_PATH", "ai_calls.jsonl"),
            (notifications, "ALERT_DEDUPE_PATH", "dedupe.json"),
        ):
            p = patch.object(module, attr, root / name)
            p.start()
            self.addCleanup(p.stop)
        self.rows = []
        self.sent = []

    def add(self, *rows):
        self.rows += rows
        ai_prompt.AI_CALL_LOG_PATH.write_text(
            "".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")

    def tick(self, minutes):
        def send(msg, level, dedup):
            self.sent.append((level, msg))
            return {"sent": ["discord"], "skipped": []}
        return mon.tick(now=NOW + timedelta(minutes=minutes), send=send)

    def incidents(self):
        return mon._load_incidents()

    def levels(self):
        return [level for level, _ in self.sent]

    def fail_with_fallback(self):
        self.add(*[row for m in (-120, -90, -60, -30) for row in (_claude(m), _codex(m + 1))])

    def test_switch_success_is_not_primary_recovery(self):
        self.fail_with_fallback()
        self.tick(0)
        self.tick(30)
        [inc] = self.incidents()
        self.assertEqual(inc["state"], "auth_expired")
        self.assertEqual(inc["started_at"], _at(-120))
        self.assertEqual(inc["switched_at"], _at(-119))
        self.assertEqual(inc["actual_channel"], "codex")
        self.assertEqual((inc["switch_ok_count"], inc["switch_failed_count"]), (4, 0))
        self.assertEqual(inc["calls"][0]["ref"], f"{_at(-119)}|codex|gate")
        self.assertIsNone(inc["ended_at"])
        self.assertEqual(self.levels(), ["warning"])
        self.assertIn(inc["incident_id"], self.sent[0][1])
        self.assertIn("实际通道 codex", self.sent[0][1])

    def test_switch_failure_reports_no_actual_channel(self):
        self.add(_claude(-90), _codex(-89), _claude(-60), _claude(-30),
                 _codex(-29, "codex_timeout"))
        self.tick(0)
        [inc] = self.incidents()
        self.assertEqual(inc["actual_channel"], "none")
        self.assertFalse(inc["last_switch_ok"])
        self.assertEqual((inc["switch_ok_count"], inc["switch_failed_count"]), (1, 1))
        self.assertIn("最近一次切换失败", self.sent[0][1])

    def test_persistent_probe_failure_then_probe_recovery(self):
        self.fail_with_fallback()
        mon.record_probe("claude", False, "auth", now=NOW - timedelta(minutes=5))
        self.tick(0)
        [inc] = self.incidents()
        self.assertEqual(inc["state"], "auth_expired")
        self.assertEqual(inc["recovery_checks"], [{"ts": _at(-5), "ok": False, "failure_class": "auth"}])
        mon.record_probe("claude", True, now=NOW + timedelta(minutes=20))
        self.tick(30)
        self.tick(60)
        [inc] = self.incidents()
        self.assertEqual((inc["state"], inc["recovered_by"], inc["ended_at"]),
                         ("recovered", "probe", _at(20)))
        self.assertEqual([c["ok"] for c in inc["recovery_checks"]], [False, True])
        self.assertEqual(self.levels(), ["warning", "recovery"])
        self.assertIn("恢复探测", self.sent[1][1])

    def test_cache_hit_is_traced_but_never_counts_as_recovery(self):
        self.fail_with_fallback()
        self.add({"ts": _at(-2), "provider": "Claude", "status": "cache_hit", "caller": "gate"})
        result = self.tick(0)
        self.assertEqual(result["channels"]["claude"]["state"], "failing")
        [inc] = self.incidents()
        self.assertEqual(inc["state"], "auth_expired")
        self.assertTrue(inc["calls"][-1]["cached"])
        self.assertEqual(inc["switch_ok_count"], 4)

    def test_new_expiry_after_recovery_opens_new_incident(self):
        self.add(_claude(-50), _claude(-40, "ok"), _claude(-10))
        self.tick(0)
        self.tick(5)
        self.assertEqual([i["state"] for i in self.incidents()], ["recovered", "auth_expired"])
        self.assertEqual(self.sent, [])   # 未达告警阈值: 只留痕不打扰

    def test_non_auth_failure_creates_no_incident(self):
        self.add(_claude(-30, "claude_timeout"), _codex(-29))
        self.tick(0)
        self.assertEqual(self.incidents(), [])

    def test_incident_failure_does_not_block_existing_alert(self):
        self.fail_with_fallback()
        with patch.object(mon, "update_incidents", side_effect=RuntimeError("boom")):
            result = self.tick(0)
        self.assertEqual(result["incident_error"], "RuntimeError")
        self.assertEqual(self.levels(), ["warning"])

    def test_unwritable_probe_log_is_silent(self):
        with patch.object(mon, "PROBE_LOG_PATH", mon.PROBE_LOG_PATH.parent):
            mon.record_probe("claude", True)

    def test_credentials_never_reach_alerts_or_files(self):
        fake_key = "s" + "k-" + "x" * 24   # 运行时拼接, 避免源码里出现像密钥的字面量
        leaked = (f"{AUTH} Authorization: Bearer {PLACEHOLDER} "
                  + "access" + f'_token="{PLACEHOLDER}" key {fake_key}')
        cleaned = mon.scrub(leaked)
        self.assertNotIn(PLACEHOLDER, cleaned)
        self.assertNotIn(fake_key, cleaned)
        self.assertIn("401", cleaned)
        self.add(*[_claude(m, leaked) for m in (-120, -90, -60)])
        self.tick(0)
        written = "".join(m for _, m in self.sent)
        written += mon.STATE_PATH.read_text(encoding="utf-8")
        written += mon.INCIDENT_PATH.read_text(encoding="utf-8")
        self.assertNotIn(PLACEHOLDER, written)
        self.assertNotIn(fake_key, written)

    def test_diag_probe_outcome_is_recorded_without_raw_status(self):
        with patch.object(diag.claude_gate, "record_cli_failure", return_value={"channel": "claude"}):
            diag._emit_probe_outcome("claude", False, f"exit=1 stderr=401 {PLACEHOLDER}")
            diag._emit_probe_outcome("codex", False, "no_probe")
        text = mon.PROBE_LOG_PATH.read_text(encoding="utf-8")
        self.assertNotIn(PLACEHOLDER, text)
        [row] = [json.loads(line) for line in text.splitlines()]
        self.assertEqual((row["channel"], row["ok"], row["failure_class"]), ("claude", False, "auth"))


if __name__ == "__main__":
    raise SystemExit("use: python -m unittest discover -s tests -t .")

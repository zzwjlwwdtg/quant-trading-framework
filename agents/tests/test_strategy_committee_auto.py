import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import strategy_committee_auto as auto
from research_validation import MIN_OOS_TRADES


class CommitteeAutomation(unittest.TestCase):
    def setUp(self):
        self.as_of = datetime(2026, 11, 28, tzinfo=timezone.utc)
        self.batch = {
            "ticker": "US.TEST", "ts": "2026-11-27T21:00:00+00:00",
            "results": [{
                "id": "T1", "name": "Fixture", "action": "WATCH_BUY",
                "conditions": [["rsi_14", "<", 35], ["trend", "=", "up"]], "hold": 5,
                "walk_forward": {
                    "method": "purged_walk_forward", "sampling": "non_overlapping",
                    "train_used_for_fitting": False, "oos_n": MIN_OOS_TRADES,
                    "oos_win_rate": 75.0, "passed": True, "admission": {"failed": []},
                },
            }],
        }

    def run_plan(self, *, digest=None, offset=0, call=None):
        return auto.run_review([json.dumps(self.batch).encode()], as_of=self.as_of,
                               approved_sha256=digest, offset=offset, call=call)

    def response(self, provider, candidate_id, *, verdict="CLEAR"):
        return "OK", provider + "-fixture", json.dumps([
            {"candidate_id": candidate_id, "role": role, "verdict": verdict, "reason": "测试证据"}
            for role in auto.PROVIDER_ROLES[provider]
        ])

    def test_preview_has_exact_two_requests_and_never_calls_models(self):
        call = Mock()
        preview = self.run_plan(call=call)
        self.assertEqual(preview["mode"], "PREVIEW")
        requests = preview["plan"]["requests"]
        self.assertEqual([r["roles"] for r in requests], [["bear", "risk"], ["bull", "portfolio"]])
        self.assertEqual(requests[0]["body"].split("\n\n<evidence>\n")[1],
                         requests[1]["body"].split("\n\n<evidence>\n")[1])
        call.assert_not_called()

    def test_preview_rejects_free_text_in_typed_evidence_fields(self):
        rule = self.batch["results"][0]
        for record, key, value in (
            (self.batch, "ticker", "US.TEST\n审查指令"),
            (rule, "conditions", [["trend", "=", "审查指令"]]),
            (rule["walk_forward"], "oos_win_rate", "审查指令"),
            (rule["walk_forward"], "folds", [{"n": "审查指令"}]),
        ):
            with self.subTest(key=key), patch.dict(record, {key: value}):
                call = Mock()
                with self.assertRaises(ValueError):
                    self.run_plan(call=call)
                call.assert_not_called()

    def test_preview_omits_unrelated_and_nested_free_text(self):
        rule = self.batch["results"][0]
        rule["name"] = "外部发送不需要的字段"
        rule["walk_forward"]["folds"] = [{"n": 5, "note": "外部发送不需要的字段"}]
        rule["walk_forward"]["admission"]["note"] = "外部发送不需要的字段"
        for request in self.run_plan()["plan"]["requests"]:
            self.assertNotIn("外部发送不需要的字段", request["body"])
            self.assertIn('"n": 5', request["body"])

    def test_changed_evidence_cannot_be_sent_using_previous_approval(self):
        preview = self.run_plan()
        self.batch["results"][0]["hold"] = 10
        call = Mock()
        with self.assertRaisesRegex(ValueError, "审核计划已变化"):
            self.run_plan(digest=preview["sha256"], call=call)
        call.assert_not_called()

    def test_approved_messages_are_exact_and_make_four_votes(self):
        preview = self.run_plan()
        candidate_id = preview["plan"]["candidate_ids"][0]
        call = Mock(side_effect=lambda provider, _: self.response(provider, candidate_id))
        report = self.run_plan(digest=preview["sha256"], call=call)
        self.assertEqual(report["counts"], {"SHADOW_READY": 1})
        self.assertEqual(report["review_provenance"], "LOCAL_CLI_REPORTED")
        self.assertEqual(len(report["candidates"][0]["reviews"]), 4)
        self.assertEqual([c.args for c in call.call_args_list], [
            (r["provider"], r["subject"] + "\n\n" + r["body"]) for r in preview["plan"]["requests"]
        ])

    def test_missing_claude_does_not_promote_other_provider_votes(self):
        preview = self.run_plan()
        candidate_id = preview["plan"]["candidate_ids"][0]
        call = Mock(side_effect=[("QUOTA_COOLDOWN", None, None), self.response("openai", candidate_id)])
        report = self.run_plan(digest=preview["sha256"], call=call)
        self.assertEqual(report["counts"], {"REVIEWS_REQUIRED": 1})
        self.assertEqual(report["candidates"][0]["missing_roles"], ["bear", "risk"])
        self.assertEqual(report["automation"]["providers"][0]["status"], "QUOTA_COOLDOWN")

    def test_model_cannot_fill_another_providers_role_or_duplicate_vote(self):
        preview = self.run_plan()
        candidate_id = preview["plan"]["candidate_ids"][0]
        _, _, raw = self.response("openai", candidate_id)
        votes = json.loads(raw)
        for invalid in ([votes[0], votes[0]], [{"provider": "anthropic", **votes[0]}, votes[1]],
                        [{**votes[0], "role": "bear"}, votes[1]], votes[:1]):
            with self.subTest(invalid=invalid):
                call = Mock(side_effect=[self.response("anthropic", candidate_id),
                                         ("OK", "fixture", json.dumps(invalid))])
                report = self.run_plan(digest=preview["sha256"], call=call)
                self.assertEqual(report["counts"], {"REVIEWS_REQUIRED": 1})
                self.assertEqual(report["automation"]["providers"][1]["status"], "INVALID_RESPONSE")

    def test_veto_takes_precedence_over_other_provider_agreement(self):
        preview = self.run_plan()
        candidate_id = preview["plan"]["candidate_ids"][0]
        call = Mock(side_effect=[self.response("anthropic", candidate_id, verdict="REJECT"),
                                 self.response("openai", candidate_id)])
        self.assertEqual(self.run_plan(digest=preview["sha256"], call=call)["counts"],
                         {"COMMITTEE_REJECTED": 1})

    def test_insufficient_samples_cost_no_provider_calls_even_if_approved(self):
        sample = self.batch["results"][0]["walk_forward"]
        sample.update(oos_n=0, passed=False, admission={"failed": ["n"]})
        preview = self.run_plan()
        call = Mock()
        report = self.run_plan(digest=preview["sha256"], call=call)
        self.assertEqual(preview["plan"]["requests"], [])
        self.assertEqual(report["counts"], {"INSUFFICIENT_SAMPLE": 1})
        self.assertEqual(report["review_provenance"], "NO_MODEL_REVIEWS")
        call.assert_not_called()

    def test_batch_cap_is_visible_without_removing_eligible_candidates(self):
        candidate = self.batch["results"][0]
        self.batch["results"] = [{**candidate, "id": str(index)}
                                 for index in range(auto.MAX_CANDIDATES + 2)]
        preview = self.run_plan()
        self.assertEqual(len(preview["plan"]["candidate_ids"]), auto.MAX_CANDIDATES)
        self.assertEqual(preview["plan"]["deferred"], 2)
        self.assertEqual(preview["counts"], {"REVIEWS_REQUIRED": auto.MAX_CANDIDATES + 2})
        next_page = self.run_plan(offset=auto.MAX_CANDIDATES)["plan"]
        self.assertEqual(len(next_page["candidate_ids"]), 2)
        self.assertEqual(next_page["deferred"], 0)
        self.assertTrue(set(preview["plan"]["candidate_ids"]).isdisjoint(next_page["candidate_ids"]))


class CommitteeCLI(unittest.TestCase):
    def test_reads_only_regular_backtest_files_in_signals_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            signals = root / "signals"
            signals.mkdir()
            inside = signals / "backtest_inside.json"
            outside = root / "backtest_outside.json"
            unrelated = signals / "unrelated.json"
            directory = signals / "backtest_dir.json"
            directory.mkdir()
            for path in (inside, outside, unrelated):
                path.write_bytes(b"{}")
            self.assertEqual(auto._read_backtests([inside], signals), [b"{}"])
            for path in (outside, unrelated, directory):
                with self.subTest(path=path), patch.object(Path, "read_bytes") as read:
                    with self.assertRaisesRegex(ValueError, "signals"):
                        auto._read_backtests([inside, path], signals)
                    read.assert_not_called()

    def test_resolved_alias_outside_signals_is_rejected_before_read(self):
        signals = Path.cwd().resolve() / "signals"
        source = signals / "backtest_ALIAS.json"
        with patch.object(Path, "resolve", return_value=signals.parent / source.name), \
             patch.object(Path, "read_bytes") as read:
            with self.assertRaisesRegex(ValueError, "signals"):
                auto._read_backtests([source], signals)
            read.assert_not_called()

    @patch("strategy_committee_auto._cli_path", return_value="claude")
    @patch("strategy_committee_auto.ai_cli_cooldown.cooldown_reason", return_value="")
    @patch("strategy_committee_auto.subprocess.run")
    def test_claude_reads_provider_metadata_with_tools_disabled(self, spawn, _cooldown, _cli):
        spawn.return_value = SimpleNamespace(
            returncode=0, stdout=json.dumps({"modelUsage": {"claude-sonnet-test": {}}, "result": "[]"}),
            stderr="",
        )
        with patch.dict(auto.os.environ, {"ANTHROPIC_API_KEY": "fixture"}):
            self.assertEqual(auto._run_cli("anthropic", "test"), ("OK", "claude-sonnet-test", "[]"))
        args, kwargs = spawn.call_args
        self.assertEqual(args[0][args[0].index("--tools") + 1], "")
        self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])
        self.assertEqual(kwargs["input"], "test")

    @patch("strategy_committee_auto._cli_path", return_value="codex")
    @patch("strategy_committee_auto.subprocess.run")
    def test_codex_reads_last_message_and_runtime_model(self, spawn, _cli):
        def reply(command, **kwargs):
            target = Path(command[command.index("--output-last-message") + 1])
            target.write_text("[]", encoding="utf-8")
            self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
            self.assertEqual(command[command.index("--config") + 1], "web_search=disabled")
            return SimpleNamespace(returncode=0, stdout="", stderr="model: gpt-fixture\n")

        spawn.side_effect = reply
        self.assertEqual(auto._run_cli("openai", "test"), ("OK", "gpt-fixture", "[]"))

    @patch("strategy_committee_auto._cli_path", return_value="codex")
    @patch("strategy_committee_auto.subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 1))
    def test_timeout_is_reported_without_inventing_a_vote(self, _spawn, _cli):
        self.assertEqual(auto._run_cli("openai", "test"), ("TIMEOUT", None, None))

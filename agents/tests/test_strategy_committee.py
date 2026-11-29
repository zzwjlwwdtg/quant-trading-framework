import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from research_validation import MIN_OOS_TRADES
from strategy_committee import ROLES, build_report


class StrategyCommittee(unittest.TestCase):
    def setUp(self):
        self.source_zone = ZoneInfo("Asia/Tokyo")
        self.as_of = datetime(2026, 11, 28, tzinfo=timezone.utc)
        self.batch = {"ticker": "US.GLD", "ts": "2026-11-27T23:25:01", "results": [{
            "id": "G1", "name": "示例规则", "action": "WATCH_BUY", "hold": 5,
            "conditions": [["rsi_zone", "==", "oversold"]],
            "walk_forward": {
                "method": "purged_walk_forward", "sampling": "non_overlapping",
                "train_used_for_fitting": False, "oos_n": MIN_OOS_TRADES, "passed": True,
                "admission": {"failed": []},
            },
        }]}

    def report(self, reviews=()):
        raw = json.dumps(self.batch).encode()
        return build_report([raw], list(reviews), as_of=self.as_of, source_zone=self.source_zone)

    def reviews(self):
        candidate_id = self.report()["candidates"][0]["candidate_id"]
        return [
            {"candidate_id": candidate_id, "role": role,
             "provider": "openai" if role in ("bull", "portfolio") else "anthropic",
             "model": "fixture", "verdict": "CLEAR", "reason": "测试意见"}
            for role in ROLES
        ]

    def test_no_reviews_keeps_validated_rule_waiting(self):
        report = self.report()
        row = report["candidates"][0]
        self.assertEqual(report["scope"], "OFFLINE_SHADOW_RESEARCH")
        self.assertEqual(report["review_provenance"], "SELF_REPORTED_UNVERIFIED")
        self.assertEqual(report["counts"], {"REVIEWS_REQUIRED": 1})
        self.assertEqual(row["backtest_at"], "2026-11-27T23:25:01+09:00")
        self.assertTrue(row["timezone_assumed"])
        self.assertEqual(row["missing_roles"], list(ROLES))

    def test_pass_requires_all_roles_and_two_providers(self):
        reviews = self.reviews()
        self.assertEqual(self.report(reviews[:-1])["counts"], {"REVIEWS_REQUIRED": 1})
        self.assertEqual(self.report(reviews)["counts"], {"SHADOW_READY": 1})
        for review in reviews:
            review["provider"] = "OpenAI"
        self.assertEqual(self.report(reviews)["counts"], {"INDEPENDENT_PROVIDER_REQUIRED": 1})

    def test_concern_or_veto_takes_precedence_over_agreement(self):
        reviews = self.reviews()
        reviews[2]["verdict"] = "CONCERN"
        self.assertEqual(self.report(reviews)["counts"], {"NEEDS_FOLLOWUP": 1})
        reviews[1]["verdict"] = "REJECT"
        self.assertEqual(self.report(reviews)["counts"], {"COMMITTEE_REJECTED": 1})

    def test_single_veto_preserves_missing_roles(self):
        review = self.reviews()[2]
        review["verdict"] = "REJECT"
        row = self.report([review])["candidates"][0]
        self.assertEqual(row["disposition"], "COMMITTEE_REJECTED")
        self.assertEqual(row["missing_roles"], ["bull", "bear", "portfolio"])

    def test_invalid_oos_minimum_rejects_even_claimed_pass(self):
        self.batch["results"][0]["walk_forward"]["oos_n"] = 0
        for minimum in (0, -1, True, 20.0):
            with self.subTest(minimum=minimum), patch("strategy_committee.MIN_OOS_TRADES", minimum):
                with self.assertRaisesRegex(ValueError, "MIN_OOS_TRADES 必须为正整数"):
                    self.report()

    def test_unanimous_review_cannot_override_missing_samples(self):
        evidence = self.batch["results"][0]["walk_forward"]
        evidence.update(oos_n=MIN_OOS_TRADES - 1, passed=False, admission={"failed": ["n"]})
        self.assertEqual(self.report(self.reviews())["counts"], {"INSUFFICIENT_SAMPLE": 1})

    def test_separates_insufficient_evidence_from_negative_oos_result(self):
        evidence = self.batch["results"][0]["walk_forward"]
        evidence.update(passed=False, admission={"failed": ["avg_ret"]})
        self.assertEqual(self.report()["counts"], {"BACKTEST_REJECTED": 1})
        evidence.pop("admission")
        self.assertEqual(self.report()["counts"], {"EVIDENCE_MISSING": 1})

    def test_changing_evidence_invalidates_previous_reviews(self):
        reviews = self.reviews()
        self.batch["results"][0]["hold"] += 1
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.report(reviews)

    def test_duplicate_opinion_does_not_replace_original(self):
        reviews = self.reviews()
        with self.assertRaisesRegex(ValueError, "重复审核"):
            self.report(reviews + [reviews[0]])

    def test_provider_alias_cannot_claim_an_independent_vote(self):
        reviews = self.reviews()
        reviews[1]["provider"] = "openai_staging"
        with self.assertRaisesRegex(ValueError, "不支持的审核供应商"):
            self.report(reviews)

    def test_naive_timestamp_requires_explicit_source_zone(self):
        raw = json.dumps(self.batch).encode()
        with self.assertRaisesRegex(ValueError, "缺少时区"):
            build_report([raw], [], as_of=self.as_of)

    def test_report_time_must_include_timezone(self):
        self.as_of = self.as_of.replace(tzinfo=None)
        with self.assertRaisesRegex(ValueError, "as_of 必须带时区"):
            self.report()

    def test_offset_timestamp_does_not_assume_legacy_source_zone(self):
        self.batch["ts"] = "2026-11-27T22:00:00+00:00"
        row = self.report()["candidates"][0]
        self.assertEqual(row["backtest_at"], self.batch["ts"])
        self.assertFalse(row["timezone_assumed"])

    def test_future_cache_is_rejected_at_replay_time(self):
        self.source_zone = ZoneInfo("UTC")
        for value in ("2026-11-28T01:00:00", "2026-11-28T01:00:00+00:00"):
            with self.subTest(value=value):
                self.batch["ts"] = value
                with self.assertRaisesRegex(ValueError, "晚于报告时点"):
                    self.report()


if __name__ == "__main__":
    raise SystemExit("Run in the isolated repository with unittest discover.")

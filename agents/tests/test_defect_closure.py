"""缺陷闭环汇总的只读回归测试。"""
import copy
import unittest

from data_quality import summarize_defect_closure


class DefectClosureTests(unittest.TestCase):
    def setUp(self):
        self.inventory = {"generated_at": "2026-12-03T00:00:00+00:00", "defects": []}
        self.failure = self.check("2026-12-01T00:00:00+00:00", "critical")
        self.repair = {
            "file": "A_latest.json", "code": "invalid_price",
            "evidence_id": "repair-1", "source": "工单",
            "description": "修复价格来源", "repaired_at": "2026-12-02T00:00:00+00:00",
        }

    def check(self, at, result, **extra):
        return {
            "file": "A_latest.json", "code": "invalid_price",
            "checked_at": at, "result": result, "source": "字段审计", **extra,
        }

    def summary(self, checks, evidence=None):
        return summarize_defect_closure(
            self.inventory, checks, repair_evidence=evidence,
        )["defects"][0]

    def test_continuing_and_current_inventory_override(self):
        self.assertEqual(self.summary([self.failure])["status"], "ongoing")
        self.inventory["defects"] = [{
            "file": "A_latest.json", "impact_class": "possible",
            "issues": [{"code": "invalid_price", "level": "critical", "consumers": []}],
        }]
        verified = self.check("2026-12-03T00:00:00+00:00", "verified", evidence_id="repair-1")
        result = self.summary([self.failure, verified], [self.repair])
        self.assertEqual(result["status"], "ongoing")
        self.assertIn("market.price", result["fields"])

    def test_recurrence_supersedes_earlier_verification(self):
        verified = self.check("2026-12-03T00:00:00+00:00", "verified", evidence_id="repair-1")
        recurrence = self.check("2026-12-04T00:00:00+00:00", "critical")
        result = self.summary([recurrence, self.failure, verified], [self.repair])
        self.assertEqual(result["status"], "ongoing")
        self.assertEqual(result["first_seen"], self.failure["checked_at"])
        self.assertEqual(result["last_seen"], recurrence["checked_at"])

    def test_missing_or_invalid_verification_never_closes(self):
        recovered = self.check("2026-12-03T00:00:00+00:00", "recovered")
        result = self.summary([self.failure, recovered], [self.repair])
        self.assertEqual(result["status"], "recovered_pending_verification")
        verified = self.check("2026-12-03T00:00:00+00:00", "verified", evidence_id="repair-1")
        self.assertEqual(
            self.summary([self.failure, verified])["status"],
            "recovered_pending_verification",
        )
        verified["checked_at"] = "2026-12-03T00:00:00"
        self.assertEqual(self.summary([self.failure, verified], [self.repair])["status"], "ongoing")

    def test_verified_closure_and_inputs_unchanged(self):
        verified = self.check("2026-12-03T00:00:00+00:00", "verified", evidence_id="repair-1")
        checks, evidence = [self.failure, verified], [self.repair]
        before = copy.deepcopy((self.inventory, checks, evidence))
        result = self.summary(checks, evidence)
        self.assertEqual(result["status"], "verified_closed")
        self.assertEqual(result["latest_check"]["source"], "字段审计")
        self.assertEqual(result["repair_evidence"][0]["source"], "工单")
        self.assertEqual((self.inventory, checks, evidence), before)


if __name__ == "__main__":
    unittest.main()

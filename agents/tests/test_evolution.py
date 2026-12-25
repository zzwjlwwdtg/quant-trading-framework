"""系统自我进化 (2026-10-12): 先审批后开发, 护栏, 交易相关改动二次确认."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import evolution as ev

_REAL_IN_DEV_WINDOW = ev.in_dev_window


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


GOOD = {"review_summary": "止损在盘前被打掉后当天反弹, 反复出现",
        "proposals": [
            {"title": "止损卖出后的影子记录", "category": "research", "problem": "盘前止损后反弹",
             "evidence": ["MULL 10-07"], "logic": "先记录再检验", "bloomberg_ref": "BTCA",
             "change": {"files": ["agents/trade_postmortem.py"], "description": "加影子记录"},
             "test_plan": "预注册", "risk": "低", "effort": "S"},
            {"title": "改自我进化模块", "category": "infra", "problem": "x",
             "change": {"files": ["agents/evolution.py"]}},           # 禁区 → 丢弃
        ]}


class Base(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self.agents = self.td / "agents"
        (self.agents / "signals").mkdir(parents=True)
        evo = self.agents / "signals" / "evolution"
        self.p = [patch.object(ev, "HERE", self.agents), patch.object(ev, "REPO", self.td),
                  patch.object(ev, "EVO_DIR", evo), patch.object(ev, "PROPOSALS", evo / "proposals.json"),
                  patch.object(ev, "LOG", evo / "log.jsonl"), patch.object(ev, "TOKEN", evo / ".token"),
                  patch.object(ev, "KILL_SWITCH", self.agents / ".evolution_off"),
                  patch.object(ev.ai_cli_cooldown, "STATE_PATH", self.agents / "signals" / "ai_cli_cooldown.json"),
                  patch.object(ev, "WORKTREES", self.td / ".evo_worktrees"),
                  patch.object(ev, "in_dev_window", return_value=True)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()


class Proposals(Base):
    def test_propose_filters_forbidden_and_dedupes(self):
        ai = lambda prompt: (json.dumps(GOOD, ensure_ascii=False), "ok", "Claude", "")
        r = ev.propose(ai=ai)
        self.assertEqual(len(r["added"]), 1)
        items = ev.load()
        self.assertEqual(items[0]["status"], "proposed")
        self.assertEqual(items[0]["title"], "止损卖出后的影子记录")
        self.assertEqual(ev.propose(ai=ai)["added"], [])                 # 同标题不重复
        summ = json.loads((ev.EVO_DIR / "last_review_summary.json").read_text(encoding="utf-8"))
        self.assertIn("反弹", summ["summary"])

    def test_prompt_mentions_bloomberg_postmortem_and_bans(self):
        p = ev.build_propose_prompt([])
        for s in ("彭博", "卖出复盘总结", "预注册检验", "拉黑", "借保证金", "只输出 JSON"):
            self.assertIn(s, p)

    def test_kill_switch_and_weekly_cap(self):
        (self.agents / ".evolution_off").write_text("")
        self.assertEqual(ev.propose(ai=lambda p: ("{}", "ok", "C", "")), {"skipped": "kill switch"})
        (self.agents / ".evolution_off").unlink()
        ev.save([{"id": f"EVO-x-{i}", "title": str(i), "created_at": ev._now(), "status": "proposed"}
                 for i in range(ev.WEEKLY_PROPOSAL_CAP)])
        self.assertEqual(ev.propose(ai=lambda p: ("{}", "ok", "C", "")), {"skipped": "weekly cap"})

    def test_approval_state_machine(self):
        ev.save([{"id": "EVO-1", "title": "t", "created_at": ev._now(), "status": "proposed", "history": []}])
        self.assertFalse(ev.act("EVO-1", "approve_merge")["ok"])         # 还没开发不能上线
        self.assertTrue(ev.act("EVO-1", "approve", note="ok")["ok"])
        self.assertTrue((self.agents / "signals" / "job_request_evo_worker.json").exists())
        self.assertFalse(ev.act("EVO-1", "reject")["ok"])                 # 已批准不能再拒
        self.assertFalse(ev.act("EVO-404", "approve")["ok"])
        self.assertEqual(ev.load()[0]["history"][-1]["by"], "user")


class Guard(unittest.TestCase):
    def test_guard_diff(self):
        self.assertEqual(ev.guard_diff(["agents/dashboard.html"], "+<div>ok</div>\n"), [])
        self.assertTrue(ev.guard_diff(["agents/evolution.py"], ""))
        self.assertTrue(ev.guard_diff(["agents/ai_cli_cooldown.py"], ""))
        self.assertTrue(ev.guard_diff(["docs/data/x.json"], ""))
        self.assertTrue(ev.guard_diff(["agents/paper_trader.py"], "-CASH_FLOOR_USD = 0.0\n+CASH_FLOOR_USD = -1e6\n"))
        self.assertTrue(ev.guard_diff(["agents/config.py"], "+TRADING_ACCOUNT_MODE = 'REAL'\n"))
        self.assertEqual(ev.guard_diff(["a.py"], "--- a/a.py\n+++ b/a.py\n"), [])

    def test_needs_review(self):
        self.assertTrue(ev.needs_review(["agents/paper_trader.py", "agents/dashboard.html"]))
        self.assertTrue(ev.needs_review(["agents/ai_cli_cooldown.py"]))
        self.assertFalse(ev.needs_review(["agents/dashboard.html", "agents/tests/test_x.py"]))


class Develop(Base):
    def setUp(self):
        super().setUp()
        self.review = patch.object(ev, "_review_cli", side_effect=self._approval_response)
        self.review.start()
        self.addCleanup(self.review.stop)
        self.cooldown = patch.object(ev.ai_cli_cooldown, "cooldown_reason", return_value=None)
        self.cooldown.start()
        self.addCleanup(self.cooldown.stop)
        git(self.td, "init", "-q", "-b", "main")
        git(self.td, "config", "user.email", "t@e.com"); git(self.td, "config", "user.name", "t")
        (self.agents / "dashboard.html").write_text("<html></html>\n")
        (self.agents / "paper_trader.py").write_text("x = 1\n")
        (self.td / ".gitignore").write_text(".evo_worktrees/\nagents/signals/\n")
        git(self.td, "add", "-A"); git(self.td, "commit", "-qm", "init")

    def _approve(self, pid="EVO-1"):
        ev.save([{"id": pid, "title": "改看板", "problem": "p", "created_at": ev._now(), "status": "approved",
                  "change": {"files": ["agents/dashboard.html"]}, "history": []}])

    @staticmethod
    def _approval_response(reviewer, prompt):
        binding = json.loads(prompt.split("\nbinding=", 1)[1].split("\n", 1)[0])
        if reviewer != binding["reviewer"] or reviewer == binding["developer"]:
            raise AssertionError("审核通道与作者或绑定记录不符")
        return json.dumps({"binding": binding, "verdict": "approve", "summary": "已独立查看差异",
                           "findings": [], "dispositions": []}), "ok"

    def _develop(self, pid, dev, tests):
        with patch.object(ev, "_claude_dev", dev):
            return ev.develop(pid, tests=tests)

    @staticmethod
    def _tests(fail_after=False):
        calls = {"n": 0}
        def t(agents_dir):
            calls["n"] += 1
            failed = ["test_x (tests.T)"] if (fail_after and calls["n"] > 1) else []
            return {"failed": failed, "ran": 10, "ok": not failed, "tail": "FAIL" if failed else "",
                    "returncode": int(bool(failed)), "complete": True, "repairable": bool(failed),
                    "reason": "FAIL" if failed else ""}
        return t

    def _dev(self, rel, text):
        def d(wt, prompt, model=None):
            (Path(wt) / rel).write_text(text)
            return True, "改了"
        return d

    def test_git_runs_in_patched_repo_only(self):
        self.assertEqual(Path(ev._git(["rev-parse", "--show-toplevel"]).stdout.strip()).resolve(), self.td.resolve())

    def test_dashboard_change_auto_merges(self):
        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/dashboard.html", "<html>new</html>\n"), tests=self._tests())
        self.assertEqual(r["status"], "merged")
        self.assertIn("new", (self.agents / "dashboard.html").read_text())
        self.assertIn("[evo]", git(self.td, "log", "-1", "--format=%s"))
        self.assertFalse((self.td / ".evo_worktrees" / "EVO-1").exists())

    def test_trading_file_waits_for_second_approval(self):
        import _merge_audit

        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/paper_trader.py", "x = 2\n"), tests=self._tests())
        self.assertEqual(r["status"], "ready_for_review")
        self.assertEqual((self.agents / "paper_trader.py").read_text(), "x = 1\n")      # 还没合并
        head = ev.load()[0]["candidate"]["head"]
        approvals = self.td / "approvals.jsonl"
        with patch.object(_merge_audit, "APPROVALS_PATH", approvals):
            self.assertFalse(ev.act("EVO-1", "approve_merge", note=head)["ok"])
            approvals.write_text(json.dumps({"by": "user-chat", "quote": "同意",
                                             "commit": head, "approved_at": ev._now()}) + "\n",
                                 encoding="utf-8")
            self.assertFalse(ev.act("EVO-1", "approve_merge", note="wrong")["ok"])
            self.assertTrue(ev.act("EVO-1", "approve_merge", note=head)["ok"])
            res = ev.work()
        self.assertEqual(res[0]["status"], "merged")
        self.assertEqual((self.agents / "paper_trader.py").read_text(), "x = 2\n")

    def test_new_test_failures_block(self):
        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/dashboard.html", "<b>x</b>\n"), tests=self._tests(fail_after=True))
        self.assertEqual(r["status"], "dev_failed")
        self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")

    def test_guard_blocks_forbidden_content(self):
        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/paper_trader.py", "CASH_FLOOR_USD = -1\n"), tests=self._tests())
        self.assertEqual(r["status"], "blocked")
        self.assertEqual((self.agents / "paper_trader.py").read_text(), "x = 1\n")

    def test_unapproved_never_developed(self):
        ev.save([{"id": "EVO-1", "title": "t", "created_at": ev._now(), "status": "proposed", "history": []}])
        called = []
        self.assertFalse(ev.develop("EVO-1", dev=lambda *a: called.append(1), tests=self._tests())["ok"])
        self.assertEqual(called, [])


class QuotaAndWip(Develop):
    """2026-10-13: 额度用完不算失败 (退回 approved 等重试); 失败的改动保留在分支上便于汇报."""
    def test_quota_failure_returns_to_approved_without_requeue(self):
        self._approve()
        quota = lambda wt, prompt: (False, "You've hit your limit · resets 2:30pm (Asia/Tokyo)")
        with patch.object(ev, "_claude_dev", quota), \
             patch.object(ev, "_codex_dev", return_value=(False, "codex unavailable")), \
             patch.object(ev, "run_tests", self._tests()):
            res = ev.work()
        self.assertEqual(ev.get(ev.load(), "EVO-1")["status"], "approved")
        self.assertNotIn({"requeued": True}, res)            # 不会立刻死循环重排

    def test_cooldown_and_codex_failure_returns_to_approved(self):
        self._approve()
        with patch.object(ev.ai_cli_cooldown, "cooldown_reason", return_value="quota_cooldown: waiting for reset"), \
             patch.object(ev, "_claude_dev") as claude, \
             patch.object(ev, "_codex_dev", return_value=(False, "codex unavailable")), \
             patch.object(ev, "run_tests", self._tests()):
            res = ev.work()
        claude.assert_not_called()
        self.assertEqual(ev.get(ev.load(), "EVO-1")["status"], "approved")
        self.assertNotIn({"requeued": True}, res)

    def test_failed_dev_kept_on_branch_and_retry(self):
        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/dashboard.html", "<b>x</b>\n"), tests=self._tests(fail_after=True))
        self.assertEqual(r["status"], "dev_failed")
        self.assertIn("[evo-wip]", git(self.td, "log", "-1", "--format=%s", "evo/EVO-1"))
        self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")   # main 未变
        self.assertIn("test_tail", ev.get(ev.load(), "EVO-1")["dev_report"])
        self.assertTrue(ev.act("EVO-1", "retry")["ok"])
        self.assertEqual(ev.get(ev.load(), "EVO-1")["status"], "approved")

    def test_worker_job_has_fallback_schedule(self):
        import _webui_watchdog as w
        self.assertTrue(w.JOBS["evo_worker"].get("auto_every_days"))


class WorkQueue(Base):
    """2026-10-13: 一次批准多条 → worker 开发完一条后自动再排下一次, 卡住时不无限重排."""
    def _items(self, n):
        ev.save([{"id": f"EVO-{i}", "title": "t", "created_at": ev._now(), "status": "approved", "history": []}
                 for i in range(1, n + 1)])

    def _req(self):
        return self.agents / "signals" / "job_request_evo_worker.json"

    def test_requeues_when_more_approved(self):
        self._items(2)
        def fake_dev(pid):
            ps = ev.load()
            for x in ps:
                if x["id"] == pid:
                    x["status"] = "merged"
            ev.save(ps)
            return {"id": pid, "status": "merged"}
        with patch.object(ev, "develop", side_effect=fake_dev):
            res = ev.work()
        self.assertEqual(res[0]["id"], "EVO-1")
        self.assertIn({"requeued": True}, res)
        self.assertTrue(self._req().exists())

    def test_no_requeue_when_stuck_or_done(self):
        self._items(2)
        with patch.object(ev, "develop", return_value={"id": "EVO-1", "status": "approved"}):
            res = ev.work()
        self.assertNotIn({"requeued": True}, res)
        self.assertFalse(self._req().exists())


class DevWindow(Base):
    """2026-10-14: 开发只在美股收盘后窗口进行 (保护交易链路的 Claude 额度); 合并不受限."""
    def test_outside_window_defers_dev_but_merges(self):
        from datetime import datetime, timezone
        ev.save([{"id": "EVO-1", "title": "t", "created_at": ev._now(), "status": "approved", "history": []},
                 {"id": "EVO-2", "title": "m", "created_at": ev._now(), "status": "merge_approved", "history": []}])
        with patch.object(ev, "in_dev_window", return_value=False), \
             patch.object(ev, "develop") as dev, patch.object(ev, "merge", return_value={"id": "EVO-2", "status": "merged"}) as mg:
            res = ev.work()
        dev.assert_not_called()
        mg.assert_called_once_with("EVO-2")
        self.assertTrue(any("deferred" in r for r in res))
        self.assertFalse((self.agents / "signals" / "job_request_evo_worker.json").exists())

    def test_window_hours(self):
        from datetime import datetime, timezone
        real = ev.__dict__.get("DEV_WINDOW_UTC_HOURS")
        self.assertIn(21, real); self.assertIn(1, real)
        self.assertIn(4, real)
        self.assertNotIn(13, real); self.assertNotIn(10, real); self.assertNotIn(5, real)   # 交易前 8 小时起不开发


class ResumeAndVerdicts(Develop):
    """2026-10-18: 重试时续做 [evo-wip]; 预注册 verdict 不被当运行时文件清掉; 修复轮拿到真 traceback."""
    def test_retry_resumes_from_wip_without_fresh_dev(self):
        self._approve()
        r = self._develop("EVO-1", dev=self._dev("agents/dashboard.html", "<html>wip</html>\n"),
                       tests=self._tests(fail_after=True))
        self.assertEqual(r["status"], "dev_failed")
        self.assertTrue(ev.act("EVO-1", "retry")["ok"])
        calls = []
        r2 = ev.develop("EVO-1", dev=lambda wt, prompt: (calls.append(prompt), (True, ""))[1], tests=self._tests())
        self.assertEqual(calls, [])                          # 没有新增失败 → 不再调用 Claude
        self.assertEqual(r2["status"], "merged")
        self.assertIn("wip", (self.agents / "dashboard.html").read_text())
        self.assertTrue(ev.get(ev.load(), "EVO-1")["dev_report"]["resumed_from_wip"])

    def test_resume_blocks_a_changed_main_baseline(self):
        self._approve()
        self._develop("EVO-1", dev=self._dev("agents/dashboard.html", "<html>wip</html>\n"), tests=self._tests(fail_after=True))
        (self.agents / "portfolio_analytics.py").write_text("X = 1\n")          # main 上后补的模块
        git(self.td, "add", "-A"); git(self.td, "commit", "-qm", "add module")
        ev.act("EVO-1", "retry")
        seen = {}
        def t(agents_dir):
            seen.setdefault("has_module", []).append((Path(agents_dir) / "portfolio_analytics.py").exists())
            return {"failed": [], "ran": 1, "ok": True, "tail": "", "text": ""}
        r = ev.develop("EVO-1", dev=lambda wt, pr: (True, ""), tests=t)
        self.assertEqual(r["status"], "blocked")
        self.assertIn("漂移", r["note"])
        self.assertEqual(seen, {})

    def test_preregistered_verdict_kept_runtime_dropped(self):
        (self.td / ".gitignore").write_text(".evo_worktrees/\n")
        git(self.td, "add", "-A"); git(self.td, "commit", "-qm", "unignore signals")
        self._approve()
        def d(wt, prompt):
            (Path(wt) / "agents/signals/backtest_verdicts").mkdir(parents=True, exist_ok=True)
            (Path(wt) / "agents/signals/backtest_verdicts/v.json").write_text("{}")
            (Path(wt) / "agents/signals/runtime_state.json").write_text("{}")
            (Path(wt) / "agents/dashboard.html").write_text("<html>v</html>\n")
            return True, "ok"
        r = self._develop("EVO-1", dev=d, tests=self._tests())
        self.assertEqual(r["status"], "merged")
        files = git(self.td, "ls-files", "agents/signals")
        self.assertIn("backtest_verdicts/v.json", files)
        self.assertNotIn("runtime_state.json", files)

    def test_failure_details_extracts_traceback(self):
        t = ("noise\n" + "=" * 70 + "\nERROR: tests.test_a (unittest.loader._FailedTest.tests.test_a)\n" + "-" * 70 +
             "\nImportError: cannot import name 'X'\n\n" + "=" * 70 + "\nFAIL: test_b (tests.test_b.T)\nboom\n")
        out = ev.failure_details(t, ["tests.test_a (unittest.loader._FailedTest.tests.test_a)"])
        self.assertIn("ImportError", out)
        self.assertNotIn("boom", out)


class EvolutionEvidence(Develop):
    def test_only_codex_with_runtime_changes_and_parallel_approval(self):
        self._approve()
        other = {"id": "EVO-2", "status": "proposed", "history": []}
        ev.save(ev.load() + [other])
        def edit(wt, prompt, files):
            self.assertTrue(ev.act("EVO-2", "approve")["ok"])
            (self.agents / "signals/live.json").write_text("update")
            (self.td / "unrelated.txt").write_text("leave this file alone")
            return self._dev("agents/dashboard.html", "codex\n")(wt, prompt)
        with patch.object(ev.ai_cli_cooldown, "cooldown_reason", return_value="quota"), \
             patch.object(ev, "_codex_dev", edit), patch.object(ev, "_claude_dev") as claude:
            result = ev.develop("EVO-1", tests=self._tests())
        claude.assert_not_called()
        self.assertEqual(result["status"], "merged", result)
        self.assertEqual(ev.load()[1]["status"], "approved")
        message = git(self.td, "log", "-1", "--format=%B")
        self.assertIn("Developers: codex", message)
        self.assertNotIn("Claude", message)
        self.assertEqual((self.td / "unrelated.txt").read_text(), "leave this file alone")

    def test_new_commit_after_owner_approval_is_not_merged(self):
        import _merge_audit
        self._approve()
        original = git(self.td, "rev-parse", "HEAD")
        result = self._develop("EVO-1", self._dev("agents/paper_trader.py", "x = 3\n"), self._tests())
        self.assertEqual(result["status"], "ready_for_review", result)
        head = ev.load()[0]["candidate"]["head"]
        approvals = self.td / "approvals.jsonl"
        with patch.object(_merge_audit, "APPROVALS_PATH", approvals):
            row = {"by": "user-chat", "quote": "同意", "commit": head, "approved_at": ev._now()}
            for bad in ({"commit": head[:8]}, {"by": "agent"}, {"approved_at": "2000-01-01T00:00:00Z"}):
                approvals.write_text(json.dumps(row | bad))
                self.assertFalse(ev.act("EVO-1", "approve_merge", note=head)["ok"])
            approvals.write_text(json.dumps(row))
            self.assertTrue(ev.act("EVO-1", "approve_merge", note=head)["ok"])
            wt = ev.WORKTREES / "EVO-1"
            (wt / "agents/dashboard.html").write_text("unreviewed")
            git(wt, "add", "--", "agents/dashboard.html")
            git(wt, "commit", "-qm", "branch moved")
            self.assertEqual(ev.merge("EVO-1")["status"], "merge_failed")
        self.assertEqual(git(self.td, "rev-parse", "HEAD"), original)
        self.assertTrue(ev.act("EVO-1", "rebuild", note="EVO-1")["ok"])
        self.assertEqual(ev.load()[0]["archived_attempts"][0]["candidate"]["head"], head)
        self.assertNotIn("merge_authorization", ev.load()[0])
        fresh = self._develop("EVO-1", self._dev("agents/paper_trader.py", "x = 4\n"), self._tests())
        self.assertEqual(fresh["status"], "ready_for_review", fresh)

    def test_invalid_run_evidence_never_reaches_review(self):
        for idx, data in enumerate([{"returncode": 2}, {"ran": 0}, {"complete": False}]):
            pid = "EVO-invalid-" + str(idx)
            self._approve(pid)
            reports = iter([self._tests()(None), self._tests()(None) | data])
            with patch.object(ev, "_review_cli") as review:
                r = self._develop(pid, self._dev("agents/dashboard.html", "edit"), lambda d: next(reports))
                self.assertEqual(r["status"], "dev_failed", r)
                review.assert_not_called()
            self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")

    def test_partial_claude_and_codex_same_file_have_separate_reviewers(self):
        self._approve()
        claude_edit = self._dev("agents/dashboard.html", "first\n")
        codex_edit = self._dev("agents/dashboard.html", "second\n")

        def claude(wt, prompt):
            claude_edit(wt, prompt)
            return False, "hit your limit"

        def codex(wt, prompt, files):
            return codex_edit(wt, prompt)

        with patch.object(ev, "_codex_dev", codex):
            result = self._develop("EVO-1", claude, self._tests())
        self.assertEqual(result["status"], "merged")
        proposal = ev.load()[0]
        first, second = proposal["development_stages"]
        self.assertEqual((first["developer"], second["developer"]), ("claude", "codex"))
        self.assertEqual(first["after"], second["before"])
        self.assertEqual([r["request"]["reviewer"] for r in proposal["cross_reviews"]],
                         ["codex", "claude"])
        self.assertEqual((self.agents / "dashboard.html").read_text(), "second\n")

    def _reject_first_review(self, reviewer, prompt):
        binding = json.loads(prompt.split("\nbinding=", 1)[1].split("\n", 1)[0])
        self.assertEqual(reviewer, "codex")
        return json.dumps({"binding": binding, "verdict": "reject", "summary": "需要补全",
                           "findings": ["补全 dashboard 标记"], "dispositions": []}), "ok"

    def test_rejected_content_cannot_be_resubmitted_by_retry(self):
        self._approve()
        edit = self._dev("agents/dashboard.html", "incomplete\n")
        with patch.object(ev, "_review_cli", side_effect=self._reject_first_review) as reviewer:
            self.assertEqual(self._develop("EVO-1", edit, self._tests())["status"], "blocked")
            denied = ev.load()[0]["cross_reviews"]
            self.assertTrue(ev.act("EVO-1", "retry")["ok"])
            self.assertEqual(self._develop("EVO-1", edit, self._tests())["status"], "blocked")
        reviewer.assert_called_once()
        proposal = ev.load()[0]
        self.assertEqual(proposal["cross_reviews"], denied)
        self.assertEqual(len(proposal["rejected_candidates"]), 1)
        self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")

    def test_original_author_repairs_tested_version_and_opposite_reviewer_rechecks(self):
        self._approve()
        with patch.object(ev, "_review_cli", side_effect=self._reject_first_review):
            first = self._develop("EVO-1", self._dev("agents/dashboard.html", "incomplete\n"),
                                  self._tests())
        self.assertEqual(first["status"], "blocked")
        old_review = ev.load()[0]["cross_reviews"][0]
        self.assertTrue(ev.act("EVO-1", "retry")["ok"])
        checked = []

        def repair(wt, prompt, model=None):
            self.assertIn("补全 dashboard 标记", prompt)
            return self._dev("agents/dashboard.html", "complete\n")(wt, prompt)

        def test_version(agents_dir):
            checked.append((agents_dir / "dashboard.html").read_text())
            return self._tests()(agents_dir)

        def verify(provider, prompt):
            self.assertIn("complete\n", checked)
            if provider == "claude":
                self.assertIn("补全 dashboard 标记", prompt)
                return json.dumps([{"issue": 1, "verified": True, "resolution": "补全标记",
                                    "evidence": "agents/dashboard.html:1"}]), "ok"
            self.assertIn("作者逐项复核与最终测试", prompt)
            return self._approval_response(provider, prompt)

        with patch.object(ev, "_review_cli", side_effect=verify) as review, \
             patch.object(ev, "_codex_dev") as fallback:
            result = self._develop("EVO-1", repair, test_version)
        self.assertEqual(result["status"], "merged")
        self.assertEqual([c.args[0] for c in review.call_args_list], ["claude", "codex", "codex"])
        fallback.assert_not_called()
        proposal = ev.load()[0]
        self.assertEqual(proposal["cross_reviews"][0], old_review)
        self.assertEqual(proposal["author_repairs"][0]["dispositions"][0]["issue"], 1)
        self.assertEqual(proposal["author_repairs"][0]["final_tree"], proposal["candidate"]["tree"])

    def test_unfinished_initial_attempt_cannot_reach_tests_or_review_on_retry(self):
        self._approve()
        partial = self._dev("agents/dashboard.html", "partial\n")

        def interrupted(wt, prompt):
            partial(wt, prompt)
            return False, "hit your limit"

        with patch.object(ev, "_codex_dev", return_value=(False, "unavailable")), \
             patch.object(ev, "_review_cli") as review:
            first = self._develop("EVO-1", interrupted, self._tests())
            self.assertEqual(first["status"], "approved")
            self.assertEqual(ev.load()[0]["development_pending"]["kind"], "initial")
            seen = []

            def check_baseline_only(agents_dir):
                seen.append((agents_dir / "dashboard.html").read_text())
                return self._tests()(agents_dir)

            second = self._develop("EVO-1", interrupted, check_baseline_only)
            review.assert_not_called()
        self.assertEqual(second["status"], "approved")
        self.assertEqual(seen, ["<html></html>\n"])
        self.assertNotIn("candidate", ev.load()[0])

    def test_review_repair_quota_never_routes_to_the_reviewer(self):
        self._approve()
        with patch.object(ev, "_review_cli", side_effect=self._reject_first_review):
            first = self._develop("EVO-1", self._dev("agents/dashboard.html", "partial\n"),
                                  self._tests())
        self.assertEqual(first["status"], "blocked")
        self.assertTrue(ev.act("EVO-1", "retry")["ok"])
        with patch.object(ev.ai_cli_cooldown, "cooldown_reason", return_value="quota_cooldown"), \
             patch.object(ev, "_claude_dev") as author, patch.object(ev, "_codex_dev") as fallback, \
             patch.object(ev, "_review_cli") as review:
            result = ev.develop("EVO-1", tests=self._tests())
        self.assertEqual(result["status"], "approved")
        author.assert_not_called()
        fallback.assert_not_called()
        review.assert_not_called()
        self.assertEqual(ev.load()[0]["development_pending"]["kind"], "review_repair")

    def test_unknown_injected_author_is_blocked(self):
        self._approve()
        result = ev.develop("EVO-1", dev=self._dev("agents/dashboard.html", "unknown"),
                            tests=self._tests())
        self.assertEqual(result["status"], "blocked")
        self.assertIn("归因", result["note"])

    def test_review_unavailable_resumes_without_rewriting(self):
        self._approve()
        edit = self._dev("agents/dashboard.html", "review later\n")
        with patch.object(ev, "_review_cli", return_value=(None, "quota")):
            self.assertEqual(self._develop("EVO-1", edit, self._tests())["status"], "approved")
        prepared = ev.load()[0]["candidate"]
        with patch.object(ev, "_claude_dev") as author, patch.object(ev, "run_tests") as tests:
            self.assertEqual(ev.develop("EVO-1")["status"], "merged")
        author.assert_not_called()
        tests.assert_not_called()
        self.assertEqual(git(self.td, "rev-parse", "HEAD").strip(), prepared["head"])

    def test_missing_self_review_or_open_review_blocks_both_merge_entries(self):
        for status in ("developing", "merge_approved"):
            with self.subTest(status=status):
                pid = "EVO-" + status
                self._approve(pid)
                with patch.object(ev, "_review_cli", return_value=(None, "quota")):
                    self.assertEqual(self._develop(pid, self._dev("agents/dashboard.html", "edit"),
                                                   self._tests())["status"], "approved")
                for mode in ("missing", "self", "open", "fabricated"):
                    with self.subTest(mode=mode):
                        proposals = ev.load()
                        p = proposals[0]
                        p["status"] = status
                        binding = ev._review_binding(p["candidate"], p["development_stages"][0], 0)
                        receipt = {"binding": binding, "source": "codex-cli", "verdict": "approve",
                                   "summary": "checked", "findings": [], "dispositions": []}
                        if mode == "self":
                            receipt["source"] = "claude-cli"
                        if mode == "open":
                            receipt["findings"] = ["outstanding"]
                        entry = {"request": binding, "receipt": receipt}
                        p["cross_reviews"] = [] if mode == "missing" else [entry]
                        path = ev.EVO_DIR / "review_receipts" / (ev._repair_digest(binding) + ".json")
                        path.parent.mkdir(exist_ok=True)
                        if mode in ("open", "self"):
                            path.write_text(json.dumps(entry), encoding="utf-8")
                            self.assertFalse(ev._valid_review(receipt, binding))
                        elif mode == "fabricated":
                            self.assertTrue(ev._valid_review(receipt, binding))
                            self.assertFalse(ev._review_passed(entry, binding))
                        ev.save(proposals)
                        self.assertEqual(ev.merge(pid)["status"], "merge_failed")
                        self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")

    def test_malformed_receipt_retries_same_candidate(self):
        self._approve()
        with patch.object(ev, "_review_cli", return_value=("invalid", "ok")):
            r = self._develop("EVO-1", self._dev("agents/dashboard.html", "test"), self._tests())
        self.assertEqual(r["status"], "approved", r)
        p = ev.load()[0]
        self.assertEqual(p["invalid_reviews"][0]["output"], "invalid")
        with patch.object(ev, "_claude_dev") as dev, patch.object(ev, "run_tests") as tests:
            self.assertEqual(ev.develop("EVO-1")["status"], "merged")
            dev.assert_not_called()
            tests.assert_not_called()
        self.assertEqual(git(self.td, "rev-parse", "HEAD").strip(), p["candidate"]["head"])
        self.assertEqual(ev._response_json("```json\n[]\n```"), [])

    def test_veto_with_wrong_hash_or_surrounding_text_still_blocks(self):
        for i, wrapper in enumerate(("", "review: ")):
            pid = f"EVO-veto-{i}"
            self._approve(pid)
            def bad(provider, prompt):
                receipt = json.loads(self._reject_first_review(provider, prompt)[0])
                receipt["binding"]["patch"] = "0" * 64
                return wrapper + json.dumps(receipt), "ok"
            with patch.object(ev, "_review_cli", side_effect=bad):
                r = self._develop(pid, self._dev("agents/dashboard.html", "x\n"), self._tests())
            self.assertEqual(r["status"], "blocked", r)
            self.assertEqual(ev.load()[0]["cross_reviews"][0]["receipt"]["verdict"], "reject")
            self.assertFalse(ev.develop(pid)["ok"])
            self.assertEqual((self.agents / "dashboard.html").read_text(), "<html></html>\n")

    def test_wrapped_or_duplicate_verdict_cannot_override_veto(self):
        for raw in ('[{"verdict":"reject"}]', '{"nested":{"findings":["unsafe"]}}',
                    '{"verdict":"reject","verdict":"approve","findings":[]}',
                    'text {"findings":["unsafe"]}'):
            parsed = ev._response_json(raw)
            self.assertEqual(ev._denial(raw, parsed)["verdict"], "reject", raw)
        self.assertIsNone(ev._response_json('{"findings":["x"],"findings":[]}'))

    def test_trade_approval_does_not_survive_dirty_candidate(self):
        import _merge_audit

        self._approve()
        self.assertEqual(self._develop("EVO-1", self._dev("agents/paper_trader.py", "x = 2\n"),
                                       self._tests())["status"], "ready_for_review")
        head = ev.load()[0]["candidate"]["head"]
        approvals = self.td / "approvals.jsonl"
        approvals.write_text(json.dumps({"by": "user-chat", "quote": "同意",
                                         "commit": head, "approved_at": ev._now()}) + "\n",
                             encoding="utf-8")
        with patch.object(_merge_audit, "APPROVALS_PATH", approvals):
            self.assertTrue(ev.act("EVO-1", "approve_merge", note=head)["ok"])
            (ev.WORKTREES / "EVO-1" / "untracked.txt").write_text("dirty")
            r = ev.merge("EVO-1")
        self.assertEqual(r["status"], "merge_failed")
        self.assertIn("漂移", r["note"])
        self.assertEqual((self.agents / "paper_trader.py").read_text(), "x = 1\n")

    def test_success_exit_cannot_hide_signal_write(self):
        self._approve()
        clean = self._tests()

        def write_signal(agents_dir):
            if agents_dir == ev.WORKTREES / "EVO-1" / "agents":
                (agents_dir / "signals").mkdir(exist_ok=True)
                (agents_dir / "signals" / "unexpected.json").write_text("{}")
            return clean(agents_dir)

        r = self._develop("EVO-1", self._dev("agents/dashboard.html", "edit"), write_signal)
        self.assertEqual(r["status"], "blocked")
        self.assertIn("改写", r["note"])


class UnittestEvidence(unittest.TestCase):
    def test_pinned_review_transport_does_not_fallback(self):
        import ai_prompt
        payload = json.dumps({"result": "review", "modelUsage": {"claude-test": {}}})
        with patch.object(ai_prompt, "_find_claude_cli", return_value="fake"), \
             patch.object(ev.ai_cli_cooldown, "cooldown_reason", return_value=None), \
             patch.object(ev.ai_cli_cooldown, "record_result"), \
             patch.object(ev.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, payload, "")) as run, \
             patch.object(ai_prompt, "_query_named_cli", return_value=("reply", "ok")) as router:
            self.assertEqual(ev._review_cli("claude", "input"), ("review", "ok"))
            self.assertEqual(ev._cli_meta.model, ["claude-test"])
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--tools")+1], "")
            router.assert_not_called()
            self.assertEqual(ev._review_cli("codex", "input"), ("reply", "ok"))
            self.assertEqual(router.call_args.args[0], "codex")

    footer = b"----------------------------------------------------------------------\nRan 1 test in 0.001s\n\nOK\n"

    def test_only_complete_positive_zero_exit_passes(self):
        footer = self.footer
        self.assertTrue(ev._passed(ev._test_result(0, b"", self.footer)))
        failed = (b"ERROR: test_x (tests.T)\nTraceback (most recent call last):\nImportError: X\n"
                  + footer.replace(b"OK\n", b"FAILED (errors=1)\n"))
        result = ev._test_result(1, b"", failed)
        self.assertTrue(result["repairable"])
        self.assertFalse(ev._passed(result))
        for code, stdout, stderr in (
            (1, b"", footer),
            (-9, b"", footer),
            (None, b"", footer),
            (0, b"", footer.replace(b"1 test", b"0 tests")),
            (0, b"", footer.replace(b"OK\n", b"OK (skipped=1)\n")),
            (0, b"", footer[:-1]),
            (0, b"", b""),
            (0, b"", footer + b"Traceback (most recent call last):\n"),
            (0, b"ERROR: suppressed\n", footer),
            (0, b"", b"Traceback (most recent call last):\n" + footer),
            (0, b"", footer + footer),
            (0, b"output truncated\n", footer),
        ):
            with self.subTest(code=code, stdout=stdout, stderr=stderr):
                self.assertFalse(ev._passed(ev._test_result(code, stdout, stderr)))

    def test_capture_over_limit_with_valid_footer_still_fails(self):
        with patch.object(ev, "_TEST_OUTPUT_LIMIT", len(self.footer)):
            result = ev._test_result(0, b".", self.footer)
        self.assertFalse(result["complete"])
        self.assertFalse(ev._passed(result))

    def test_timeout_and_launch_failure_preserve_failure_reason(self):
        for error in (subprocess.TimeoutExpired("unittest", 1, stderr=self.footer),
                      OSError("launch failed")):
            with self.subTest(error=error), patch.object(ev.subprocess, "run", side_effect=error):
                result = ev.run_tests(Path("."))
            self.assertFalse(ev._passed(result))
            self.assertIsNone(result["returncode"])
            self.assertTrue(result["reason"])


class WeekendWindow(unittest.TestCase):
    def test_weekend_always_open_weekday_respects_window(self):
        from datetime import datetime, timezone
        self.assertTrue(_REAL_IN_DEV_WINDOW(datetime(2026, 10, 18, 15, tzinfo=timezone.utc)))   # 周日
        self.assertTrue(_REAL_IN_DEV_WINDOW(datetime(2026, 10, 17, 9, tzinfo=timezone.utc)))    # 周六
        self.assertFalse(_REAL_IN_DEV_WINDOW(datetime(2026, 10, 20, 15, tzinfo=timezone.utc)))  # 周二交易时段
        self.assertTrue(_REAL_IN_DEV_WINDOW(datetime(2026, 10, 20, 22, tzinfo=timezone.utc)))   # 周二收盘后


class Wiring(unittest.TestCase):
    def test_snapshot_excludes_private_evidence(self):
        import webui
        secret = {"quote": "PRIVATE", "output": "PRIVATE", "tail": "PRIVATE"}
        p = {"id": "EVO-1", "title": "Demo", "candidate": {"head": "f"*40, **secret},
             "history": [secret], "cross_reviews": [secret], "test_evidence": secret,
             "archived_attempts": [secret], "merge_authorization": {"approval": secret},
             "dev_report": secret, "change": secret, "invalid_reviews": [secret]}
        with patch.object(ev, "load", return_value=[p]):
            data = webui.api_evolution()["proposals"][0]
        self.assertEqual(data["candidate"], {"head": "f"*40})
        self.assertNotIn("PRIVATE", json.dumps(data))

    def test_jobs_and_dashboard(self):
        import _webui_watchdog as wd
        import snapshot_generator as sg
        self.assertTrue(wd.JOBS["evo_propose"]["market_quiet"])
        # 2026-10-13: worker 有 6 小时兜底 (额度恢复后重试); 只开发 approved, 见 test_unapproved_never_developed
        self.assertLessEqual(wd.JOBS["evo_worker"]["auto_every_days"], 0.5)
        self.assertTrue(wd.JOBS["evo_worker"]["market_quiet"])
        self.assertIn("/api/evolution", sg.GLOBAL_ENDPOINTS)
        self.assertNotIn("/api/evolution_token", sg.GLOBAL_ENDPOINTS)
        html = (AGENTS_DIR / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("'/api/evolution_token'", html[html.index("const PRIVATE"):html.index("const PRIVATE") + 300])
        for f in ("_evolution_propose.bat", "_evolution_worker.bat"):
            self.assertTrue((AGENTS_DIR / f).exists())


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )


class DevModelTier(unittest.TestCase):
    """2026-10-19: 框架/交易相关用 Opus, 只有不碰交易代码的小改动用 Sonnet."""

    def test_trading_category_uses_high(self):
        self.assertEqual(ev.dev_model({"category": "trading", "effort": "S"}), ev.DEV_MODEL_HIGH)

    def test_trading_file_uses_high(self):
        p = {"category": "infra", "effort": "S", "change": {"files": ["agents/claude_gate.py"]}}
        self.assertEqual(ev.dev_model(p), ev.DEV_MODEL_HIGH)

    def test_large_effort_uses_high(self):
        p = {"category": "research", "effort": "M", "change": {"files": ["agents/news_analyzer.py"]}}
        self.assertEqual(ev.dev_model(p), ev.DEV_MODEL_HIGH)

    def test_small_infra_uses_light(self):
        p = {"category": "infra", "effort": "S", "change": {"files": ["agents/_data_source_health.py"]}}
        self.assertEqual(ev.dev_model(p), ev.DEV_MODEL_LIGHT)

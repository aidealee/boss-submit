"""Drive the serial CLI steps across real checkpoints with a strictly offline browser."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from browser import Browser, BrowserError
from ledger import Ledger
from scripts.serial_loop import parser
from storage import Checkpoint, write_json
from workflow import Workflow


DUTIES = "负责训练模型的评估、部署和推理优化。"
PAY = "岗位月薪 25-35K。"
RECOMMEND = "https://www.zhipin.com/web/geek/job-recommend"
SEARCH = "https://www.zhipin.com/web/geek/job?query=model"


def card(key):
    return {"jobId": key, "title": "客户顾问", "company": "示例研究公司", "salary": "2K",
            "tags": ["客服"], "summary": "售后支持"}


class FullJDWorkflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        write_json(self.root / "user_profile.json", {
            "core_prefer": ["模型"], "location_mode": "any", "min_salary_k": 15, "daily_target": 15})
        self.driver = Mock(spec=Browser)
        self.driver.open.side_effect = self.open_page
        self.driver._page_key.side_effect = lambda url: url
        self.driver.work_id = None
        self.driver.read_complete.side_effect = self.read_complete
        self.driver.deliver.return_value = {"status": "skip", "detail": "离线浏览器已记录调用"}
        self.pages = {}
        self.batch_size = None
        self.details = {}
        self.salaries = {}
        self.events = []
        self.driver.collect.side_effect = self.collect
        self.driver.finish.return_value = {}
        mocked_browser = patch.object(Workflow, "browser", return_value=self.driver)
        mocked_browser.start()
        self.addCleanup(mocked_browser.stop)
        self.step("init", "--screening-mode", "full_jd_first")

    def step(self, step, *options):
        args = parser().parse_args(["--step", step, "--work-dir", str(self.root), *options])
        flow = Workflow(self.root, args)
        if self.batch_size is not None:
            flow.plan["timing"]["batch_size"] = self.batch_size
        return flow.run()

    @property
    def state(self):
        return Checkpoint(self.root).state

    def open_page(self, profile, keyword):
        self.url = SEARCH if keyword else RECOMMEND
        page = {"tabId": 11, "target_url": self.url, "user": "示例用户"}
        self.driver.resume.return_value = page
        return page

    def collect(self, seen, old, *, full_jd_first, loaded_only=False):
        self.assertTrue(full_jd_first)
        jobs, unidentified, exhausted, virtualized = self.pages[self.url]
        if loaded_only:
            pending = [dict(job) for job in jobs if job["jobId"] not in seen]
            return {"jobs": pending, "new_jobs": pending, "unidentified": [], "state": dict(old)}
        return {"jobs": [dict(job) for job in jobs], "unidentified": unidentified,
                "new_jobs": [dict(job) for job in jobs if job["jobId"] not in seen],
                "state": dict(old, exhausted=exhausted, virtualized=virtualized)}

    def read_complete(self, job):
        key = job["jobId"]
        self.events.append(("read", key))
        body = self.details.get(key, DUTIES + PAY)
        if isinstance(body, BrowserError):
            raise body
        return {"jobId": key, "job_title": job["title"], "company": job["company"],
                "salary_decrypted": self.salaries.get(key, "25-35K"), "ready": True, "has_more": False,
                "jd_section_found": True, "jd_clipped": False,
                "identity_basis": "direct_id", "source_url": self.url, "source_tab_id": 11,
                "account_name": "示例用户", "jd_text": body}

    def build(self, keys, unidentified=(), *, exhausted=True, virtualized=False):
        self.pages[self.url] = ([card(key) for key in keys], list(unidentified), exhausted, virtualized)
        self.step("next-batch")
        return self.step("build-queue", "--index", "1")

    def verify_window(self):
        self.assertEqual("verify_window", self.state["jd_batch_stage"])
        self.assertEqual("batch", self.state["phase"])
        self.step("next-batch")
        self.assertIs(self.driver.collect.call_args.kwargs.get("loaded_only"), True)

    def review(self, key, priority=1, *, reject=False, verify_window=True):
        jd = self.step("read")["job"]
        self.assertEqual(key, jd["jobId"])
        self.assertIn(DUTIES, jd["jd_text"])
        self.assertEqual("judgment", self.state["phase"])
        proposal = {"decision": "REJECT" if reject else "APPROVE", "reason": "核查完整职位职责",
                    "jobId": key, "priority": priority, "sub": {
                        "function": {"verdict": "PASS", "evidence": DUTIES},
                        "direction": {"verdict": "PASS", "evidence": DUTIES},
                        "salary": {"verdict": "PASS", "evidence": PAY}}}
        decision = self.root / "proposal.json"
        write_json(decision, proposal)
        self.step("write-decision", "--decision-file", str(decision))
        self.events.append(("review", key))
        status = self.step("decide")["status"]
        if verify_window and self.state["jd_batch_stage"] == "verify_window":
            self.verify_window()
        return status

    def test_newly_loaded_job_joins_the_current_batch_before_any_contact(self):
        self.build(["original"], exhausted=True)
        self.assertEqual("approved", self.review("original", 2, verify_window=False))
        self.pages[self.url] = ([card("original"), card("new")], [], True, False)
        self.step("resume")
        self.verify_window()
        self.assertEqual("build", self.state["phase"])
        self.step("build-queue", "--index", "1")
        self.assertEqual("approved", self.review("new", 1, verify_window=False))
        self.driver.deliver.assert_not_called()
        self.verify_window()
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        for key in ("new", "original"):
            self.assertEqual(key, self.step("read")["job"]["jobId"])
            self.step("decide")
        self.assertEqual(["new", "original"],
                         [call.args[0]["jobId"] for call in self.driver.deliver.call_args_list])

    def test_batch_barrier_sort_and_resume_across_recommendation_and_search(self):
        Ledger(self.root).record("earlier-run", card("old"), "success", "APPROVE", reason="历史记录")
        queue = self.build(["late", "first", "old", "late", "tie", "reject"])
        self.assertEqual(5, queue["total"])
        for key, priority, expected in (("late", 3, "approved"), ("first", 1, "approved"),
                                        ("old", 1, "duplicate"), ("tie", 1, "approved"),
                                        ("reject", 1, "rejected")):
            with self.subTest(key=key):
                self.assertEqual(expected, self.review(key, priority, reject=key == "reject"))
                self.driver.deliver.assert_not_called()
                if key == "first":
                    self.step("resume")
                    self.assertEqual("full_jd_first", self.state["screening_mode"])
                    self.assertEqual(3, self.state["next_index"])
        self.assertEqual(["late", "first", "old", "tie", "reject"],
                         [key for event, key in self.events if event == "read"])
        self.assertEqual([2, 4, 1], self.state["jd_delivery_order"])
        self.step("resume")
        for key in ("first", "tie", "late"):
            self.assertEqual(key, self.step("read")["job"]["jobId"])
            self.step("decide")
        self.assertEqual(["first", "tie", "late"],
                         [call.args[0]["jobId"] for call in self.driver.deliver.call_args_list])
        self.assertEqual("evolve", self.state["phase"])
        self.step("evolve")
        self.step("navigate-search", "--keyword", "模型")
        self.assertEqual("search", self.state["page"]["page_type"])
        self.assertEqual(1, self.build(["late", "search-new", "search-new"])["total"])
        self.assertEqual("approved", self.review("search-new"))
        self.assertEqual(SEARCH, self.state["jd_reviews"]["search-new"]["source_url"])
        self.assertEqual(3, self.driver.deliver.call_count)

    def check_virtual_windows(self, *, exhausted):
        self.build(["mid", "last"], exhausted=False, virtualized=True)
        self.assertEqual("approved", self.review("mid", 2))
        self.assertEqual("approved", self.review("last", 3))
        self.assertEqual("collect_more", self.state["jd_batch_stage"])
        self.assertEqual("batch", self.state["phase"])
        self.step("resume")
        self.driver.deliver.assert_not_called()

        # The second virtual window overlaps one ID and displaces another entirely.
        self.build(["last", "first"], exhausted=exhausted, virtualized=True)
        self.assertEqual("approved", self.review("first", 1))
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.driver.deliver.assert_not_called()
        self.assertEqual(["mid", "last", "first"], [key for event, key in self.events if event == "read"])
        for key in ("first", "mid", "last"):
            self.assertEqual(key, self.step("read")["job"]["jobId"])
            self.step("decide")
        self.assertEqual(["first", "mid", "last"],
                         [call.args[0]["jobId"] for call in self.driver.deliver.call_args_list])

    def test_virtual_windows_wait_until_page_exhaustion(self):
        self.check_virtual_windows(exhausted=True)
        self.assertEqual("evolve", self.state["phase"])

    def test_empty_last_virtual_window_releases_previously_reviewed_jobs(self):
        self.build(["earlier"], exhausted=False, virtualized=True)
        self.assertEqual("approved", self.review("earlier"))
        self.pages[self.url] = ([], [], True, True)
        self.step("next-batch")
        self.assertFalse(self.driver.collect.call_args.kwargs.get("loaded_only"))
        if self.state["phase"] == "build":
            self.step("build-queue")
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.assertEqual("earlier", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.driver.deliver.assert_called_once()
        self.assertEqual("evolve", self.state["phase"])

    def test_virtual_windows_release_at_the_configured_batch_size(self):
        self.batch_size = 3
        self.check_virtual_windows(exhausted=False)
        self.assertEqual("batch", self.state["phase"])
        self.build(["last", "next"], exhausted=True, virtualized=True)
        self.assertEqual("rejected", self.review("next", reject=True))
        self.assertEqual("evolve", self.state["phase"])
        self.assertEqual(3, self.driver.deliver.call_count)

    def test_partial_reads_and_changed_jd_are_reported_separately(self):
        self.details["conflict"] = BrowserError("job_identity_unverified", "详情 ID 冲突")
        self.details["short"] = BrowserError("incomplete_jd", "正文仍有未展开段落")
        unknown = {"observation_key": "no-link", "title": "匿名岗位", "reason": "卡片缺少稳定 ID"}
        self.build(["conflict", "short", "changed"], [unknown])
        for key in ("conflict", "short"):
            result = self.step("read")
            self.assertEqual(("incomplete", key), (result["status"], result["jobId"]))
        self.assertEqual("approved", self.review("changed"))
        self.step("resume")
        self.details["changed"] = "职责已更新，负责建筑设计。"
        self.assertEqual("incomplete", self.step("read")["status"])
        records = list(self.state["jd_reviews"].values())
        self.assertEqual(4, len(records))
        self.assertTrue(all(row["status"] == "incomplete" and row["reason"] for row in records))
        self.assertEqual({"changed_jd", "job_identity_unverified", "incomplete_jd"}, {r["code"] for r in records})
        self.assertEqual(0, Ledger(self.root).stats()["cumulative"]["rejected"])
        self.driver.deliver.assert_not_called()

    def test_new_ledger_entry_and_changed_salary_invalidate_staged_contacts(self):
        self.build(["already-contacted", "pay-changed"])
        for key in ("already-contacted", "pay-changed"):
            self.assertEqual("approved", self.review(key))
        self.step("read")
        Ledger(self.root).record("concurrent-run", card("already-contacted"), "success", "APPROVE",
                                 reason="另一轮已取得确认回执")
        self.assertEqual("duplicate", self.step("decide")["status"])
        self.salaries["pay-changed"] = "9-12K"
        self.assertEqual("incomplete", self.step("read")["status"])
        rows = self.state["jd_reviews"]
        self.assertEqual("duplicate", rows["already-contacted"]["status"])
        self.assertEqual("changed_jd", rows["pay-changed"]["code"])
        counts = Ledger(self.root).stats()["cumulative"]
        self.assertEqual(1, counts["success"])
        self.assertEqual(0, counts["rejected"])
        self.driver.deliver.assert_not_called()

    def test_account_or_platform_stop_holds_the_entire_queue(self):
        self.build(["safe", "locked", "later"])
        self.assertEqual("approved", self.review("safe"))
        original = self.state
        for code in ("account_mismatch", "risk_control"):
            with self.subTest(code=code):
                checkpoint = Checkpoint(self.root)
                checkpoint.state = json.loads(json.dumps(original))
                checkpoint.save()
                self.details["locked"] = BrowserError(code, "本次页面需要本人核验")
                result = self.step("read")
                self.assertEqual(code, result["code"])
                self.assertEqual("halted", self.state["phase"])
                self.assertEqual("incomplete", self.state["jd_reviews"]["locked"]["status"])
                self.assertNotIn("later", self.state["jd_reviews"])
                self.driver.deliver.assert_not_called()

    def test_one_round_override_expires_when_starting_another_target(self):
        self.assertEqual("full_jd_first", self.state["profile_binding"]["screening_mode"])
        self.step("init", "--additional", "2")
        self.assertEqual("card_first", self.state["screening_mode"])
        self.assertNotIn("screening_mode", json.loads((self.root / "user_profile.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()

"""Exercise full-JD pause, revalidation and quota boundaries with an offline list."""
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from browser import Browser, BrowserError
from scripts.serial_loop import parser
from storage import Checkpoint, now, read_json, write_json
from workflow import Workflow


class BoundList:
    check_profile = Browser.check_profile
    url = "https://www.zhipin.com/web/geek/job-recommend"
    user = "fixture-account"
    risk = ""
    duties = "负责商场设备日常检修和维护。"

    def __init__(self, *, tab_id=None, expected_url=None, **kwargs):
        self.tab_id = tab_id
        self.expected_url = expected_url
        self.borrowed_tab = self.work_id = None
        self.expected_user = ""

    def check(self):
        pass

    def verify_current_account(self, *, incident_tab_ids=()):
        return self.check_profile(self.resume(), {})

    def resume(self):
        if self.risk:
            raise BrowserError(self.risk, "fixture platform restriction")
        if self.expected_url and self.expected_url != self.url:
            raise BrowserError("wrong_landing", "fixture source changed")
        return {"url": self.url, "target_url": self.url, "user": self.user, "tabId": self.tab_id}

    def open(self, profile, keyword):
        self.tab_id = 17
        return self.check_profile(self.resume(), profile)

    def finish(self, work_id, *, handoff=False):
        return {"handoff": handoff}

    @staticmethod
    def _page_key(url):
        return url

    def collect(self, seen_ids, batch, *, loaded_only=False):
        if not loaded_only:
            raise AssertionError("额度已满时只能复核当前已加载窗口")
        return {"jobs": [], "new_jobs": [], "unidentified": [], "state": dict(batch)}

    def read_complete(self, job):
        return dict(job, jd_text=self.duties, identity_basis="direct_id", source_url=self.url,
                    source_tab_id=self.tab_id, account_name=self.user, ready=True, has_more=False,
                    jd_section_found=True, jd_clipped=False)


class FullJDRestore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.marker = self.root / "batch_delivery_stop.json"
        write_json(self.root / "user_profile.json", {"daily_target": 12})
        environment = patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE": ""})
        environment.start()
        self.addCleanup(environment.stop)
        browser = patch("workflow.Browser", BoundList)
        browser.start()
        self.addCleanup(browser.stop)
        flow = self.flow("init", "--additional", "1")
        flow.run()
        queue = [{"jobId": key, "title": "示例岗位", "company": "示例公司", "source_url": BoundList.url}
                 for key in ("reviewed", "pending")]
        flow.s.update(phase="queue", queue=queue, window=queue, next_index=2, jd_batch_loaded=2,
                      jd_batch_stage="review", jd_delivery_order=[], jd_batch_reviews={
                          "reviewed": {"status": "approved", "decision": {"priority": 1}}},
                      jd_reviews={"reviewed": {"status": "approved"}}, seen_ids=["reviewed", "pending"])
        flow.s["batch"].update(batch_num=1, exhausted=True)
        flow.save()
        self.batch = flow.s

    def flow(self, step, *options):
        return Workflow(self.root, parser().parse_args(["--step", step, *options]))

    def record_confirmed(self):
        flow = self.flow("resume")
        flow.ledger.record(self.batch["session_id"], {"jobId": "receipt-fixture"}, "success",
                           round_id=self.batch["round_id"], receipt={"evidence_kind": "delivery_notice"})
        self.assertEqual(0, flow.target_progress()["remaining"])

    def test_closed_list_without_round_plan_restores_the_cursor_and_invalidates_open_decision(self):
        flow = self.flow("resume")
        old = flow.s["tab_id"]
        for item in flow.s["queue"]:
            item["source_tab_id"] = old
        flow.s.update(phase="decide", decision={"jobId":"pending"}, current_jd=flow.s["queue"][1])
        flow.halt("stale_page", "Original fixture tab disappeared")
        original = BoundList.resume
        def resume(driver):
            if driver.tab_id == old:
                raise BrowserError("stale_page", "Fixture tab disappeared")
            return original(driver)
        def recover(driver, tid, url):
            self.assertEqual((old, BoundList.url), (tid, url))
            driver.tab_id, driver.expected_url = old + 1, url
        with patch.object(BoundList, "resume", resume), patch.object(BoundList, "recover_list_tab", recover, create=True), \
                patch.object(BoundList, "_verified_page", lambda driver, **kwargs: resume(driver), create=True):
            result = self.flow("resume").run()
            self.assertEqual("read --index 2", result["next"])
            state = Checkpoint(self.root).state
            self.assertIsNone(state["decision"])
            self.assertEqual((old, old + 1), (state["queue"][1]["original_source_tab_id"], state["queue"][1]["source_tab_id"]))
            self.assertEqual("pending", self.flow("read").run()["job"]["jobId"])

    def test_ack_requires_original_verified_account_and_source_then_restores_queue(self):
        marker = {"at": now().isoformat(), "code": "risk_control", "detail": "平台提示"}
        self.flow("read").halt("risk_control", "平台提示")
        write_json(self.marker, marker)
        self.assertEqual("risk_control", self.flow("resume").run()["code"])
        for field, value, code in [("risk", "risk_control", "risk_control"), ("user", "changed", "account_mismatch"),
                                   ("url", BoundList.url + "?query=other", "wrong_landing")]:
            with self.subTest(field=field), patch.object(BoundList, field, value):
                result = self.flow("init", "--ack-risk").run()
                self.assertEqual(code, result["code"])
                self.assertEqual(marker, read_json(self.marker))
        result = self.flow("init", "--ack-risk").run()
        self.assertEqual("read --index 2", result["next"])
        self.assertFalse(self.marker.exists())
        restored = Checkpoint(self.root).state
        for key in ("round_id", "session_id", "queue", "seen_ids", "jd_batch_reviews", "jd_reviews",
                    "jd_batch_stage", "jd_delivery_order", "next_index", "phase"):
            self.assertEqual(self.batch[key], restored[key], key)

    def test_unknown_account_during_legacy_ack_preserves_hold_until_live_evidence_and_source_recovery(self):
        old = self.batch["tab_id"]
        self.flow("read").halt("risk_control", "Fixture challenge")
        real_resume = BoundList.resume
        def resume(driver):
            if driver.tab_id == old:
                raise BrowserError("stale_page", "Original tab closed")
            return real_resume(driver)
        def rebind(driver, tid, url):
            self.assertEqual((old, BoundList.url), (tid, url))
            driver.tab_id, driver.expected_url = old + 1, url
        with patch.object(BoundList, "verify_current_account",
                          side_effect=BrowserError("account_unverified", "Witness needs evidence")):
            self.assertEqual("account_unverified", self.flow("init", "--ack-risk").run()["code"])
        self.assertEqual("risk_control", self.flow("status").s["stop_reason"])
        with patch.object(BoundList, "verify_current_account", return_value={"user": BoundList.user}), \
                patch.object(BoundList, "resume", resume), patch.object(BoundList, "recover_list_tab", rebind, create=True), \
                patch.object(BoundList, "_verified_page", lambda driver, **kwargs: resume(driver), create=True):
            self.assertEqual("read --index 2", self.flow("resume").run()["next"])
        restored = self.flow("status").s
        self.assertEqual((self.batch["session_id"], old + 1), (restored["session_id"], restored["tab_id"]))
        self.assertNotIn("serial_safety_incident", restored)

    def test_target_met_during_review_finishes_loaded_jobs_and_blocks_delivery(self):
        self.record_confirmed()
        self.assertEqual("read --index 2", self.flow("resume").run()["next"])
        self.assertEqual("pending", self.flow("read").run()["job"]["jobId"])
        decision = self.root / "decision-input.json"
        write_json(decision, {"jobId": "pending", "decision": "REJECT", "reason": "主要职责是设备维修。",
                              "sub": {"function": {"evidence": BoundList.duties}}})
        self.flow("write-decision", "--decision-file", str(decision)).run()
        self.assertEqual("rejected", self.flow("decide").run()["status"])
        pending = Checkpoint(self.root).state
        self.assertEqual(("batch", "verify_window", []),
                         (pending["phase"], pending["jd_batch_stage"], pending["jd_delivery_order"]))
        self.assertEqual("next-batch", self.flow("resume").run()["next"])
        with patch.object(BoundList, "collect", autospec=True, side_effect=BoundList.collect) as collect:
            self.flow("next-batch").run()
            collect.assert_called_once()
            self.assertEqual({"reviewed", "pending"}, collect.call_args.args[1])
            self.assertEqual({"loaded_only": True}, collect.call_args.kwargs)
        state = Checkpoint(self.root).state
        self.assertEqual(pending["total_scrolls_all"], state["total_scrolls_all"])
        self.assertEqual(("delivery", [1]), (state["jd_batch_stage"], state["jd_delivery_order"]))
        self.assertEqual("target_reached", self.flow("read").run()["code"])
        self.assertFalse(Checkpoint(self.root).state["inflight"])

    def test_new_day_rechecks_source_without_losing_the_review_queue(self):
        original = self.batch
        flow = self.flow("read")
        flow.s["date"] = (now().date() - timedelta(days=1)).isoformat()
        flow.save()
        self.assertEqual("day_changed", flow.run()["code"])
        restored = self.flow("resume")
        self.assertEqual("read --index 2", restored.run()["next"])
        for key in ("queue", "session_id", "round_id", "seen_ids", "jd_batch_reviews"):
            self.assertEqual(original[key], restored.s[key])
        self.assertEqual(now().date().isoformat(), restored.s["date"])

    def test_daily_limit_always_blocks_review_and_cannot_be_acknowledged(self):
        self.record_confirmed()
        flow = self.flow("read")
        flow.plan["limits"]["fatal"] = 1
        self.assertEqual("daily_limit", flow.run()["code"])
        self.assertEqual("daily_limit", self.flow("init", "--ack-risk").run()["code"])
        self.assertEqual("daily_limit", self.flow("resume").run()["code"])

    def test_target_does_not_open_a_new_window(self):
        self.record_confirmed()
        flow = self.flow("next-batch")
        flow.s.update(phase="batch", jd_batch_stage="collect_more")
        flow.save()
        self.assertEqual("target_reached", flow.run()["code"])


if __name__ == "__main__":
    unittest.main()

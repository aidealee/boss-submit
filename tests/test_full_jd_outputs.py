"""Standalone entry points and HTML reporting for a batch reviewed before delivery."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ledger import Ledger
from reporting import write_report
from scripts import deliver_engine
from storage import write_json


class FullJdOutputs(unittest.TestCase):
    def test_approved_file_cannot_bypass_a_full_jd_run(self):
        for profile_mode, state, next_step in (
            ("full_jd_first", {}, "init --screening-mode full_jd_first"),
            ("card_first", {"phase": "halted", "screening_mode": "full_jd_first"}, "status"),
            ("card_first", {"phase": "decide", "screening_mode": "full_jd_first"}, "status"),
        ):
            with self.subTest(mode=profile_mode, state=state), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                profile = root / "profile.json"
                write_json(profile, {"screening_mode": profile_mode, "location_mode": "any"})
                write_json(root / "serial_progress.json", state)
                args = SimpleNamespace(profile=profile, jobs_file=root / "approvals.json", ack_risk=True)
                with patch.object(deliver_engine.cli, "page") as page, patch.object(deliver_engine, "approved") as approved:
                    result = deliver_engine.run_batch(args, root)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"], "full_jd_first_requires_serial")
                self.assertEqual(result["next"], next_step)
                page.assert_not_called()
                approved.assert_not_called()
                self.assertFalse((root / "job_records.sqlite3").exists())

    def test_finished_review_does_not_block_a_later_default_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile.json"
            approvals = root / "approvals.json"
            write_json(profile, {"location_mode": "any", "daily_target": 1})
            write_json(root / "serial_progress.json", {"phase": "finished", "screening_mode": "full_jd_first"})
            write_json(approvals, [])
            args = SimpleNamespace(profile=profile, jobs_file=approvals, ack_risk=False, max=0, progress=None)
            with patch.object(deliver_engine.cli, "page") as page:
                result = deliver_engine.run_batch(args, root)
            self.assertTrue(result["ok"])
            self.assertEqual(0, result["selected"])
            page.assert_not_called()

    def test_incomplete_inspections_have_their_own_report_section_and_no_delivery_outcome(self):
        state = {"phase": "queue", "screening_mode": "full_jd_first", "jd_batch_stage": "review",
                 "queue": [{"jobId": "a"}, {"jobId": "b"}], "jd_batch_reviews": {"a": {"status": "approved"}},
                 "jd_reviews": {
            "one": {"jobId": "one", "status": "approved"},
            "two": {"jobId": "two", "status": "duplicate"},
            "observed-card": {"jobId": "", "status": "incomplete", "code": "job_identity_unverified",
                              "reason": "详情与<岗位>不匹配", "title": "示例工程师", "company": "示例公司"}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json(root / "serial_progress.json", state)
            html = write_report(root).read_text(encoding="utf-8")
            self.assertIn("已归档 1 / 2 条", html)
            self.assertIn("未完成核查（1）", html)
            self.assertIn("详情与&lt;岗位&gt;不匹配", html)
            self.assertIn("未核实", html)
            self.assertIn("job_identity_unverified", html)
            self.assertNotIn("排除的岗位（", html)
            stats = Ledger(root, readonly=True).stats()
            self.assertEqual(stats["cumulative"]["total"], 0)
            legacy_html = write_report(root, state={}).read_text(encoding="utf-8")
            self.assertNotIn("完整 JD 核查（当前会话）", legacy_html)


if __name__ == "__main__":
    unittest.main()

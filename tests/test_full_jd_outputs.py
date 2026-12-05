"""Standalone entry points and HTML reporting for a batch reviewed before delivery."""
import tempfile
import unittest
from pathlib import Path

from ledger import Ledger
from reporting import write_report
from storage import write_json


class FullJdOutputs(unittest.TestCase):
    def test_unfinished_ordinary_search_remains_visible_after_switch(self):
        state = {"page": {"keyword_runs": [{"keyword": "sample", "exhausted": False,
                                            "incomplete_reason": "No <list> marker"}]}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = write_report(root, state=state).read_text(encoding="utf-8")
            self.assertIn("未查完的搜索词", html)
            self.assertIn("No &lt;list&gt; marker", html)
            state["page"]["keyword_runs"][0]["exhausted"] = True
            self.assertNotIn("No &lt;list&gt; marker", write_report(root, state=state).read_text(encoding="utf-8"))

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

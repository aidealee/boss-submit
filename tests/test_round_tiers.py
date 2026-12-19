"""Receipt-gated ordering across synthetic sources, with an isolated real ledger."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import full_jd
from browser import BrowserError
from ledger import Ledger
import tiers


class RoundTiers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Ledger(Path(temp.name))
        self.plan = tiers.new(["先序", "后序"], ["示例词"])
        self.s = {"session_id": "offline", "cross_page": self.plan, "phase": "build", "jd_batch_stage": "review",
                  "page": {"page_type": "recommend", "current_keyword": ""}, "jd_reviews": {},
                  "bridge_session": "test-bridge", "account_name": "fixture"}
        self.remaining = True
        self.flow = SimpleNamespace(s=self.s, ledger=self.ledger, end_page=lambda: None,
                                    target_progress=lambda: {"remaining": self.remaining})

    def stage(self, job_id, tier, status="approved"):
        keyword = self.s["page"]["current_keyword"]
        job = {"jobId": job_id, "source_url": "fixture://" + (keyword or "recommend"), "source_tab_id": 2,
               "source_position": "saved cursor"}
        decision = {"decision": "APPROVE", "tier": tier, "priority": 1}
        jd = {"jobId": job_id, "jd_text": "Fixture duties"}
        tiers.stage(self.flow, job, jd, decision, status)
        return job

    def end(self, verified=True):
        self.s["batch"] = {"exhausted": True, "exhaust_verified": verified, "exhaust_reason": "fixture observation"}
        tiers.end_window(self.flow)

    def search(self):
        self.s["page"] = {"page_type": "search", "current_keyword": self.plan["keywords"][0]}

    def test_later_page_first_tier_beats_earlier_lower_tier(self):
        self.stage("early", "后序")
        self.end()
        self.assertEqual("tier_next_page", self.s["phase"])
        self.assertNotIn("queue", self.s)
        self.search()
        self.stage("later", "先序")
        self.end()
        self.assertEqual("later", self.s["queue"][0]["jobId"])
        entry = self.plan["candidates"]["later"]
        self.assertEqual(("示例词", 2, "saved cursor", "Fixture duties"),
                         (entry["keyword"], entry["source_tab_id"], entry["job"]["source_position"], entry["jd"]["jd_text"]))

        row = self.ledger.record("offline", self.s["queue"][0], "unknown", operation_id="observation",
                                 detail="only a click", receipt={"evidence_kind": "send_click"})
        tiers.note_outcome(self.flow, row)
        tiers.advance(self.flow)
        self.assertEqual("tier_hold", self.s["phase"])
        self.assertEqual("later", self.plan["blockers"][0]["jobId"])
        tiers.resume(self.flow)
        self.assertEqual("tier_hold", self.s["phase"])
        self.ledger.review_attempt(row["operation_id"], "success", "fixture verified acknowledgement")
        tiers.resume(self.flow)
        self.assertEqual(("后序", "early"), (self.plan["current_tier"], self.s["queue"][0]["jobId"]))

    def test_user_target_takes_precedence_over_lower_tier(self):
        self.stage("earlier", "先序")
        self.stage("later", "后序")
        self.end()
        self.search()
        self.end()
        self.remaining = False
        tiers.advance(self.flow)
        self.assertEqual(("tier_done", 0), (self.s["phase"], self.s["next_index"]))
        self.assertNotEqual("后序", self.plan["current_tier"])

    def test_approved_fill_tier_runs_during_early_delivery_despite_unrelated_unread_job(self):
        self.plan.update(early_delivery={"action": "deliver"},
                         discovery_policy={"start_delivery_when": {"fill_tiers": ["后序"]}})
        self.stage("ready-job", "后序")
        self.s["jd_reviews"]["unread-job"] = {"jobId": "unread-job", "status": "incomplete", "reason": "partial JD"}
        tiers.advance(self.flow)
        self.assertEqual("ready-job", self.s["queue"][0]["jobId"])
        self.assertEqual("incomplete", self.s["jd_reviews"]["unread-job"]["status"])

    def test_conflict_reread_requires_same_current_id_and_observed_identity_on_both_tabs(self):
        original = dict(self.stage("shared", "先序"), title="Original title", company="Employer")
        old = tiers.review_source(self.s, original)
        new = tiers.review_source(self.s, dict(original, title="Updated title", source_tab_id=3))
        self.plan["conflicts"]["shared"] = [old, new]
        driver = Mock()
        self.flow.browser = lambda: driver
        self.flow.restore_candidate_source = Mock()
        current = {"jobId": "shared", "job_title": "Updated title", "company": "Employer",
                   "account_name": "account", "jd_text": "Current complete duties"}
        driver.align_card.return_value = {"jobId": "shared", "title": "Unrelated title", "company": "Employer"}
        driver.read_complete.side_effect = lambda job: current if job["title"] == "Updated title" else self._identity_error()
        self.assertTrue(tiers.recheck_conflict(self.flow, "shared"))
        driver.align_card.return_value["title"] = "Updated title"
        self.assertIsNone(tiers.recheck_conflict(self.flow, "shared"))
        self.assertEqual("Updated title", self.plan["unread"]["shared"]["job"]["title"])
        self.assertNotIn("shared", self.plan["candidates"])

    @staticmethod
    def _identity_error():
        raise BrowserError("job_identity_unverified", "registered title changed")

    def test_unavailable_conflict_source_holds_one_job_and_platform_gates_still_stop(self):
        self.s["round_plan"] = {"subagent_count": 1}
        job = self.stage("shared", "先序")
        source = tiers.review_source(self.s, job)
        self.plan["conflicts"]["shared"] = [source, dict(source, source_tab_id=4)]
        self.flow.restore_candidate_source = Mock(side_effect=BrowserError("stale_page", "source unavailable"))
        self.assertEqual("source unavailable", tiers.recheck_conflict(self.flow, "shared"))
        self.assertIn("shared", self.plan["conflicts"])
        self.assertEqual("stale_page", self.plan["unread"]["shared"]["retry_deferred"])
        self.flow.restore_candidate_source.side_effect = BrowserError("risk_control", "verification required")
        with self.assertRaises(BrowserError) as blocked:
            tiers.recheck_conflict(self.flow, "shared")
        self.assertEqual("risk_control", blocked.exception.code)

    def test_uncertified_page_and_unidentified_job_prevent_downgrade(self):
        self.stage("lower", "后序")
        self.end(verified=False)
        self.assertEqual("tier_hold", self.s["phase"])
        self.assertEqual([], self.plan["finished_pages"])
        tiers.resume(self.flow)
        self.assertEqual("batch", self.s["phase"])
        self.end()
        self.search()
        self.s["jd_reviews"]["observation"] = {"status": "incomplete", "jobId": None, "reason": "unverified row"}
        self.end()
        self.assertEqual("tier_hold", self.s["phase"])
        self.assertEqual("先序", self.plan["current_tier"])
        tiers.resume(self.flow)
        self.assertEqual("unverified row", self.plan["blockers"][0]["reason"])

    def test_old_completed_history_does_not_select_or_exclude_jobs(self):
        for key, fields in [("weak", {"receipt": {"evidence_kind": "send_click"}}),
                            ("legacy", {"legacy_source": "serial", "receipt": {"evidence_kind": "delivery_notice"}}),
                            ("proven", {"receipt": {"evidence_kind": "delivery_notice"}})]:
            job = self.stage(key, "先序")
            self.ledger.record("prior", job, "success", **fields)
        self.stage("unopened", "后序")
        self.end()
        self.search()
        self.end()
        self.assertEqual({"proven"}, self.ledger.confirmed_job_ids())
        self.assertEqual("queue", self.s["phase"])
        self.assertIn(self.s["queue"][0]["jobId"], {"legacy","proven","weak"})
        self.assertTrue(all(self.plan["candidates"][k]["status"] == "ready" for k in ("weak","legacy","proven")))

    def test_tier_order_and_decision_require_explicit_labels(self):
        for order, keys in [([], []), (["same", "same"], []), (["valid"], ["  "]), ("invalid", [])]:
            with self.subTest(order=order, keys=keys), self.assertRaises(ValueError):
                tiers.new(order, keys)
        for tier in (None, "undeclared"):
            with self.subTest(tier=tier), self.assertRaises(ValueError):
                tiers.validate_decision(self.s, {"decision": "APPROVE", "tier": tier})

    def test_retry_remains_blocked_until_the_original_job_has_a_semantic_verdict(self):
        upper = self.stage("original", "先序")
        self.stage("other", "后序")
        self.end()
        self.search()
        self.end()
        tiers.skip(self.flow, upper, "incomplete", "cannot identify original job")
        tiers.advance(self.flow)
        self.assertEqual("tier_hold", self.s["phase"])
        tiers.resume(self.flow)
        self.assertEqual(("", upper), (self.plan["retry"]["keyword"], self.s["queue"][0]))
        tiers.skip(self.flow, upper, "incomplete", "still missing")
        tiers.end_window(self.flow)
        self.assertEqual("tier_hold", self.s["phase"])
        self.assertEqual("still missing", self.plan["blockers"][0]["reason"])
        tiers.resume(self.flow)
        tiers.stage(self.flow, upper, {}, {"decision": "REJECT"}, "rejected")
        tiers.end_window(self.flow)
        self.assertEqual("other", self.s["queue"][0]["jobId"])
        self.assertFalse(self.plan["unread"])

    def test_contact_reported_before_send_skips_to_next_candidate_without_using_a_slot(self):
        self.s["round_id"] = "active"
        job = self.stage("previous", "先序")
        self.stage("other", "后序")
        self.end()
        self.search()
        self.end()
        original = self.ledger.record("s", job, "skipped", round_id="active", detail="该岗位已沟通过")
        tiers.note_outcome(self.flow, original)
        tiers.advance(self.flow)
        self.assertEqual(0, self.ledger.confirmed_round_success("active"))
        self.assertEqual("skipped", self.ledger.get_operation(original["operation_id"])["status"])
        self.assertEqual("previously_contacted", self.plan["candidates"]["previous"]["status"])
        self.assertTrue(self.ledger.seen("previous"))
        self.assertFalse(self.ledger.pending_round_contacts("active"))
        self.assertFalse(self.ledger.confirmed_job_ids())
        self.assertEqual("other", self.s["queue"][0]["jobId"])

    def test_old_checkpoint_separates_preclick_skips_from_original_pending_sends(self):
        self.s["round_id"] = "active"
        for key in ("existing", "uncertain"):
            job = self.stage(key, "先序")
            self.ledger.record("s", job, "skipped", detail="该岗位已沟通过", round_id="active",
                               receipt={"status": "skip", "detail": "该岗位已沟通过"})
            self.plan["candidates"][key]["status"] = "unconfirmed"
            self.plan["blockers"].append({"kind": "unconfirmed", "jobId": key})
        self.ledger.record("s", {"jobId": "uncertain"}, "unknown", operation_id="send",
                           receipt={"evidence_kind": "send_click"}, round_id="active")
        tiers.restore_precontact_skips(self.flow)
        self.assertEqual("previously_contacted", self.plan["candidates"]["existing"]["status"])
        self.assertEqual("unconfirmed", self.plan["candidates"]["uncertain"]["status"])
        self.assertEqual([{"kind": "unconfirmed", "jobId": "uncertain"}], self.plan["blockers"])
        self.assertEqual([{"jobId": "uncertain", "operation_id": "send"}],
                         self.ledger.pending_round_contacts("active"))
        self.assertTrue(self.ledger.seen("uncertain"))
        self.assertEqual(0, self.ledger.confirmed_round_success("active"))

    def test_can_retry_an_independent_blocker_without_unlocking_lower_tier(self):
        self.stage("low", "后序")
        for key in ("first-unread", "next-unread"):
            job = {"jobId": key, "source_url": "fixture://recommend", "source_tab_id": 2}
            self.plan["unread"][key] = tiers.review_source(self.s, job)
            self.s["jd_reviews"][key] = {"jobId": key, "status": "incomplete", "reason": "missing detail"}
        self.end()
        self.search()
        self.end()
        self.flow.args = SimpleNamespace(job_id="next-unread")
        tiers.resume(self.flow)
        self.assertEqual("next-unread", self.s["queue"][0]["jobId"])
        self.assertEqual("review", self.s["jd_batch_stage"])
        self.assertIn("first-unread", self.plan["unread"])
        self.assertEqual("ready", self.plan["candidates"]["low"]["status"])

    def test_nonqualifying_historical_job_cannot_block_a_tier(self):
        # Even an agent's tentative approval must pass the usual post-JD hard gates.
        job = {"jobId": "history", "source_tab_id": 1, "source_url": "fixture://original"}
        self.ledger.record("earlier", job, "unknown", detail="unverified")
        decision = {"decision": "APPROVE", "tier": "先序", "reason": "fixture", "priority": 1,
                    "sub": {"function": {"evidence": "fixture duties"}}}
        self.flow.audit = Mock()
        self.flow.profile = {"location_mode": "any", "min_salary_k": 10}
        self.flow.save, self.flow.next_step, self.flow.log = Mock(), Mock(), Mock()
        self.s.update(jd_batch_reviews={}, jd_batch_stage="review")
        self.s["page"]["pages_processed"] = 1
        self.s["batch"] = {"batch_num": 1}
        detail = {"jobId": "history", "ready": True, "has_more": False, "identity_basis": "panel_job_id",
                  "jd_section_found": True, "jd_clipped": False, "jd_text": "fixture duties",
                  "salary_decrypted": "3-5K/月"}
        decision["sub"] = {key: {"verdict": "PASS", "evidence": detail["jd_text"]}
                           for key in ("function", "salary", "direction")}
        with patch.object(full_jd, "advance"):
            full_jd.review_decision(self.flow, job, detail, decision)
        self.assertNotIn(job["jobId"], self.plan["candidates"])

    def test_format_only_duplicates_merge_and_conflicting_identity_requires_both_sources(self):
        old = dict(self.stage("shared", "先序"), title="样例甲", company="示例甲")
        prior = {"status": "approved", "jobId": "shared", "review_source": tiers.review_source(self.s, old)}
        self.s["jd_reviews"]["shared"] = prior
        self.end()
        self.search()
        other = dict(old, title="样例 甲", source_tab_id=3, source_url="fixture://other")
        self.assertFalse(tiers.conflicting_card(self.s, prior, other))
        self.assertTrue(tiers.conflicting_card(self.s, prior, dict(other, company="示例乙")))
        self.end()
        self.assertEqual("tier_hold", self.s["phase"])
        self.flow.restore_candidate_source, self.flow.browser = Mock(), Mock()
        read = self.flow.browser.return_value.read_complete
        read.side_effect = BrowserError("job_identity_unverified", "conflicting employer")
        tiers.resume(self.flow)
        self.assertEqual("tier_hold", self.s["phase"])
        self.assertIn("shared", self.plan["conflicts"])
        same = {"jobId": "shared", "account_name": "fixture", "jd_text": "Matching full text"}
        read.side_effect = [same | {"degree": "条件甲"}, same | {"degree": "条件乙"}]
        tiers.resume(self.flow)
        self.assertIn("shared", self.plan["conflicts"])
        self.assertEqual("tier_hold", self.s["phase"])
        read.side_effect = None
        read.return_value = same
        tiers.resume(self.flow)
        self.assertEqual(5, read.call_count)
        self.assertEqual("review", self.s["jd_batch_stage"])
        self.assertNotIn("shared", self.plan["candidates"])


if __name__ == "__main__":
    unittest.main()

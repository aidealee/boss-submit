"""A user amendment changes one review and cannot waive delivery evidence."""
import unittest
from unittest.mock import patch

import test_round_workflow as fixture
import test_native_subagents as native
import test_parallel_discovery as parallel
from ledger import Ledger
from storage import Checkpoint, write_json
import policy


class JobRecheck(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    state = fixture.RoundWorkflow.state
    step = fixture.RoundWorkflow.step
    start = fixture.RoundWorkflow.start
    review = fixture.RoundWorkflow.review
    review_card = fixture.RoundWorkflow.review_card
    approval = staticmethod(fixture.RoundWorkflow.approval)

    def change(self, key, values):
        path = self.root / "one-job.json"
        write_json(path, {"round_id": self.state["round_id"], "jobId": key,
                          "reason": "A new job-specific instruction.", "profile": values})
        return self.step("recheck-job", "--job-id", key, "--revision-file", str(path))

    def test_rechecks_rejected_job_without_replacing_other_jobs_or_the_round_profile(self):
        self.start()
        self.step("next-batch")
        self.step("build-queue")
        key = "early-card"
        self.step("read")
        decision = self.approval(key) | {"decision": "REJECT"}
        path = self.root / "proposal.json"
        write_json(path, decision)
        self.step("write-decision", "--decision-file", str(path))
        self.step("decide")
        self.assertEqual("rejected", self.state["jd_reviews"][key]["status"])
        before = self.state["effective_profile"]
        self.change(key, {"min_salary_k": 4})
        job = self.step("read")
        self.assertEqual("A new job-specific instruction.", job["job_requirement"])
        self.assertEqual(key, job["job"]["jobId"])
        write_json(path, self.approval(key))
        self.step("write-decision", "--decision-file", str(path))
        with patch("full_jd.apply_review_policy", wraps=policy.apply_review_policy) as gate:
            self.step("decide")
            self.assertEqual(4, gate.call_args.args[1]["min_salary_k"])
        self.assertEqual(before, self.state["effective_profile"])
        self.assertEqual("already_reviewed", self.change(key, {"min_salary_k": 4})["status"])
        self.assertEqual("spare-card", self.step("read")["job"]["jobId"])
        self.assertFalse(any(event[0] == "contact" for event in self.site.events))

    def test_attempt_or_security_override_cannot_become_a_new_approval(self):
        self.start()
        self.review(["early-card", "spare-card"])
        with self.assertRaises(ValueError):
            self.change("early-card", {"user_name": "different"})
        self.assertNotIn("job_requirements", self.state)
        from ledger import Ledger
        Ledger(self.root).record(self.state["session_id"], {"jobId": "spare-card"}, "unknown",
                                 operation_id="existing-attempt", detail="fixture")
        before = list(self.site.events)
        self.assertEqual("already_recorded", self.change("spare-card", {})["status"])
        self.assertEqual(before, self.site.events)

    def test_supplement_while_original_job_is_still_being_reviewed(self):
        self.start()
        self.step("next-batch")
        self.step("build-queue")
        job = self.step("read")["job"]
        self.change(job["jobId"], {})
        new_read = self.step("read")
        self.assertEqual(job["jobId"], new_read["job"]["jobId"])
        self.assertIn("job_requirement", new_read)
        self.assertFalse(any(event[0] == "contact" for event in self.site.events))

    def test_named_preference_exception_applies_at_send_but_only_to_named_job(self):
        write_json(self.root / "user_profile.json", {"location_mode": "any", "daily_target": 12,
                                                     "black_title": ["Fixture vacancy"]})
        self.start()
        self.review(["early-card", "spare-card"])
        self.step("evolve")
        self.review(["late-card"])
        self.assertFalse(self.state["cross_page"]["candidates"])
        key = "early-card"
        self.change(key, {"black_title": []})
        self.review_card(key)
        self.assertEqual({key}, set(self.state["cross_page"]["candidates"]))
        self.assertEqual(key, self.step("read")["job"]["jobId"])
        result = self.step("decide")
        self.assertEqual("success", result["status"])
        self.assertEqual("already_recorded", self.change(key, {"black_title": []})["status"])
        self.assertEqual([key], [jid for action, jid, _ in self.site.events if action == "contact"])


class ThreadedJobRecheck(unittest.TestCase):
    setUp = parallel.ParallelDiscovery.setUp
    step = parallel.ParallelDiscovery.step
    state = parallel.ParallelDiscovery.state
    start = parallel.ParallelDiscovery.start

    def test_job_retry_returns_to_another_pending_review(self):
        self.start()
        for _ in range(4):
            self.step("parallel-discover")
            if self.state["phase"] == "judgment":
                break
        previous = self.state["parallel"]["pending_reviews"]
        key = self.state["current_jd"]["jobId"]
        self.assertGreater(len(previous), 1)
        self.step("recheck-job", "--job-id", key, "--reason", "Read the complete duties again.")
        self.assertEqual(key, self.step("read")["job"]["jobId"])
        path = self.root / "decision.json"
        write_json(path, fixture.RoundWorkflow.approval(key))
        self.step("write-decision", "--decision-file", str(path))
        self.step("decide")
        self.assertNotIn("retry", self.state["cross_page"])
        self.assertEqual("judgment", self.state["phase"])
        self.assertIn(self.state["current_jd"]["jobId"], previous.keys()-{key})
        self.assertFalse(self.bridge.contacts)


class NativeJobRecheck(unittest.TestCase):
    setUp = native.NativeSubagents.setUp
    state = native.NativeSubagents.state
    step = native.NativeSubagents.step
    start = native.NativeSubagents.start
    discover_all = native.NativeSubagents.discover_all
    worker = native.NativeSubagents.worker
    review = native.NativeSubagents.review
    join = native.NativeSubagents.join

    def interrupt_retry(self, source):
        cp = Checkpoint(self.root)
        cp.state["cross_page"]["retry"] = source
        cp.state.update(phase="parallel_discovery", jd_batch_stage=None, queue=[], next_index=0,
                        current_index=0, current_jd=None, decision=None)
        cp.save()

    def test_withdrawn_legacy_wave_keeps_a_completed_rejection_and_prior_receipt(self):
        self.start()
        self.discover_all()
        key = "high"
        self.step("recheck-job", "--job-id", key, "--reason", "Check for an already-reviewed opening.")
        source = self.state["cross_page"]["retry"]
        wave = self.step("subagent-dispatch")
        ticket, = wave["tickets"]
        self.worker(ticket, "read")
        verdict = fixture.RoundWorkflow.approval(key) | {"decision": "REJECT", "reason": "Documented overlap."}
        result = self.worker(ticket, "submit", decision=verdict)
        self.join(wave, [{"slot": ticket["slot"], "agent_id": f"fixture-child-{ticket['slot']}",
                          "receipt": result["receipt"]}])
        cp = Checkpoint(self.root)
        cp.state["round_target"] = 2
        cp.save()
        ledger = Ledger(self.root)
        receipt = ledger.record(cp.state["session_id"], {"jobId": "recorded"}, "success",
                                round_id=cp.state["round_id"], operation_id="confirmed-operation",
                                receipt={"evidence_kind": "delivery_notice", "evidence": "消息已发送"})
        self.interrupt_retry(source)
        reviews = self.state["jd_reviews"]
        from job_review import retry_resolved
        saved = self.state
        result_tab = reviews[key]["review_source"]["source_tab_id"]
        self.assertNotEqual(source["source_tab_id"], result_tab)
        self.assertTrue(retry_resolved(saved))
        saved["source_tabs"][str(result_tab)].pop("previous_tab_ids")
        self.assertFalse(retry_resolved(saved))
        self.assertEqual("resume", self.step("status")["next"])
        resumed = self.step("resume")
        self.assertEqual(1, resumed["round_confirmed"])
        self.assertNotIn("retry", self.state["cross_page"])
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.assertNotEqual(key, self.state["queue"][0]["jobId"])
        self.assertEqual(reviews, self.state["jd_reviews"])
        self.assertEqual(receipt, ledger.get_operation("confirmed-operation"))
        self.assertFalse(self.bridge.contacts)

    def test_withdrawn_unanswered_legacy_retry_queues_only_its_original_job(self):
        self.start()
        self.discover_all()
        self.step("recheck-job", "--job-id", "high", "--reason", "Read the updated duties.")
        source = self.state["cross_page"]["retry"]
        self.interrupt_retry(source)
        self.assertEqual("subagent-dispatch", self.step("subagent-dispatch")["next"])
        self.assertEqual(["high"], [job["jobId"] for job in self.state["queue"]])
        wave = self.step("subagent-dispatch")
        ticket, = wave["tickets"]
        self.assertEqual(source["keyword"], ticket["keyword"])
        self.assertEqual("high", self.worker(ticket, "read")["job"]["jobId"])
        self.assertFalse(self.bridge.contacts)

    def test_one_worker_rereads_one_job_and_returns_to_approved_list(self):
        self.start()
        self.discover_all()
        key = "high"
        original = self.state["cross_page"]["candidates"][key]
        count = len(self.bridge.details)
        result = self.step("recheck-job", "--job-id", key, "--reason", "Reconsider the documented duties.")
        self.assertEqual("subagent-dispatch", result["next"])
        wave = self.step("subagent-dispatch")
        ticket, = wave["tickets"]
        item = self.worker(ticket, "read")
        self.assertEqual(key, item["job"]["jobId"])
        self.assertEqual("Reconsider the documented duties.", item["job_requirement"])
        self.assertEqual(original["keyword"], ticket["keyword"])
        self.assertEqual(count + 1, len(self.bridge.details))
        self.join(wave, [self.review(ticket)])
        self.assertEqual("ready", self.state["cross_page"]["candidates"][key]["status"])
        self.assertTrue(self.state["job_requirements"][key]["completed"])
        self.assertFalse(self.bridge.contacts)

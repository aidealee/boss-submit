"""Round-scoped early contacts, using the CLI workflow and an in-memory fake site."""
import json
import unittest
from unittest.mock import patch

import test_round_workflow as fixture
from ledger import Ledger
from storage import Checkpoint, write_json


CATEGORY = "Current round category"
CRITERION = "The duties explicitly include maintaining the sample material."
NEXT_QUERY = "another-fixture"


class ImmediateDelivery(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state
    contacts = fixture.RoundWorkflow.contacts

    def begin(self, first_page, later_page=(), *, goal=3, opt_in=True):
        self.site.pages = {fixture.QUERY: list(first_page), NEXT_QUERY: list(later_page)}
        self.plan["cross_page_priority"] = {
            "tiers": [fixture.FIRST, fixture.LATER], "keywords": [fixture.QUERY, NEXT_QUERY],
            "include_recommendation": False}
        if opt_in:
            self.plan["immediate_categories"] = {CATEGORY: CRITERION}
        write_json(self.criteria, self.plan)
        self.step("init", "--round-plan", str(self.criteria), "--additional", str(goal))
        self.criteria.unlink()
        self.step("next-batch")
        self.step("build-queue")

    def proposal(self, key, *, tier=fixture.FIRST, priority=1, category=None, evidence=None, verdict="APPROVE"):
        decision = dict(fixture.RoundWorkflow.approval(key), tier=tier, priority=priority)
        decision["decision"] = verdict
        if category is not None:
            decision["immediate_match"] = {"category": category, "evidence": [fixture.DUTIES] if evidence is None else evidence}
        path = self.root / "proposal.json"
        write_json(path, decision)
        self.step("write-decision", "--decision-file", str(path))

    def assess(self, key, **choice):
        result = self.step("read")
        self.assertEqual(key, result["job"]["jobId"])
        self.assertIn(fixture.DUTIES, result["job"]["jd_text"])
        self.proposal(key, **choice)
        return self.step("decide")

    def finish_immediate(self, key):
        self.assertEqual(key, self.step("read")["job"]["jobId"])
        return self.step("decide")

    def finish_window(self):
        self.assertEqual("verify_window", self.state["jd_batch_stage"])
        self.step("next-batch")

    def test_exception_contacts_one_job_then_returns_to_review_and_global_rank(self):
        self.begin(["ordinary-a", "early", "ordinary-b"], ["early", "later-top"])
        self.assess("ordinary-a", priority=2)
        self.assess("early", tier=fixture.LATER, category=CATEGORY)
        self.finish_immediate("early")
        self.assertEqual(["early"], [key for key, _ in self.contacts()])
        self.assertEqual([fixture.QUERY], [kw for event, kw, _ in self.site.events if event == "open"])
        self.assertEqual(1, self.step("status")["round_confirmed"])
        self.step("resume")
        self.assess("ordinary-b", tier=fixture.LATER)
        self.finish_window()
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.assess("later-top", priority=1)
        self.finish_window()
        self.assertEqual("tier_discovery", self.state["phase"])
        self.assertEqual(["early"], [key for key, _ in self.contacts()])
        self.step("seal-discovery")
        for key in ("later-top", "ordinary-a"):
            self.assertEqual(key, self.step("read")["job"]["jobId"])
            self.step("decide")
        self.assertEqual(["early", "later-top", "ordinary-a"], [key for key, _ in self.contacts()])
        self.assertEqual(0, self.step("status")["remaining"])

    def test_unconfigured_category_cannot_send_before_sealing(self):
        self.begin(["ordinary"], opt_in=False)
        self.step("read")
        with self.assertRaises(ValueError):
            self.proposal("ordinary", category=CATEGORY)
        self.proposal("ordinary")
        self.step("decide")
        self.assertEqual([], self.contacts())

    def test_category_must_be_declared_and_evidence_must_be_in_the_current_jd(self):
        self.begin(["checked"])
        self.step("read")
        for category, evidence, verdict in (("Other category", [fixture.DUTIES], "APPROVE"),
                                           (CATEGORY, [], "APPROVE"), (CATEGORY, [""], "APPROVE"),
                                           (CATEGORY, ["This quote does not exist in the JD."], "APPROVE"),
                                           (CATEGORY, [fixture.DUTIES], "REJECT")):
            with self.subTest(category=category, evidence=evidence, verdict=verdict), self.assertRaises(ValueError):
                self.proposal("checked", category=category, evidence=evidence, verdict=verdict)
        self.assertEqual([], self.contacts())

    def test_platform_contact_state_and_incomplete_identity_never_enter_early_send(self):
        self.begin(["prior", "unread"])
        Ledger(self.root).record("prior-session", {"jobId": "prior"}, "success", "APPROVE",
                                 receipt={"evidence_kind": "delivery_notice"})
        self.site.previously_contacted.add("prior")
        self.assess("prior", category=CATEGORY)
        self.site.errors["unread"] = "job_identity_unverified"
        self.assertEqual("incomplete", self.step("read")["status"])
        self.assertEqual([], self.contacts())
        self.assertEqual(0, self.step("status")["round_confirmed"])

    def test_changed_description_invalidates_early_approval_on_reread(self):
        self.begin(["changed"])
        self.assess("changed", category=CATEGORY)
        original_read = fixture.OfflineDriver.read_complete
        def changed_read(driver, job):
            data = original_read(driver, job)
            data["jd_text"] = "The duties have changed since approval. " + fixture.PAY
            return data
        with patch.object(fixture.OfflineDriver, "read_complete", changed_read):
            self.assertEqual("incomplete", self.step("read")["status"])
        self.assertEqual([], self.contacts())
        self.assertEqual("incomplete", self.state["jd_reviews"]["changed"]["status"])

    def test_explicit_review_attachments_must_parse_before_saving(self):
        self.begin(["review"])
        self.step("read")
        original = fixture.RoundWorkflow.approval("review")
        original["evidence"] = {"old": "original evidence"}
        decision = self.root / "proposal.json"
        write_json(decision, original)
        missing = str(self.root / "missing.json")
        invalid = self.root / "invalid.json"
        invalid.write_text("{", encoding="utf8")
        for key in ("sub", "evidence"):
            for flag, value in [(f"--{key}-file", missing), (f"--{key}-file", str(invalid)), (f"--{key}-json", "{")]:
                with self.subTest(flag=flag, value=value), self.assertRaisesRegex(ValueError, flag):
                    self.step("write-decision", "--decision-file", str(decision), flag, value)
                self.assertEqual("judgment", self.state["phase"])
                self.assertFalse(self.state.get("decision"))
        sub_file = self.root / "sub.json"
        write_json(sub_file, original["sub"])
        result = self.step("write-decision", "--decision-file", str(decision), "--sub-file", str(sub_file),
                           "--evidence-json", json.dumps({}))
        self.assertEqual({}, result["decision"]["evidence"])
        self.assertEqual(original["sub"], result["decision"]["sub"])
        self.assertEqual([], self.contacts())

    def test_conflicting_operation_is_quarantined_before_contact(self):
        self.begin(["intended", "next"])
        self.assess("intended", category=CATEGORY)
        self.step("read")
        args = fixture.parser().parse_args(["--work-dir", str(self.root), "--step", "decide"])
        flow = fixture.Workflow(self.root, args)
        operation = flow.operation_id()
        historical = flow.ledger.record(flow.s["session_id"], {"jobId": "other"}, "failed", operation_id=operation)
        result = self.step("decide")
        self.assertEqual("incomplete", result["status"])
        self.assertEqual("operation_conflict", self.state["jd_reviews"]["intended"]["code"])
        self.assertEqual(historical, flow.ledger.get_operation(operation))
        self.assertIsNone(self.state.get("inflight"))
        self.assertEqual([], self.contacts())
        self.assess("next")

    def test_changed_account_blocks_early_contact(self):
        self.begin(["account-check"])
        self.assess("account-check", category=CATEGORY)
        self.site.tabs[self.state["tab_id"]]["user"] = "different-fixture-user"
        self.assertEqual("account_mismatch", self.step("read")["code"])
        self.assertEqual([], self.contacts())

    def test_changed_cited_field_invalidates_approval_even_if_body_is_identical(self):
        self.begin(["changed-field"])
        field_value = "Synthetic category field"
        original_read = fixture.OfflineDriver.read_complete
        def with_field(driver, job):
            return dict(original_read(driver, job), industry=field_value)
        with patch.object(fixture.OfflineDriver, "read_complete", with_field):
            self.assess("changed-field", category=CATEGORY, evidence=[fixture.DUTIES, field_value])
            field_value = "Other synthetic field"
            self.assertEqual("incomplete", self.step("read")["status"])
        self.assertEqual([], self.contacts())

    def test_categories_without_cross_page_or_additional_require_full_jd_and_strong_receipt(self):
        self.site.pages[""] = ["early", "ordinary"]
        write_json(self.criteria, {"immediate_categories": {CATEGORY: CRITERION}})
        self.step("init", "--round-plan", str(self.criteria))
        self.assertEqual("full_jd_first", self.state["screening_mode"])
        self.assertFalse(self.state.get("cross_page"))
        self.step("next-batch")
        self.step("build-queue")
        self.site.weak_receipts.add("early")
        self.assess("early", category=CATEGORY)
        self.finish_immediate("early")
        stats = Ledger(self.root).stats()
        self.assertEqual(0, stats["cumulative"]["success"])
        self.assertEqual(["early"], [r["jobId"] for r in stats["unresolved_attempts"]])
        self.assess("ordinary")
        self.finish_window()
        self.assertEqual("ordinary", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual(["early", "ordinary"], [key for key, _ in self.contacts()])

    def test_ordinary_batch_without_round_goal_needs_independent_receipt(self):
        self.site.pages[""] = ["ordinary"]
        write_json(self.criteria, {"page_filters": self.filters})
        self.step("init", "--round-plan", str(self.criteria))
        self.step("next-batch")
        self.step("build-queue")
        self.assess("ordinary")
        self.finish_window()
        self.step("read")
        self.site.weak_receipts.add("ordinary")
        self.assertEqual("unknown", self.step("decide")["status"])
        ledger = Ledger(self.root)
        self.assertEqual(0, ledger.cumulative_success())
        self.assertEqual(["ordinary"], [row["jobId"] for row in ledger.stats()["unresolved_attempts"]])
        self.assertTrue(ledger.seen("ordinary"))

    def test_true_receipt_hold_and_old_checkpoint_resume_without_repeating_contacts(self):
        keys = ["position-a", "position-b", "position-c", "position-d"]
        self.begin(keys, goal=8)
        self.site.weak_receipts.update(keys)
        for key in keys[:3]:
            self.assess(key, category=CATEGORY)
            self.finish_immediate(key)
        state = self.state
        self.assertEqual("consecutive_unknown", state["stop_reason"])
        self.assertEqual(3, state["unknown_streak"])
        held = self.step("resume", "--ack-risk")
        self.assertEqual("reconcile", held["next"])
        self.assertEqual(3, len(held["pending"]))

        ledger = Ledger(self.root)
        pending = ledger.unresolved_round_attempts(state["round_id"])
        for original in pending:
            self.step("reconcile", "--job-id", original["jobId"], "--operation-id", original["operation_id"],
                      "--outcome", "success", "--reason", "Verified an outgoing greeting for the original contact.")
        # Simulate the persisted 2.4.3 halt after these operations were accounted.
        cp = Checkpoint(self.root)
        cp.state.update(stop_reason="consecutive_unknown", stop_manual=True, unknown_streak=3)
        cp.save()
        self.assertEqual("resume", self.step("status")["next"])
        self.assertNotEqual("halted", self.step("resume")["phase"])
        self.assertEqual(state["round_id"], self.state["round_id"])
        self.assess(keys[-1], category=CATEGORY)
        self.finish_immediate(keys[-1])
        self.assertEqual(1, self.state["unknown_streak"])
        self.assertNotEqual("halted", self.state["phase"])
        self.assertEqual(keys, [key for key,_ in self.contacts()])
        self.assertEqual(3, self.step("status")["round_confirmed"])
        self.assertEqual([keys[-1]], [row["jobId"] for row in ledger.unresolved_round_attempts(state["round_id"])])

    def test_inflight_review_rejects_wrong_job_operation_or_queue_index(self):
        self.begin(["intended", "other"], goal=1)
        self.assess("intended", category=CATEGORY)
        self.step("read")
        with patch.object(fixture.OfflineDriver, "deliver", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.step("decide")
        intent = self.state["inflight"]
        for extra in [("--job-id", "other"), ("--operation-id", "other-operation")]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.step("reconcile", *extra, "--outcome", "success", "--reason", "Unrelated fixture receipt.")
        cp = fixture.Checkpoint(self.root)
        cp.state["next_index"] = 2
        cp.save()
        with self.assertRaises(ValueError):
            self.step("reconcile", "--job-id", "intended", "--operation-id", intent["operation_id"],
                      "--outcome", "success", "--reason", "Original fixture receipt.")
        self.assertEqual(intent, self.state["inflight"])
        self.assertEqual(0, Ledger(self.root).cumulative_success())
        self.assertEqual([], self.contacts())

    def test_unconfirmed_receipt_never_becomes_a_success_or_a_second_attempt(self):
        self.begin(["uncertain", "next"], goal=1)
        self.site.weak_receipts.add("uncertain")
        self.assess("uncertain", category=CATEGORY)
        self.finish_immediate("uncertain")
        status = self.step("status")
        self.assertEqual((0, 1), (status["round_confirmed"], status["remaining"]))
        pending = Ledger(self.root).pending_round_contacts(self.state["round_id"])
        self.assertEqual(["uncertain"], [p["jobId"] for p in pending])
        self.step("resume")
        self.assertEqual(["uncertain"], [key for key, _ in self.contacts()])
        self.step("reconcile", "--job-id", "uncertain", "--operation-id", pending[0]["operation_id"],
                  "--outcome", "success", "--reason", "Observed receipt on the synthetic job.")
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual("confirmed", self.state["cross_page"]["candidates"]["uncertain"]["status"])
        self.assertEqual(["uncertain"], [key for key, _ in self.contacts()])

    def test_unconfirmed_early_high_tier_holds_lower_tier_at_seal(self):
        self.begin(["uncertain"], ["uncertain", "normal-lower"])
        self.site.weak_receipts.add("uncertain")
        self.assess("uncertain", category=CATEGORY)
        self.finish_immediate("uncertain")
        self.finish_window()
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.assess("normal-lower", tier=fixture.LATER)
        self.finish_window()
        self.step("seal-discovery")
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertEqual(["uncertain"], [b["jobId"] for b in self.state["cross_page"]["blockers"]])
        self.step("resume")
        self.assertEqual(["uncertain"], [key for key, _ in self.contacts()])
        self.step("reconcile", "--job-id", "uncertain", "--outcome", "success",
                  "--reason", "Confirmed the synthetic receipt after discovery.")
        self.assertEqual("normal-lower", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual(["uncertain", "normal-lower"], [key for key, _ in self.contacts()])

    def test_restart_after_contact_before_receipt_keeps_operation_and_next_job(self):
        self.begin(["interrupted", "resume-here"])

        def disconnect(driver, job, jd):
            marker = self.state["inflight"]
            self.assertEqual(job["jobId"], marker["jobId"])
            self.site.events.append(("contact", job["jobId"], driver.tab_id))
            raise KeyboardInterrupt()
        with patch.object(fixture.OfflineDriver, "deliver", disconnect), self.assertRaises(KeyboardInterrupt):
            self.assess("interrupted", category=CATEGORY)
            self.finish_immediate("interrupted")
        marker = self.state["inflight"]
        self.assertEqual(marker, self.step("resume")["inflight"])
        self.step("reconcile", "--outcome", "success", "--reason", "Observed synthetic receipt after restart.")
        self.assertEqual(1, self.step("status")["round_confirmed"])
        self.assess("resume-here")
        self.assertEqual(["interrupted"], [key for key, _ in self.contacts()])

    def test_restart_after_ledger_commit_recovers_receipt_and_advances_once(self):
        self.begin(["committed", "resume-here"])
        self.assess("committed", category=CATEGORY)
        self.assertEqual("committed", self.step("read")["job"]["jobId"])
        with patch.object(fixture.Workflow, "complete", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.step("decide")
        self.assertEqual("committed", self.state["inflight"]["jobId"])
        row = Ledger(self.root).get_operation(self.state["inflight"]["operation_id"])
        self.assertEqual(("committed", "success"), (row["jobId"], row["status"]))
        with self.assertRaises(ValueError):
            self.step("reconcile", "--operation-id", "unrelated-operation", "--outcome", "success",
                      "--reason", "Unrelated fixture receipt.")
        self.assertIsNotNone(self.state["inflight"])
        self.step("resume")
        self.assertIsNone(self.state["inflight"])
        self.assertEqual(1, self.step("status")["round_confirmed"])
        self.assess("resume-here")
        self.assertEqual(["committed"], [key for key, _ in self.contacts()])

"""Simulated receipts and page-bound workers; no external contact."""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from browser import BrowserError
from ledger import Ledger
from round_plan import validate_round_plan
from storage import write_json
import tiers
import test_immediate_delivery as serial
import test_rolling_subagents as rolling
from test_round_workflow import FIRST, LATER, QUERY
from workflow import Workflow


class Quota(unittest.TestCase):
    def test_only_this_rounds_distinct_confirmations_grant_credit(self):
        labels = ["group-a", "group-b", "outside"]
        rule = {"tiers": labels[:2], "gt_percent": 50}
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            flow = SimpleNamespace(s={"round_id": "round", "cross_page": {"confirmed_share": rule}}, ledger=ledger)
            def send(job, tier, status="success", rid="round"):
                return ledger.record("session", {"jobId": job}, status, "APPROVE", operation_id=f"{rid}-{job}",
                                     round_id=rid, tier=tier, receipt={"evidence_kind": "delivery_notice"})
            send("prior", labels[0], rid="older")
            # Historical receipt is not new credit, and the same job has no
            # current delivery receipt when the platform says it is contacted.
            send("prior", labels[0], "skipped")
            send("unsettled", labels[1], "unknown")
            self.assertFalse(tiers.quota_allows(flow, labels[-1]))
            send("one", labels[0])
            self.assertFalse(tiers.quota_allows(flow, labels[-1]), "One of two would be exactly half")
            ledger.review_attempt("round-unsettled", "success", "Fixture receipt")
            self.assertTrue(tiers.quota_allows(flow, labels[-1]))
            low = send("possible-outside", labels[-1], "unknown")
            self.assertFalse(tiers.quota_allows(flow, labels[-1]), "An outstanding send reserves its possible share")
            ledger.review_attempt(low["operation_id"], "failed", "Fixture failure")
            self.assertTrue(tiers.quota_allows(flow, labels[-1]))
            self.assertEqual({"in_group": 2, "total": 2, "reserved_outside": 0}, tiers.quota_snapshot(flow))

    def test_invalid_and_undeclared_policy_rejected(self):
        for policy in ({"immediate_tiers": ["missing"]}, {"immediate_tiers": []},
                       {"confirmed_share": {"tiers": [FIRST], "gt_percent": 100}},
                       {"confirmed_share": {"tiers": [FIRST], "gt_percent": True}},
                       {"confirmed_share": {"tiers": ["missing"], "gt_percent": 10}}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                validate_round_plan({"cross_page_priority": {"tiers": [FIRST], "keywords": [], **policy}})


class SerialStream(unittest.TestCase):
    setUp = serial.ImmediateDelivery.setUp
    step = serial.ImmediateDelivery.step
    state = serial.ImmediateDelivery.state
    contacts = serial.ImmediateDelivery.contacts
    proposal = serial.ImmediateDelivery.proposal
    assess = serial.ImmediateDelivery.assess
    finish_immediate = serial.ImmediateDelivery.finish_immediate

    def test_evidence_category_held_for_quota_is_offered_when_credit_arrives(self):
        self.site.pages = {QUERY: ["held", "first", "second", "unread"]}
        self.plan["immediate_categories"] = {serial.CATEGORY: serial.CRITERION}
        self.plan["cross_page_priority"] = {"tiers": [FIRST, LATER], "keywords": [QUERY],
            "include_recommendation": False, "confirmed_share": {"tiers": [FIRST], "gt_percent": 50}}
        write_json(self.criteria, self.plan)
        self.step("init", "--round-plan", str(self.criteria), "--additional", "4")
        self.step("next-batch")
        self.step("build-queue")
        self.assess("held", category=serial.CATEGORY, tier=LATER)
        self.assertFalse(self.contacts())
        for key in ("first", "second"):
            self.assess(key, category=serial.CATEGORY, tier=FIRST)
            self.finish_immediate(key)
            if key == "first":
                self.step("resume")
        self.finish_immediate("held")
        self.assertEqual(["first", "second", "held"], [key for key, _ in self.contacts()])
        self.step("resume")
        self.assertEqual("unread", self.step("read")["job"]["jobId"])

    def test_quota_held_candidate_runs_when_second_confirmed_group_receipt_arrives(self):
        labels = [FIRST, "second fixture tier", LATER]
        self.site.pages = {QUERY: ["outside", "group-one", "group-two", "still-unread"]}
        self.plan["cross_page_priority"] = {"tiers": labels, "keywords": [QUERY], "source_strategy": "adaptive",
            "include_recommendation": False, "immediate_tiers": labels,
            "confirmed_share": {"tiers": labels[:2], "gt_percent": 50}}
        write_json(self.criteria, self.plan)
        self.step("init", "--round-plan", str(self.criteria), "--additional", "4")
        self.step("next-batch")
        self.step("build-queue")
        self.assess("outside", tier=LATER)
        self.assertEqual("ready", self.state["cross_page"]["candidates"]["outside"]["status"])
        balance = self.step("status")["cross_page_priority"]["confirmed_share_progress"]
        self.assertEqual((0, ["outside"]), (balance["total"], balance["quota_held_job_ids"]))
        self.assess("group-one", tier=FIRST)
        self.finish_immediate("group-one")
        self.assertEqual("resume", self.step("status")["next"])
        self.step("resume")
        self.assess("group-two", tier=labels[1])
        self.finish_immediate("group-two")
        self.assertEqual("stream", self.state["jd_batch_stage"])
        self.finish_immediate("outside")
        self.step("resume")
        self.assertEqual("still-unread", self.step("read")["job"]["jobId"])
        self.assertEqual(["group-one", "group-two", "outside"], [key for key, _ in self.contacts()])


class NativeStream(unittest.TestCase):
    setUp = rolling.RollingSubagents.setUp
    step = rolling.RollingSubagents.step
    state = rolling.RollingSubagents.state
    worker = rolling.RollingSubagents.worker
    review = rolling.RollingSubagents.review
    register = rolling.RollingSubagents.register
    start = rolling.RollingSubagents.start
    pump = rolling.RollingSubagents.pump

    def test_fast_approved_job_can_send_before_an_unrelated_reader_submits(self):
        fast, slow = self.start(immediate_tiers=[FIRST, LATER])
        self.review(fast)
        result = self.pump()
        self.assertEqual([slow], result["tickets"])
        self.assertEqual("deliver-reviewed --job-id low", result["next"])
        self.assertEqual(result["next"], self.step("resume")["next"])
        sent = self.step("deliver-reviewed", "--job-id", "low")
        self.assertEqual("target_reached", sent["code"])
        self.assertEqual([(fast["tab_id"], "low")], self.bridge.contacts)

    def test_fast_send_preserves_pending_lease_and_returns_to_registered_agents(self):
        fast, slow = self.start(goal=3, immediate_tiers=[FIRST, LATER])
        self.review(fast)
        self.assertIn("deliver-reviewed", self.pump()["next"])
        sent = self.step("deliver-reviewed", "--job-id", "low")
        self.assertEqual("success", sent["status"])
        self.assertEqual("subagent-pump", sent["next"])
        self.assertEqual([slow], self.state["subagent_wave"]["tickets"])
        self.review(slow)
        self.assertIn("deliver-reviewed --job-id high", self.pump()["next"])
        self.assertEqual("success", self.step("deliver-reviewed", "--job-id", "high")["status"])
        self.assertEqual(2, self.step("status")["round_confirmed"])
        self.assertEqual(["low", "high"], [key for _, key in self.bridge.contacts])

    def test_remount_waits_for_a_reader_slot_without_losing_approval_or_renewing(self):
        fast, slow = self.start(goal=3, immediate_tiers=[LATER])
        self.review(fast)
        self.assertEqual("deliver-reviewed --job-id low", self.pump()["next"])
        with patch.object(Workflow, "restore_candidate_source", side_effect=BrowserError("page_limit_reached", "Full")):
            waiting = self.step("deliver-reviewed", "--job-id", "low")
        self.assertEqual(("subagent-pump", "low"), (waiting["next"], waiting["waiting_for_delivery_slot"]))
        self.assertFalse(self.bridge.contacts)
        self.assertEqual("ready", self.state["cross_page"]["candidates"]["low"]["status"])
        idle = self.pump()
        self.assertEqual(("subagent-pump", [slow], []), (idle["next"], idle["tickets"], idle["renewed_slots"]))
        self.review(slow)
        self.assertEqual("deliver-reviewed --job-id low", self.pump()["next"])
        self.assertEqual("success", self.step("deliver-reviewed", "--job-id", "low")["status"])
        self.assertEqual(["low"], [key for _, key in self.bridge.contacts])

    def test_another_reader_reviewing_the_same_id_fences_that_candidate(self):
        self.bridge.pages = {"alpha": ["shared"], "beta": ["shared"]}
        self.bridge.employers["beta", "shared"] = "Different fixture employer"
        one, two = self.start(immediate_tiers=[FIRST, LATER])
        self.worker(two, "read")
        self.review(one)
        first = self.pump()
        self.assertNotIn("deliver-reviewed", first["next"])
        self.review(two)
        self.pump()
        self.assertIn("shared", self.state["cross_page"]["conflicts"])
        self.assertFalse(self.bridge.contacts)

    def test_platform_incident_published_after_offer_prevents_contact(self):
        fast, slow = self.start(immediate_tiers=[FIRST, LATER])
        self.review(fast)
        self.assertIn("deliver-reviewed", self.pump()["next"])
        self.bridge.failures["high"] = "risk_control"
        self.assertEqual("incident", self.worker(slow, "read")["status"])
        self.assertEqual("subagent-pump", self.step("deliver-reviewed", "--job-id", "low")["next"])
        self.assertEqual("risk_control", self.pump()["code"])
        self.assertFalse(self.bridge.contacts)

    def test_reconciling_group_receipt_while_another_slot_is_active_releases_quota(self):
        self.bridge.pages = {"alpha": ["low"], "beta": ["high"]}
        fast, slow = self.start(goal=5, immediate_tiers=[FIRST, LATER],
                                confirmed_share={"tiers": [FIRST], "gt_percent": 50})
        ledger = Ledger(self.root)
        for key, status in (("one", "success"), ("unsettled", "unknown")):
            ledger.record(self.state["session_id"], {"jobId": key}, status, "APPROVE",
                          operation_id=key, round_id=self.state["round_id"], tier=FIRST,
                          receipt={"evidence_kind": "delivery_notice"})
        self.review(fast)
        self.assertEqual("subagent-pump", self.pump()["next"])
        renewed = next(t for t in self.state["subagent_wave"]["tickets"] if t["slot"] == fast["slot"])
        self.review(renewed)
        self.assertEqual("subagent-pump", self.pump()["next"])
        self.assertEqual([slow], self.state["subagent_wave"]["tickets"])
        result = self.step("reconcile", "--job-id", "unsettled", "--operation-id", "unsettled",
                           "--outcome", "success", "--reason", "Fixture receipt verified")
        self.assertEqual("deliver-reviewed --job-id low", result["next"])
        self.assertEqual("success", self.step("deliver-reviewed", "--job-id", "low")["status"])
        [(contact_tab, contact_job)] = self.bridge.contacts
        self.assertEqual("low", contact_job)
        self.assertNotEqual(slow["tab_id"], contact_tab)
        self.assertIn((contact_tab, contact_job), self.bridge.details)
        self.assertEqual([slow], self.state["subagent_wave"]["tickets"])

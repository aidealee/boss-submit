"""Recover a committed delivery wave and finish only the existing approvals."""
import unittest

import test_conditional_discovery as fixture
import test_recommendation_pool as native
import test_round_workflow as serial
from storage import Checkpoint, write_json
from test_round_workflow import FIRST, LATER, QUERY


class DrainApproved(unittest.TestCase):
    setUp = serial.RoundWorkflow.setUp
    step = serial.RoundWorkflow.step
    state = serial.RoundWorkflow.state
    send = serial.RoundWorkflow.send
    contacts = serial.RoundWorkflow.contacts
    start = fixture.ConditionalDiscovery.start
    review = fixture.ConditionalDiscovery.review

    def prepare(self):
        self.start({"start_delivery_when": {"condition": "current round condition", "fill_tiers": [LATER]}},
                   ["a", "b", "unread"], ["other"], goal=5)
        self.review("a", FIRST)
        self.review("b", LATER)
        self.step("start-delivery", "--reason", "observed boundary")
        self.send("a")

    def test_single_page_drains_current_approval_without_reading_trailing_cards(self):
        self.site.pages = {"": ["one", "tail"]}
        self.step("init", "--additional", "3")
        self.step("next-batch")
        self.step("build-queue")
        self.review("one")
        self.step("drain-approved")
        self.step("init")
        self.assertEqual("one", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual("finish", self.step("resume")["next"])
        self.assertEqual(["one"], [key for key,_ in self.contacts()])
        self.assertNotIn("tail", [key for event,key,_ in self.site.events if event == "read"])

    def test_existing_wave_wins_over_reopened_search_and_repeated_start_is_idempotent(self):
        self.prepare()
        cp = Checkpoint(self.root)
        cp.state.update(phase="opening", pending_page={"keyword": "second"})
        cp.save()
        before = list(self.site.events)
        for action in ("start-delivery", "resume", "start-delivery"):
            self.step(action)
            self.assertEqual(("queue", "b"), (self.state["phase"], self.state["queue"][0]["jobId"]))
        self.assertEqual(before, self.site.events)
        self.assertEqual(1, self.step("status")["round_confirmed"])

    def test_send_existing_then_finish_never_reads_new_job_or_searches(self):
        self.prepare()
        prior = list(self.site.events)
        self.assertNotEqual("finished", self.step("finish")["phase"])
        self.step("drain-approved", "--reason", "Only deliver already approved jobs")
        self.step("resume")
        with self.assertRaises(ValueError):
            self.step("evolve")
        self.assertEqual("b", self.state["queue"][0]["jobId"])
        self.step("drain-approved")
        self.send("b")
        self.assertEqual("finish", self.step("resume")["next"])
        self.assertEqual("finished", self.step("finish")["phase"])
        self.assertEqual(["a", "b"], [k for k, _ in self.contacts()])
        self.assertFalse(any(op == "open" or (op == "read" and k in {"unread", "other"})
                             for op,k,_ in self.site.events[len(prior):]))

    def test_lost_receipt_survives_finish_and_resumes_without_a_second_click(self):
        self.prepare()
        self.step("drain-approved")
        self.site.weak_receipts.add("b")
        self.send("b")
        self.assertEqual("reconcile", self.step("resume")["next"])
        self.assertEqual("reconcile", self.step("finish")["next"])
        self.assertEqual("tier_hold", self.state["phase"])
        self.step("reconcile", "--job-id", "b", "--outcome", "success", "--reason", "Verified synthetic communication")
        self.assertEqual("finish", self.step("resume")["next"])
        self.assertEqual(2, self.step("status")["round_confirmed"])
        self.assertEqual(["a", "b"], [k for k, _ in self.contacts()])

    def test_goal_revision_recovers_legacy_premature_finish_without_opening_search(self):
        self.prepare()
        cp = Checkpoint(self.root)
        cp.state.update(phase="finished", halted_from="")
        cp.save()
        change = self.root / "goal.json"
        write_json(change, {"round_id": self.state["round_id"], "base_revision": 0, "round_target": 5})
        self.step("revise-round", "--revision-file", str(change))
        self.assertEqual("queue", self.state["phase"])
        self.assertEqual("b", self.state["queue"][0]["jobId"])
        self.assertEqual(1, self.step("status")["round_confirmed"])

    def test_quota_revision_keeps_shortlist_and_does_not_open_search(self):
        self.prepare()
        self.step("drain-approved")
        change = self.root / "scope.json"
        def revise(base, percent):
            write_json(change, {"base_revision": base, "round_id": self.state["round_id"], "plan": {
                "cross_page_priority": {"confirmed_share": {"tiers": [FIRST], "gt_percent": percent}}}})
            self.step("revise-round", "--revision-file", str(change))
        before = list(self.site.events)
        revise(0, 90)
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertEqual("quota", self.state["drain_approved"]["blockers"][0]["kind"])
        revise(1, 20)
        self.assertEqual("queue", self.state["phase"])
        self.assertEqual("b", self.state["queue"][0]["jobId"])
        self.assertEqual(before, self.site.events)

    def test_new_semantic_requirements_hold_same_shortlist_for_new_review(self):
        self.prepare()
        self.step("drain-approved")
        before = list(self.site.events)
        change = self.root / "scope.json"
        write_json(change, {"base_revision": 0, "round_id": self.state["round_id"],
                             "plan": {"review_criteria": "New synthetic duties"}})
        self.step("revise-round", "--revision-file", str(change))
        self.assertEqual("recheck-job", self.step("resume")["next"])
        self.assertEqual("incomplete", self.state["cross_page"]["candidates"]["b"]["status"])
        self.assertEqual(before, self.site.events)


class NativeDrain(unittest.TestCase):
    setUp = native.RecommendationPool.setUp
    step = native.RecommendationPool.step
    state = native.RecommendationPool.state
    worker = native.RecommendationPool.worker
    review = native.RecommendationPool.review
    register = native.RecommendationPool.register
    start = native.RecommendationPool.start

    def test_freezes_unsent_leases_and_imports_already_attested_approval(self):
        tickets = self.start([["one"], ["other"]])
        self.review(tickets[0])
        self.step("subagent-pump", "--wave-id", self.wave)
        current = self.state["subagent_wave"]["tickets"]
        occupied = next(t for t in current if t["slot"] == tickets[0]["slot"])
        self.review(occupied)
        self.assertIsNotNone(self.state.get("subagent_wave"))
        self.step("drain-approved")
        self.assertNotIn("subagent_wave", self.state)
        self.assertEqual(["one"], list(self.state["cross_page"]["candidates"]))
        self.assertEqual("deliver-reviewed --job-id one", self.step("resume")["next"])
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual(["one"], [job for _, job in self.bridge.details])

    def test_recommendation_only_never_recovers_an_unrelated_pending_search(self):
        self.start([["one"], ["other"]])
        self.step("subagent-cancel", "--reason", "fixture")
        cp = Checkpoint(self.root)
        cp.state.update(phase="opening", pending_page={"keyword":"orphaned fixture search"})
        cp.state["cross_page"]["keywords"] = ["orphaned fixture search"]
        cp.save()
        self.step("resume")
        self.assertNotIn("pending_page", self.state)
        self.assertEqual("subagent-dispatch", self.step("status")["next"])
        self.assertTrue(all("query=" not in t["url"] for t in self.bridge.tabs.values()))

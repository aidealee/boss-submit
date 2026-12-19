"""Drive the same persisted serial steps as an agent, with synthetic Chrome pages."""
import unittest
import test_round_workflow as fixture

import tiers
from ledger import Ledger
from round_plan import validate_round_plan
from storage import write_json
from test_round_workflow import FIRST, LATER, QUERY


class ConditionalDiscovery(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state
    contacts = fixture.RoundWorkflow.contacts
    send = fixture.RoundWorkflow.send

    def start(self, policy, first, later=(), goal=3, tier_order=None):
        self.site.pages = {QUERY: list(first), "second": list(later)}
        self.site.more_pages.add(QUERY)
        self.plan["cross_page_priority"] = {
            "tiers": tier_order or [FIRST, LATER], "keywords": [QUERY, "second"],
            "include_recommendation": False, **policy}
        write_json(self.criteria, self.plan)
        self.step("init", "--round-plan", str(self.criteria), "--additional", str(goal))
        self.step("next-batch")
        self.step("build-queue")

    def review(self, key, tier=LATER):
        self.assertEqual(key, self.step("read")["job"]["jobId"])
        proposal = self.root / "decision-fixture.json"
        write_json(proposal, {**fixture.RoundWorkflow.approval(key), "tier": tier})
        self.step("write-decision", "--decision-file", str(proposal))
        return self.step("decide")

    def test_mid_window_switch_keeps_unreviewed_tail_and_does_not_reopen_exhausted_terms(self):
        self.start({"switch_after_no_new_top": 2}, ["a", "b", "cross", "tail"], ["cross"])
        self.review("a")
        self.review("b")
        saved = self.state["cross_page"]
        self.assertEqual("tier_next_page", self.state["phase"])
        self.assertNotIn(QUERY, saved["finished_pages"])
        self.assertEqual(3, saved["parked_sources"][QUERY]["progress"]["next_index"])
        self.step("resume")
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.review("cross", FIRST)
        self.step("next-batch")
        self.assertEqual("tier_discovery", self.state["phase"])
        self.assertIn(QUERY, self.state["cross_page"]["deferred_keywords"])
        with self.assertRaises(ValueError):
            self.step("seal-discovery")
        self.step("revisit-source", "--keyword", QUERY, "--reason", "Fresh evidence supports checking the remaining jobs.")
        self.review("tail")
        self.assertEqual(["a", "b", "cross", "tail"], [key for op, key, _ in self.site.events if op == "read"])
        self.assertEqual([], self.contacts())

    def test_percent_rounds_up_releases_approved_jobs_and_saves_actual_pending_range(self):
        self.start({"start_delivery_when": {"top_ready_percent": 34, "fill_tiers": [LATER]}},
                   ["lower", "one", "two", "not-read"])
        self.review("lower")
        self.review("one", FIRST)
        self.assertEqual([], self.contacts())
        self.assertFalse(self.state["cross_page"].get("early_delivery"))
        self.review("two", FIRST)
        self.step("resume")
        plan = self.step("status")["cross_page_priority"]
        self.assertEqual([], plan["finished_pages"])
        self.assertEqual(["not-read"], plan["unfinished_sources"][0]["pending_job_ids"])
        for key in ("one", "two", "lower"):
            self.send(key)
        self.assertEqual(3, self.step("status")["round_confirmed"])
        self.assertNotIn("not-read", [key for op, key, _ in self.site.events if op == "read"])
        self.assertEqual(["one", "two", "lower"], [item[0] for item in self.contacts()])

    def test_unused_places_can_be_filled_on_later_source_without_meeting_original_threshold_again(self):
        self.start({"start_delivery_when": {"top_ready_count": 2, "fill_tiers": [LATER]}},
                   ["one", "two", "untouched"], ["third", "fourth", "saved"], goal=4)
        self.review("one", FIRST)
        self.review("two", FIRST)
        self.send("one")
        self.send("two")
        self.assertEqual("tier_next_page", self.state["phase"])
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.review("third")
        self.assertEqual("review", self.state["jd_batch_stage"])
        self.review("fourth")
        self.send("third")
        self.send("fourth")
        self.assertEqual(4, self.step("status")["round_confirmed"])
        self.assertEqual(2, self.state["cross_page"]["delivery_waves"])

    def test_uncertain_receipt_blocks_lower_even_after_early_release(self):
        self.start({"start_delivery_when": {"top_ready_count": 1, "fill_tiers": [LATER]}}, ["low", "high", "tail"])
        self.review("low")
        self.review("high", FIRST)
        self.site.weak_receipts.add("high")
        self.send("high")
        self.assertEqual("tier_hold", self.state["phase"])
        self.step("resume")
        self.assertEqual(["high"], [item[0] for item in self.contacts()])
        self.step("reconcile", "--job-id", "high", "--outcome", "success", "--reason", "Observed synthetic receipt.")
        self.send("low")
        self.assertEqual(["high", "low"], [item[0] for item in self.contacts()])

    def test_earlier_uncleared_intermediate_tier_prevents_empty_repeated_release(self):
        self.start({"start_delivery_when": {"top_ready_count": 1, "fill_tiers": [LATER]}},
                   ["middle", "high", "tail"], ["lower", "next"], goal=2, tier_order=[FIRST, "middle tier", LATER])
        self.review("middle", "middle tier")
        self.review("high", FIRST)
        self.send("high")
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.review("lower")
        self.assertEqual(("review", 1), (self.state["jd_batch_stage"], self.state["cross_page"]["delivery_waves"]))
        self.assertEqual("next", self.step("read")["job"]["jobId"])
        self.assertEqual(["high"], [item[0] for item in self.contacts()])

    def test_custom_conditions_need_explicit_authorization_and_observable_progress(self):
        self.start({"switch_when": "fixture scope reviewed", "start_delivery_when":
                   {"condition": "fixture candidate matched", "fill_tiers": [LATER]}}, ["a", "b"], ["next"])
        self.review("a")
        with self.assertRaises(ValueError):
            self.step("start-delivery")
        self.step("evolve", "--reason", "The first synthetic result describes the remaining scope.")
        self.assertEqual("second", self.state["page"]["current_keyword"])
        self.step("start-delivery", "--reason", "The approved fixture evidence meets the stated condition.")
        self.send("a")
        actions = self.state["cross_page"]["condition_events"]
        self.assertEqual(["switch", "deliver"], [event["action"] for event in actions])
        self.assertEqual(1, actions[0]["counts"]["full_jd"])

    def test_incomplete_observation_can_support_custom_switch_but_does_not_advance_numeric_count(self):
        self.start({"switch_when": "switch on an unavailable description"}, ["missing", "a"], ["b"])
        self.site.errors["missing"] = "incomplete_jd"
        self.assertEqual("incomplete", self.step("read")["status"])
        self.step("evolve", "--reason", "The original list contains an unreadable job description.")
        event = self.state["cross_page"]["condition_events"][-1]
        self.assertEqual(({}, 1), (event["counts"], event["incomplete_on_source"]))
        self.assertIn("missing", self.state["cross_page"]["unread"])

    def test_numeric_rule_cannot_be_overridden_by_reason_or_preexisting_contact(self):
        self.start({"start_delivery_when": {"top_ready_count": 2}, "switch_after_no_new_top": 3},
                   ["prior", "fresh", "tail"])
        Ledger(self.root).record("earlier", {"jobId":"prior"}, "success",
                                 receipt={"evidence_kind":"delivery_notice"})
        self.site.previously_contacted.add("prior")
        self.review("prior", FIRST)
        self.review("fresh", FIRST)
        for cmd in ("start-delivery", "evolve"):
            with self.assertRaises(ValueError):
                self.step(cmd, "--reason", "Arbitrary")
        self.assertEqual([], self.contacts())
        self.assertEqual("review", self.state["jd_batch_stage"])

    def test_card_and_full_jd_share_a_distinct_counter_and_can_upgrade_to_top(self):
        for basis in ("screened", "full_jd"):
            plan = {"discovery_policy": {"switch_count_basis": basis}, "tiers": [FIRST, LATER]}
            state = {"cross_page": plan, "page": {"current_keyword": QUERY}}
            tiers.note_screened(state, "reopened", card=True)
            tiers.note_screened(state, "second", card=False)
            self.assertEqual(2 if basis == "screened" else 1, plan["condition_counts"][QUERY]["no_new_top"])
            tiers.note_screened(state, "reopened", new_top=True)
            tiers.note_screened(state, "second")
            self.assertEqual({"full_jd": 2, "card": 1, "no_new_top": 0}, plan["condition_counts"][QUERY])

    def test_validates_thresholds_and_fallback_order(self):
        base = {"tiers": [FIRST, "intermediate", LATER], "keywords": [QUERY]}
        def validate(**more):
            return validate_round_plan({"cross_page_priority": dict(base, **more)})
        validate(start_delivery_when={"top_ready_count": 1, "fill_tiers": [LATER]})
        for extra in ({"switch_after_no_new_top": True}, {"switch_after_no_new_top": 0},
                      {"switch_count_basis": "full_jd"}, {"switch_when": "a", "switch_after_no_new_top": 1},
                      {"start_delivery_when": {"top_ready_percent": 101}},
                      {"start_delivery_when": {"top_ready_percent": 30, "top_ready_count": 1}},
                      {"start_delivery_when": {"top_ready_count": 1, "fill_tiers": [LATER, "intermediate"]}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate(**extra)

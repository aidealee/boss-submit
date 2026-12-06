"""Follow-up instructions revise the current round without clearing contacts or safety gates."""
import unittest

import test_native_subagents as native
import test_parallel_discovery as fixture
import test_round_workflow as serial
from ledger import Ledger
import tiers
from storage import write_json
from test_round_workflow import FIRST, LATER


class RoundRevision(unittest.TestCase):
    setUp = fixture.ParallelDiscovery.setUp
    step = fixture.ParallelDiscovery.step
    state = fixture.ParallelDiscovery.state
    start = fixture.ParallelDiscovery.start
    worker = native.NativeSubagents.worker

    def patch_round(self, revision=0, round_id=None, **patch):
        path = self.root / "revision.json"
        write_json(path, {"round_id": round_id or self.state["round_id"], "base_revision": revision, **patch})
        return self.step("revise-round", "--revision-file", str(path))

    def review_sources(self, *, reject=None, expected_criteria=None):
        reviewed = set()
        for _ in range(32):
            state = self.state
            if state["phase"] == "parallel_discovery":
                self.step("parallel-discover")
            elif state["phase"] == "judgment":
                key = state["current_jd"]["jobId"]
                if expected_criteria:
                    self.assertEqual(expected_criteria, state["round_plan"]["review_criteria"])
                proposal = serial.RoundWorkflow.approval(key)
                proposal["tier"] = FIRST if key in {"high", "shared"} else LATER
                proposal["priority"] = 1 if key == "high" else 2
                if key == reject:
                    proposal.update(decision="REJECT", reason="Excluded by the current fixture round.")
                    proposal["sub"]["direction"]["verdict"] = "REJECT"
                dest = self.root / "proposal.json"
                write_json(dest, proposal)
                self.step("write-decision", "--decision-file", str(dest))
                self.step("decide")
                reviewed.add(key)
            elif state["phase"] in {"opening", "halted"} and state.get("stop_reason") != "target_reached":
                self.step("resume")
            elif state["phase"] == "confirm":
                self.step("confirm")
            else:
                return reviewed
        self.fail("Revised discovery did not reach a delivery or terminal stage")

    def contact_next(self, key):
        self.assertEqual(key, self.step("read")["job"]["jobId"])
        return self.step("decide")

    def test_switch_from_search_to_recommendation_only_and_resize_persistent_workers(self):
        self.start()
        self.step("parallel-discover")
        old = self.state
        old_ids = set().union(*(lane["seen_ids"] for lane in old["parallel"]["lanes"].values()))
        self.assertTrue(old_ids)
        self.patch_round(plan={"subagent_count": 3, "page_filters": {"recommend": [
            {"group": "Fixture facet", "value": "Fixture value"}]},
            "cross_page_priority": {"recommendation_only": True}})
        first = self.state
        self.assertEqual([], first["cross_page"]["keywords"])
        self.assertEqual(3, first["cross_page"]["recommendation_pages"])
        for action in ("add-keyword", "navigate-search"):
            with self.assertRaisesRegex(ValueError, "只刷推荐页"):
                self.step(action, "--keyword", "fixture term")
        self.patch_round(revision=1, plan={"subagent_count": 2})
        resumed = self.state
        self.assertEqual(2, resumed["cross_page"]["recommendation_pages"])
        self.assertEqual(old_ids, set(resumed["round_discovered_ids"]))
        tiers.count_new_discoveries(resumed, old_ids | {"new-from-recommendations"})
        self.assertEqual(old["total_new_all"] + 1, resumed["total_new_all"])
        self.assertEqual(first["round_id"], resumed["round_id"])
        self.assertEqual([], self.bridge.contacts)

    def test_profile_revision_merges_with_confirmed_task_snapshot_and_leaves_personal_file_alone(self):
        personal = self.root / "user_profile.json"
        write_json(personal, {"location_mode": "any", "role_summary": "Initial scope", "prefer": ["Existing interest"]})
        self.start(goal=2)
        write_json(personal, {"location_mode": "any", "role_summary": "Separate task", "prefer": ["Unrelated"]})
        independent_data = personal.read_bytes()

        self.patch_round(profile={"role_summary": "Revised scope"})
        effective = self.step("rules")["profile"]
        self.assertEqual("Revised scope", effective["role_summary"])
        self.assertEqual(["Existing interest"], effective["prefer"])
        self.assertEqual("any", effective["location_mode"])
        self.assertEqual(independent_data, personal.read_bytes())
        self.assertEqual([], self.bridge.contacts)

    def test_goal_only_keeps_decision_replay_and_requires_current_round_revision(self):
        self.start(goal=2)
        self.review_sources()
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        old = self.state
        self.patch_round(round_target=3)
        self.assertEqual(3, self.state["round_target"])
        self.assertEqual(old["round_id"], self.state["round_id"])
        self.assertEqual(old["jd_reviews"], self.state["jd_reviews"])
        self.assertEqual(old["decision"], self.state["decision"])
        self.patch_round(round_target=3)
        with self.assertRaises(ValueError):
            self.patch_round(revision=0, round_target=1)
        with self.assertRaises(ValueError):
            self.patch_round(revision=1, round_id="another-fixture-round", round_target=1)
        self.step("decide")
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.assertEqual(2, self.step("status")["remaining"])

    def test_successive_updates_preserve_unmentioned_rules_and_ignore_superseded_replays(self):
        self.start(goal=2)
        personal_profile = self.root / "user_profile.json"
        original_bytes = personal_profile.read_bytes()
        previous = self.state["round_plan"]
        first = {"plan": {"review_criteria": "Earlier synthetic direction.",
                          "immediate_categories": {"Synthetic group": "Use the documented duties."}},
                 "profile": {"min_salary_k": 13}, "round_target": 3}
        self.patch_round(**first)
        second = {"plan": {"review_criteria": "Latest synthetic direction."}}
        self.patch_round(revision=1, **second)

        def assert_latest():
            plan = self.state["round_plan"]
            self.assertEqual(second["plan"]["review_criteria"], plan["review_criteria"])
            self.assertEqual(first["plan"]["immediate_categories"], plan["immediate_categories"])
            self.assertEqual(previous["page_filters"], plan["page_filters"])
            self.assertEqual(3, self.state["round_target"])
            self.assertEqual(13, self.state["effective_profile"]["min_salary_k"])
            self.assertEqual(original_bytes, personal_profile.read_bytes())

        assert_latest()
        try:
            self.patch_round(revision=0, **first)
        except ValueError:
            pass  # A superseded identical operation may be acknowledged or rejected.
        assert_latest()
        with self.assertRaises(ValueError):
            self.patch_round(revision=0, round_target=9)
        assert_latest()

    def test_new_criteria_recheck_pending_and_prior_reject_without_repeating_success(self):
        self.start(goal=3)
        self.review_sources(reject="low")
        self.contact_next("high")
        self.assertEqual("shared", self.step("read")["job"]["jobId"])
        before = self.state
        log = Ledger(self.root)
        self.assertEqual(1, log.confirmed_round_success(before["round_id"]))
        revised = "Use the later group first. Include the formerly excluded fixture role."
        self.patch_round(plan={"review_criteria": revised, "cross_page_priority": {"tiers": [LATER, FIRST]}},
                         round_target=2)
        updated = self.state
        self.assertEqual(before["round_id"], updated["round_id"])
        self.assertEqual(before["round_plan"]["page_filters"], updated["round_plan"]["page_filters"])
        self.assertEqual(before["round_plan"]["cross_page_priority"]["keywords"],
                         updated["round_plan"]["cross_page_priority"]["keywords"])
        self.assertNotEqual("decide", updated["phase"])
        self.assertEqual(1, self.step("status")["remaining"])
        reviewed = self.review_sources(expected_criteria=revised)
        self.assertIn("low", reviewed)
        self.assertIn("shared", reviewed)
        self.contact_next("low")
        self.assertEqual(["high", "low"], [key for _, key in self.bridge.contacts])
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual(2, log.confirmed_round_success(before["round_id"]))

    def test_unresolved_receipt_remains_a_hold_on_revision(self):
        self.start(goal=1)
        self.review_sources()
        self.bridge.unconfirmed.add("high")
        self.contact_next("high")
        state = self.state
        log = Ledger(self.root)
        pending = log.pending_round_contacts(state["round_id"])
        self.assertTrue(pending)
        result = self.patch_round(round_target=3, plan={"review_criteria": "Changed."})
        self.assertIn("reconcile", result["next"])
        self.assertTrue(self.state["pending_revision"])
        self.assertEqual(state["round_target"], self.state["round_target"])
        self.assertEqual(pending, log.pending_round_contacts(state["round_id"]))
        self.assertEqual(0, log.confirmed_round_success(state["round_id"]))
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.patch_round(revision=1, plan={"review_criteria": "Latest during receipt hold."})
        self.assertEqual(2, self.step("status")["latest_requirement_revision"])
        self.assertEqual(state["round_target"], self.state["round_target"])
        self.assertEqual(pending, log.pending_round_contacts(state["round_id"]))
        blocked = self.step("decide")
        self.assertIn("reconcile", blocked["next"])
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.step("reconcile", "--job-id", "high", "--operation-id", pending[0]["operation_id"],
                  "--outcome", "success", "--reason", "Synthetic receipt checked separately in the fixture")
        self.assertEqual(1, log.confirmed_round_success(state["round_id"]))
        self.assertFalse(log.pending_round_contacts(state["round_id"]))
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.step("resume")
        self.assertFalse(self.state.get("pending_revision"))
        self.assertEqual("Latest during receipt hold.", self.state["round_plan"]["review_criteria"])
        self.assertEqual(2, self.step("status")["remaining"])

    def assert_security_hold(self, code):
        self.start(goal=2)
        self.bridge.failures["high"] = code
        result = self.step("parallel-discover")
        self.assertEqual(code, result["code"])
        old = self.state
        self.patch_round(round_target=1)
        self.assertEqual("halted", self.state["phase"])
        self.assertTrue(self.state["pending_revision"])
        self.assertEqual(old["stop_reason"], self.state["stop_reason"])
        self.assertEqual(old["parallel"]["safety_incidents"], self.state["parallel"]["safety_incidents"])
        self.assertEqual(old["round_target"], self.state["round_target"])
        self.assertEqual([], self.bridge.contacts)

    def test_account_mismatch_survives_latest_instructions(self):
        self.assert_security_hold("account_mismatch")

    def test_platform_risk_control_survives_latest_instructions(self):
        self.assert_security_hold("risk_control")

    def test_reduced_goal_stops_with_already_confirmed_count_and_no_second_click(self):
        self.start(goal=3)
        self.review_sources()
        self.contact_next("high")
        self.assertEqual(2, self.step("status")["remaining"])
        original_id = self.state["round_id"]
        self.patch_round(round_target=1)
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual(1, Ledger(self.root).confirmed_round_success(original_id))
        self.step("resume")
        self.assertIn(self.state["phase"], {"halted", "finished", "tier_done"})
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])

    def test_zero_goal_stops_further_contacts_and_preserves_existing_success(self):
        self.start(goal=3)
        self.review_sources()
        self.contact_next("high")
        self.patch_round(round_target=0)
        progress = self.step("status")
        self.assertEqual(0, progress["round_target"])
        self.assertEqual(0, progress["remaining"])
        self.assertEqual(1, progress["round_confirmed"])
        self.assertEqual("target_reached", self.state["stop_reason"])
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])

    def test_increased_goal_after_target_stop_continues_with_a_different_job(self):
        self.start(goal=1)
        self.review_sources()
        self.contact_next("high")
        self.assertEqual("target_reached", self.state["stop_reason"])
        self.step("finish")
        existing = self.state["jd_reviews"]
        self.patch_round(round_target=2)
        self.assertEqual(existing, self.state["jd_reviews"])
        self.assertEqual(1, self.step("status")["remaining"])
        self.contact_next("shared")
        self.assertEqual(["high", "shared"], [key for _, key in self.bridge.contacts])
        self.assertEqual(0, self.step("status")["remaining"])

    def test_native_wave_is_withdrawn_before_revised_instructions_can_run(self):
        native.NativeSubagents.start(self)
        wave = self.step("subagent-dispatch")
        ticket = wave["tickets"][0]
        observation = self.worker(ticket, "read")
        self.assertEqual("review", observation["status"])
        old_decision = serial.RoundWorkflow.approval(observation["job"]["jobId"])
        revised = "Recheck the new fixture criteria under an independent new assignment."
        result = self.patch_round(plan={"review_criteria": revised})
        self.assertIn("subagent-cancel", result["next"])
        self.assertTrue(self.state["pending_revision"])
        with self.assertRaises(ValueError):
            self.worker(ticket, "submit", decision=old_decision)
        self.step("subagent-cancel", "--reason", "Superseded by the follow-up instruction.")
        with self.assertRaises(ValueError):
            self.worker(ticket, "submit", decision=old_decision)
        self.step("resume")
        if self.state["phase"] == "confirm":
            self.step("confirm")
        new = self.step("subagent-dispatch")
        self.assertNotEqual(wave["wave_id"], new["wave_id"])
        job = self.worker(new["tickets"][0], "read")
        self.assertEqual(revised, job["review_criteria"])
        self.assertEqual([], self.bridge.contacts)

    def test_superseded_criteria_during_a_hold_reuse_the_unchanged_reviews(self):
        self.start(goal=2)
        self.review_sources()
        self.bridge.unconfirmed.add("high")
        self.contact_next("high")
        old = self.state
        self.patch_round(plan={"review_criteria": "Transient synthetic requirement."})
        self.patch_round(revision=1, plan={"review_criteria": old["round_plan"].get("review_criteria")})
        pending = self.state["pending_revision"]
        self.assertFalse(pending["rediscover"])
        self.assertEqual(old["jd_reviews"], self.state["jd_reviews"])
        self.assertEqual("reconcile", self.step("status")["pending_revision"]["next"])

    def test_goal_change_during_native_wave_keeps_previously_joined_reviews(self):
        native.NativeSubagents.start(self)
        first = self.step("subagent-dispatch")
        joined = [native.NativeSubagents.review(self, t) for t in first["tickets"]]
        native.NativeSubagents.join(self, first, joined)
        previous = self.state["jd_reviews"]
        self.assertTrue(previous)
        active = self.step("subagent-dispatch")
        self.assertIn("subagent-cancel", self.patch_round(round_target=4)["next"])
        self.step("subagent-cancel", "--reason", "Updated goal during the active fixture wave.")
        self.step("resume")
        self.assertEqual(4, self.state["round_target"])
        self.assertEqual(previous, self.state["jd_reviews"])
        with self.assertRaises(ValueError):
            self.worker(active["tickets"][0], "read")
        following = self.step("subagent-dispatch")
        self.assertNotEqual(active["wave_id"], following["wave_id"])
        self.assertEqual([], self.bridge.contacts)


class LegacyDailyRevision(unittest.TestCase):
    setUp = serial.RoundWorkflow.setUp
    state = serial.RoundWorkflow.state
    step = serial.RoundWorkflow.step
    review = serial.RoundWorkflow.review
    review_card = serial.RoundWorkflow.review_card
    approval = staticmethod(serial.RoundWorkflow.approval)
    contacts = serial.RoundWorkflow.contacts
    patch_round = RoundRevision.patch_round

    def test_cumulative_goal_only_keeps_the_active_approval(self):
        self.step("init")
        self.step("confirm")
        self.review(["early-card", "spare-card"])
        job_id = self.step("read")["job"]["jobId"]
        old = self.state
        self.patch_round(round_id=old["session_id"], profile={"daily_target": old["daily_target"] + 1})
        updated = self.state
        self.assertEqual(old["phase"], updated["phase"])
        self.assertEqual(old["daily_target"] + 1, updated["daily_target"])
        self.assertEqual(old["jd_reviews"], updated["jd_reviews"])
        self.assertEqual(old["decision"], updated["decision"])
        self.assertEqual(job_id, updated["current_jd"]["jobId"])
        self.assertEqual([], self.contacts())

    def test_serial_daily_round_counts_its_prior_receipt_when_adopting_a_round_target(self):
        self.step("init")
        self.step("confirm")
        session = self.state["session_id"]
        self.assertFalse(self.state.get("round_id"))
        self.review(["early-card", "spare-card"])
        original = self.step("read")["job"]["jobId"]
        self.step("decide")
        self.assertEqual([original], [key for key, _ in self.contacts()])
        self.patch_round(round_id=session, round_target=2)
        self.assertEqual(1, self.step("status")["remaining"])
        self.assertEqual(session, self.state["round_id"])
        next_job = self.step("read")["job"]["jobId"]
        self.assertNotEqual(original, next_job)
        self.step("decide")
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual([original, next_job], [key for key, _ in self.contacts()])

class CombinedSafetyStops(unittest.TestCase):
    def test_daily_cap_takes_priority_over_a_second_independent_stop(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from round_revision import _ack, _hard_stop
        from storage import now

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            date = now().date().isoformat()
            marker = root / "batch_delivery_stop.json"
            write_json(marker, {"code": "account_mismatch", "at": date})
            flow = SimpleNamespace(root=root, s={"phase": "halted", "date": date,
                "stop_reason": "risk_control", "stop_manual": True,
                "parallel": {"safety_incidents": [{"code": "daily_limit", "keyword": "sample"}]}})
            self.assertEqual("daily_limit", _hard_stop(flow)["code"])
            _ack(flow)
            self.assertTrue(marker.exists())
            self.assertEqual("risk_control", flow.s["stop_reason"])
            self.assertEqual("daily_limit", flow.s["parallel"]["safety_incidents"][0]["code"])

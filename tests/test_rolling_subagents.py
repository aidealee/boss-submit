"""Registered workers keep independent leases while the parent alone selects delivery."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from browser import Browser, BrowserError
from scripts.serial_loop import parser, serve_pump
from storage import exclusive, file_stamp, write_json
from subagent_worker import mailbox, revoke
import test_dot_inbox as fixture
from test_round_workflow import DUTIES, FIRST, LATER
import test_round_workflow as serial_fixture


class RollingSubagents(unittest.TestCase):
    setUp = fixture.DotInbox.setUp
    step = fixture.DotInbox.step
    state = fixture.DotInbox.state
    worker = fixture.DotInbox.worker
    review = fixture.DotInbox.review
    register = fixture.DotInbox.register

    def start(self, immediate=None, *, goal=1, **policy):
        plan = {"subagent_count": 2, "review_criteria": "Read the example duties.",
                "cross_page_priority": {"tiers": [FIRST, LATER], "keywords": list(self.bridge.pages),
                                        "include_recommendation": False, "source_strategy": "adaptive", **policy}}
        if immediate:
            plan["immediate_categories"] = immediate
        path = self.root / "criteria.json"
        write_json(path, plan)
        self.step("init", "--round-plan", str(path), "--additional", str(goal))
        self.step("confirm")
        group = self.step("subagent-dispatch")
        self.wave = group["wave_id"]
        self.register(group, ["fixture-child-1", "fixture-child-2"])
        return group["tickets"]

    def pump(self, *args):
        return self.step("subagent-pump", "--wave-id", self.wave, *args)

    def test_cancel_interrupted_after_fencing_completed_tickets_cannot_renew(self):
        tickets = self.start()
        for ticket in tickets:
            self.review(ticket)

        def interrupt(handles, **options):
            self.assertTrue(revoke(handles, **options))
            raise OSError("interrupted before cancellation checkpoint")

        with patch("subagent_worker.revoke", side_effect=interrupt), self.assertRaises(OSError):
            self.step("subagent-cancel", "--reason", "Stop the active wave")
        before = self.state
        self.assertEqual("subagent-cancel", self.step("resume")["next"])
        self.assertEqual("subagent-cancel", self.pump()["next"])
        self.assertEqual(before["subagent_wave"], self.state["subagent_wave"])
        self.assertEqual(before["parallel"], self.state["parallel"])
        self.step("subagent-cancel", "--reason", "Finish withdrawing the fenced work")
        self.assertNotIn("subagent_wave", self.state)
        self.assertFalse(self.bridge.contacts)

    def test_interrupted_join_keeps_published_reviews_for_the_original_join(self):
        tickets = self.start()
        for ticket in tickets:
            self.review(ticket)
        manifest = self.step("subagent-inbox", "--wave-id", self.wave)["join_manifest"]
        path = self.root / "attested.json"
        write_json(path, manifest)
        self.assertTrue(revoke(tickets))
        self.assertEqual("subagent-join", self.pump()["next"])
        self.step("subagent-join", "--agents-file", str(path))
        self.assertNotIn("subagent_wave", self.state)
        self.assertTrue(self.state["parallel"]["last_agent_tickets"])
        self.assertFalse(self.bridge.contacts)

    def test_fast_slot_renews_without_slow_slot_or_double_importing_old_work(self):
        self.bridge.pages["alpha"] = ["one", "two", "three"]
        fast, slow = self.start()
        self.review(fast)
        self.assertEqual([1], self.pump()["renewed_slots"])
        next_fast, same_slow = self.state["subagent_wave"]["tickets"]
        self.assertEqual(slow, same_slow)
        self.assertEqual({"one"}, set(self.state["jd_reviews"]))
        self.assertEqual(next_fast["ticket"], mailbox(fast["ticket"], fast["lease"], "next",
                         agent_id="fixture-child-1")["ticket"])
        with self.assertRaises(ValueError):
            self.worker(fast, "read")
        self.assertEqual([], self.pump()["results"])
        self.review(next_fast)
        self.assertEqual([1], self.pump()["renewed_slots"])
        self.assertEqual({"one", "two"}, set(self.state["jd_reviews"]))
        self.assertFalse(self.bridge.contacts)

    def test_live_inflight_identity_conflict_blocks_numeric_threshold(self):
        self.bridge.pages = {"alpha": ["high"], "beta": ["high"]}
        self.bridge.employers["beta", "high"] = "Another fixture"
        fast, slow = self.start(start_delivery_when={"top_ready_count": 1})
        self.review(fast)
        hold = self.pump()
        self.assertEqual("delivery_check", hold["draining"])
        self.assertEqual([2], hold["waiting_for_slots"])
        with self.assertRaises(ValueError):
            self.step("decide")
        self.review(slow)
        final = self.pump()
        self.assertTrue(final["drained"])
        self.assertIn("high", self.state["cross_page"]["conflicts"])
        self.assertNotEqual("delivery", self.state["jd_batch_stage"])
        self.assertFalse(self.bridge.contacts)

    def test_prompt_condition_returns_control_and_manual_drain_preserves_pending_jobs(self):
        fast, slow = self.start(switch_when="Use the fixture observation.")
        self.review(fast)
        first = self.pump()
        self.assertTrue(first["control_point"])
        self.assertEqual([], first["renewed_slots"])
        self.assertEqual([2], self.pump("--drain")["waiting_for_slots"])
        self.review(slow)
        self.assertTrue(self.pump()["drained"])
        self.step("evolve", "--keyword", fast["keyword"], "--reason", "Observed fixture condition")
        self.assertIn(fast["keyword"], self.state["cross_page"]["deferred_keywords"])
        self.assertEqual({"high", "low"}, set(self.state["jd_reviews"]))
        self.assertNotIn(fast["keyword"], self.state["cross_page"]["finished_pages"])
        self.assertFalse(self.bridge.contacts)

    def test_group_incident_fences_other_generation(self):
        fast, slow = self.start()
        self.review(fast)
        self.pump()
        newer = self.state["subagent_wave"]["tickets"][0]
        self.bridge.failures["high"] = "risk_control"
        self.assertEqual("incident", self.worker(slow, "read")["status"])
        self.assertEqual("platform_stop", self.pump()["draining"])
        with patch.object(Browser, "_request", side_effect=AssertionError("A stop is shared across renewals")):
            self.assertEqual("stopped", self.worker(newer, "read")["observation"])
        self.assertEqual("risk_control", self.pump()["code"])
        self.assertFalse(self.bridge.contacts)

    def test_immediate_approval_drains_inflight_before_exposing_single_reviewed_candidate(self):
        fast, slow = self.start(immediate={"Fixture category": DUTIES})
        key = self.worker(fast, "read")["job"]["jobId"]
        proposal = dict(serial_fixture.RoundWorkflow.approval(key), tier=LATER,
                        immediate_match={"category": "Fixture category", "evidence": [DUTIES]})
        self.worker(fast, "submit", decision=proposal)
        self.assertEqual("delivery_check", self.pump()["draining"])
        self.review(slow)
        self.assertTrue(self.pump()["drained"])
        self.assertEqual("immediate", self.state["jd_batch_stage"])
        self.assertEqual(key, self.state["queue"][0]["jobId"])
        self.assertFalse(self.bridge.contacts)

    def test_ended_round_revokes_renewed_ticket_without_replaying_a_contact(self):
        fast, _ = self.start()
        self.review(fast)
        self.pump()
        renewed = self.state["subagent_wave"]["tickets"][0]
        self.step("end-round", "--reason", "Fixture ended")
        with self.assertRaises(ValueError):
            self.worker(renewed, "read")
        self.assertFalse(self.bridge.contacts)

    def test_local_stale_tab_preserves_slow_lease_and_returns_recheck_reason(self):
        fast, slow = self.start()
        with patch("subagent_worker.advance_lane", side_effect=BrowserError("stale_page", "Fixture tab lost")):
            self.assertEqual("incident", self.worker(fast, "read")["status"])
        result = self.pump()
        self.assertEqual("stale_page", result["results"][0]["code"])
        self.assertEqual("Fixture tab lost", result["results"][0]["reason"])
        self.assertEqual(slow, self.state["subagent_wave"]["tickets"][1])
        self.assertFalse(self.state["parallel"].get("safety_source"))
        self.assertFalse(self.bridge.contacts)

    def test_serving_wait_releases_round_lock_and_runs_startup_check(self):
        fast, slow = self.start()
        args = parser().parse_args(["--work-dir", str(self.root), "--step", "subagent-pump",
                                    "--wave-id", self.wave, "--wait-seconds", "3", "--drain"])
        entered, released = Event(), Event()
        stamp_calls = 0

        def watch(path):
            nonlocal stamp_calls
            stamp_calls += 1
            if stamp_calls == 3:  # The first stat after leaving the coordinator lock.
                entered.set()
                self.assertTrue(released.wait(timeout=4))
            return file_stamp(path)

        with (patch("scripts.serial_loop.file_stamp", side_effect=watch),
              patch("scripts.serial_loop.check_startup") as check,
              ThreadPoolExecutor(1) as service):
            running = service.submit(serve_pump, self.root, args)
            try:
                self.assertTrue(entered.wait(timeout=3))
                with exclusive(self.root, step="inspect-idle"):
                    self.review(fast)
                    self.review(slow)
            finally:
                released.set()
            _, reply = running.result(timeout=4)
        self.assertTrue(reply["drained"])
        check.assert_called_once_with(self.root)
        self.assertFalse(self.bridge.contacts)

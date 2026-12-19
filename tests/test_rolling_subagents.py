"""Registered workers keep independent leases while the parent alone selects delivery."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from browser import Browser, BrowserError
from scripts.serial_loop import parser, serve_pump
from storage import Checkpoint, exclusive, file_stamp, read_json, write_json
from subagent_worker import _digest, create_ticket, mailbox, revoke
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

    def start(self, immediate=None, *, goal=1, slots=2, **policy):
        plan = {"subagent_count": slots, "review_criteria": "Read the example duties.",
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
        self.register(group, [f"fixture-child-{i}" for i in range(1, slots + 1)])
        return group["tickets"]

    def pump(self, *args):
        return self.step("subagent-pump", "--wave-id", self.wave, *args)

    def start_recheck(self, peer_job="next-two"):
        self.bridge.pages = {"alpha": ["one", "next-one"], "beta": ["two", peer_job]}
        initial = self.start(goal=5)
        for ticket in initial:
            self.review(ticket)
        self.pump("--drain")
        self.step("recheck-job", "--job-id", "one", "--reason", "Clarified duties")
        group = self.step("subagent-dispatch")
        self.wave = group["wave_id"]
        ticket, = group["tickets"]
        return ticket

    def test_recheck_waits_for_only_the_named_job_then_releases_the_discovery_queue(self):
        ticket = self.start_recheck()
        self.assertEqual("one", ticket["recheck_job_id"])
        before = self.state["parallel"]["lanes"]
        self.assertEqual([], self.pump()["renewed_slots"])
        self.assertEqual([ticket], self.step("resume")["tickets"])
        self.assertEqual([ticket], self.pump()["tickets"])
        self.assertEqual(before, self.state["parallel"]["lanes"])
        self.review(ticket)
        self.assertTrue(self.pump()["drained"])
        self.assertNotIn("retry", self.state["cross_page"])
        self.assertEqual("approved", self.state["jd_reviews"]["one"]["status"])
        self.assertEqual(before["alpha"]["pending"], self.state["parallel"]["lanes"]["alpha"]["pending"])
        next_wave = self.step("subagent-dispatch")
        self.assertCountEqual(["alpha", "beta"], [t["keyword"] for t in next_wave["tickets"]])
        self.assertFalse(self.bridge.contacts)

    def legacy_mixed_recheck(self, peer_job="next-two"):
        self.start_recheck(peer_job)
        cp = Checkpoint(self.root)
        wave = cp.state["subagent_wave"]
        wave.pop("draining")
        target, = wave["tickets"]
        other = create_ticket(SimpleNamespace(root=self.root, cp=cp, s=cp.state, args=SimpleNamespace(daemon_url=None)),
                              wave=self.wave, slot=2, lane=cp.state["parallel"]["lanes"]["beta"],
                              renewal=True, agent_id="fixture-child-2")
        wave["tickets"].append(other)
        # Rebuild the 2.4.0 contract, where the original one-job cursor is the scope evidence.
        for ticket in wave["tickets"]:
            path = Path(ticket["ticket"])
            request = read_json(path)
            request["handle"].pop("recheck_job_id")
            ticket.pop("recheck_job_id")
            write_json(path, request)
            ticket["assignment_sha256"] = _digest(request)
        cp.save()
        return target, other

    def test_legacy_recheck_wave_imports_discovery_from_its_own_ticket(self):
        target, other = self.legacy_mixed_recheck()
        self.review(other)
        self.assertEqual([target], self.pump()["tickets"])
        review = self.state["jd_reviews"]["next-two"]["review_source"]
        self.assertEqual(("next-two", "beta", other["tab_id"]),
                         (review["job"]["jobId"], review["keyword"], review["source_tab_id"]))
        self.assertEqual([], self.state["parallel"]["lanes"]["beta"]["pending"])
        self.assertIn("retry", self.state["cross_page"])
        self.review(target)
        self.assertTrue(self.pump()["drained"])
        self.assertNotIn("retry", self.state["cross_page"])
        self.assertEqual("alpha", self.state["jd_reviews"]["one"]["review_source"]["keyword"])
        self.assertFalse(self.bridge.contacts)

    def test_ordinary_peer_with_same_job_id_cannot_complete_a_named_recheck(self):
        target, other = self.legacy_mixed_recheck(peer_job="one")
        original = self.bridge.dom
        def changed(tid, op, args):
            result = original(tid, op, args)
            if tid == other["tab_id"] and op == "detail":
                result["jd_text"] += " Extra fixture duties."
                result["full_text"] = result["jd_text"]
            return result
        with patch.object(self.bridge, "dom", side_effect=changed):
            self.review(other)
        self.pump()
        self.assertFalse(self.state["job_requirements"]["one"].get("completed"))
        self.assertEqual("incomplete", self.state["cross_page"]["candidates"]["one"]["status"])
        self.review(target)
        self.pump()
        self.assertNotIn("retry", self.state["cross_page"])
        self.assertEqual("incomplete", self.state["jd_reviews"]["one"]["status"])
        self.assertEqual({"alpha", "beta"}, {s["keyword"] for s in self.state["cross_page"]["conflicts"]["one"]})
        self.assertFalse(self.bridge.contacts)

    def test_lost_recheck_job_preserves_other_work_and_holds_only_its_approval(self):
        ticket = self.start_recheck()
        self.bridge.pages["alpha"] = ["next-one"]
        dom = self.bridge.dom
        with patch.object(self.bridge, "dom", side_effect=lambda tid, op, args: {} if op == "restore_list" else dom(tid, op, args)):
            self.review(ticket)
        self.assertTrue(self.pump()["drained"])
        state = self.state
        self.assertNotIn("retry", state["cross_page"])
        self.assertEqual("incomplete", state["jd_reviews"]["one"]["status"])
        self.assertNotEqual("parked", state["parallel"]["lanes"]["alpha"]["status"])
        self.assertEqual("ready", state["cross_page"]["candidates"]["two"]["status"])
        self.assertEqual("subagent-dispatch", self.step("resume")["next"])
        self.assertFalse(self.bridge.contacts)

    def test_scoped_result_from_retired_binding_never_replaces_the_discovery_cursor(self):
        ticket = self.start_recheck()
        self.review(ticket)
        cp = Checkpoint(self.root)
        lane = cp.state["parallel"]["lanes"]["alpha"]
        lane.update(status="parked", code="coverage_unverified", reason="Unverified frontier")
        lane["target"]["released"] = True
        before = lane["pending"]
        cp.save()
        self.assertTrue(self.pump()["drained"])
        state = self.state
        self.assertNotIn("retry", state["cross_page"])
        self.assertFalse(state["job_requirements"]["one"].get("completed"))
        self.assertEqual("incomplete", state["jd_reviews"]["one"]["status"])
        self.assertEqual(before, state["parallel"]["lanes"]["alpha"]["pending"])
        self.assertEqual("coverage_unverified", state["parallel"]["lanes"]["alpha"]["code"])
        self.assertFalse(self.bridge.contacts)

    def test_cancel_preserves_signed_platform_incident_after_source_cursor_was_lost(self):
        first, _ = self.start()
        self.bridge.failures[self.bridge.pages[first["keyword"]][0]] = "risk_control"
        self.assertEqual("risk_control", self.worker(first, "read")["code"])
        cp = Checkpoint(self.root)
        del cp.state["parallel"]["lanes"][first["keyword"]]
        cp.save()
        halted = self.step("subagent-cancel", "--reason", "Stop these workers")
        self.assertEqual("risk_control", halted["code"])
        pool = self.state["parallel"]
        self.assertEqual(first["keyword"], pool["safety_source"])
        self.assertEqual(first["tab_id"], pool["lanes"][first["keyword"]]["incident_tab"])
        self.assertFalse(self.bridge.contacts)

    def test_missing_discovery_cursor_and_failed_worker_do_not_discard_peer_review(self):
        first, second = self.start()
        completed = self.review(second)
        cp = Checkpoint(self.root)
        del cp.state["parallel"]["lanes"][first["keyword"]]
        cp.save()
        path = self.root / "returned.json"
        failed = {"slot": first["slot"], "agent_id": "fixture-child-1", "status": "failed", "reason": "Worker ended"}
        write_json(path, {"wave_id": self.wave, "agents": [failed, completed]})
        self.step("subagent-join", "--agents-file", str(path))
        lane = self.state["parallel"]["lanes"][first["keyword"]]
        self.assertEqual(("parked", first["tab_id"]), (lane["status"], lane["target"]["tab_id"]))
        self.assertEqual(second["keyword"], self.state["jd_reviews"]["high"]["review_source"]["keyword"])
        self.assertFalse(self.bridge.contacts)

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

    def test_drain_platform_stop_without_silent_peer_receipt(self):
        reporter, silent = self.start()
        self.bridge.failures["low"] = "risk_control"
        self.assertEqual("risk_control", self.worker(reporter, "read")["code"])
        before = self.state["parallel"]["lanes"][silent["keyword"]]
        self.assertNotIn("tickets", self.step("subagent-dispatch"))
        stopped = self.pump("--drain")
        self.assertEqual("risk_control", stopped.get("code"))
        self.assertNotIn("subagent_wave", self.state)
        self.assertFalse(self.state["parallel"].get("registered_agents"))
        self.assertEqual(before, self.state["parallel"]["lanes"][silent["keyword"]])
        self.assertEqual("halted", mailbox(silent["ticket"], silent["lease"], "identity")["status"])
        with patch.object(Browser, "_request", side_effect=AssertionError("offline status")):
            self.assertEqual("not_checked", self.step("status")["platform_pause"]["current_page_state"])
            self.assertEqual("not_checked", self.step("resume")["platform_pause"]["current_page_state"])
        self.assertFalse(self.bridge.contacts)

    def test_cancel_with_signed_incident_keeps_attested_peer_and_unknown_operation(self):
        from ledger import Ledger
        self.bridge.pages["gamma"] = ["silent-job"]
        reporter, approved, silent = self.start(goal=9, slots=3)
        self.review(approved)
        self.bridge.failures["low"] = "risk_control"
        self.worker(reporter, "read")
        state = self.state
        ledger = Ledger(self.root)
        ledger.record(state["session_id"], {"jobId": "unknown-job"}, "unknown", "APPROVE",
                      operation_id="unknown-op", round_id=state["round_id"])
        pending = ledger.pending_round_contacts(state["round_id"])
        self.assertEqual(["unknown-op"], [row["operation_id"] for row in pending])
        halted = self.step("subagent-cancel", "--reason", "Withdraw the three fixture tickets")
        self.assertEqual(("risk_control", 0), (halted["code"], halted["round_confirmed"]))
        self.assertEqual("approved", self.state["jd_reviews"]["high"]["status"])
        self.assertEqual(pending, ledger.pending_round_contacts(state["round_id"]))
        self.assertNotIn("subagent_wave", self.state)
        self.assertFalse(self.state["parallel"].get("registered_agents"))
        self.assertFalse(self.bridge.contacts)

    def test_busy_incident_drain_resumes_same_fence_after_restart(self):
        reporter, busy = self.start()
        self.bridge.failures["low"] = "risk_control"
        self.worker(reporter, "read")
        with exclusive(Path(busy["ticket"]).parent, step="read"):
            pending = self.pump("--drain")
            self.assertTrue(pending.get("waiting_for_reader_exit"))
            self.assertEqual("subagent-pump", self.step("resume")["next"])
            self.assertNotIn("tickets", self.step("subagent-dispatch"))
            self.assertEqual("halted", mailbox(busy["ticket"], busy["lease"], "identity")["status"])
        self.assertEqual("risk_control", self.pump().get("code"))
        self.assertNotIn("subagent_wave", self.state)
        self.assertFalse(self.bridge.contacts)

    def test_recovery_marks_only_verified_absent_owned_binding_without_losing_pending(self):
        reporter, peer = self.start()
        # Another tab can be closed by its owner outside the coordinator during a pause.
        self.bridge.failures["low"] = "risk_control"
        self.worker(reporter, "read")
        self.step("subagent-cancel", "--reason", "Stop the fixture pool")
        tid, kw = peer["tab_id"], peer["keyword"]
        cp = Checkpoint(self.root)
        lane = cp.state["parallel"]["lanes"][kw]
        # 2.4.7 cancellation could leave a pre-registered but dead roster.
        cp.state["parallel"]["registered_agents"] = {"1": "old-dead-1", "2": "old-dead-2"}
        self.assertEqual(cp.state["round_id"], lane["target"]["created_in_round"])
        lane["pending"] = [{"jobId": "preserve-me"}]
        cp.save()
        self.bridge.tabs.pop(tid)
        self.bridge.owner.pop(tid, None)
        self.bridge.failures.clear()
        self.assertEqual("risk_control", self.step("resume")["code"])
        self.assertFalse(self.state["parallel"]["lanes"][kw]["target"].get("released"))
        self.step("init", "--ack-risk")
        saved = self.state
        self.assertFalse(saved["parallel"].get("registered_agents"))
        self.assertTrue(saved["parallel"]["lanes"][kw]["target"].get("released"))
        self.assertTrue(saved["source_tabs"][str(tid)].get("released"))
        self.assertEqual([{"jobId": "preserve-me"}], saved["parallel"]["lanes"][kw]["pending"])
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

    def test_immediate_category_sends_without_waiting_for_unrelated_lease(self):
        fast, slow = self.start(immediate={"Fixture category": DUTIES}, goal=3)
        key = self.worker(fast, "read")["job"]["jobId"]
        proposal = dict(serial_fixture.RoundWorkflow.approval(key), tier=LATER,
                        immediate_match={"category": "Fixture category", "evidence": [DUTIES]})
        self.worker(fast, "submit", decision=proposal)
        result = self.pump()
        self.assertEqual([slow], result["tickets"])
        self.assertEqual(f"deliver-reviewed --job-id {key}", result["next"])
        self.assertEqual("success", self.step("deliver-reviewed", "--job-id", key)["status"])
        self.assertEqual([(fast["tab_id"], key)], self.bridge.contacts)
        self.review(slow)
        self.pump()
        self.assertEqual("ready", self.state["cross_page"]["candidates"]["high"]["status"])
        self.assertEqual(1, self.step("status")["round_confirmed"])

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

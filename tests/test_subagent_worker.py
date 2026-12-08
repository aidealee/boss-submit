"""Offline, independently leased pages retain scope through decisions, retries and cancellation."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from browser import Browser, BrowserError
from parallel_coordinator import prepare_sources
from scripts.serial_loop import parser
from scripts import review_worker
from storage import exclusive, read_json, write_json
import subagent_worker
from subagent_worker import create_ticket, mailbox, read_result, revoke, run_worker
import test_parallel_discovery as existing
import test_dot_inbox as dot_fixture
import test_round_workflow as review
from workflow import Workflow

WEBBRIDGE_REQUEST = Browser._request


class SubagentWorker(unittest.TestCase):
    def setUp(self):
        self.site = existing.ParallelDiscovery()
        self.site.setUp()
        self.addCleanup(self.site.doCleanups)
        self.site.start()
        self.flow = Workflow(self.site.root, parser().parse_args(["--step", "resume"]))
        self.flow.load_config()
        ready = prepare_sources(self.flow, ["alpha", "beta"])
        self.tickets = [create_ticket(self.flow, wave="fixture", slot=i, lane=self.flow.s["parallel"]["lanes"][kw],
                                      agent_id=f"fixture-owner-{i}") for i, kw in enumerate(ready, 1)]
        self.flow.s["subagent_wave"] = {"id": "fixture", "tickets": self.tickets}
        self.flow.save()
        self.checkpoint = self.flow.cp.path.read_bytes()

    def step(self, handle, step="read", **params):
        return run_worker(handle["ticket"], handle["lease"], step, agent_id=handle["agent_id"], **params)

    def seed_mailbox(self):
        a = self.tickets[0]
        job = self.step(a)["job"]
        done = self.step(a, "submit", decision=review.RoundWorkflow.approval(job["jobId"]))
        state = self.flow.s
        state["parallel"]["agents"] = {"1": a["agent_id"]}
        state["parallel"]["last_agent_tickets"] = {"1": dict(handle=a, agent_id=a["agent_id"], receipt=done["receipt"])}
        del state["subagent_wave"]
        self.flow.save()
        return a

    def test_lease_only_identifies_one_registered_child_and_rejects_missing_owner(self):
        a = self.tickets[0]
        args = (a["ticket"], a["lease"], "identity")
        with patch.object(Browser, "_request", side_effect=AssertionError("Identity must not open WebBridge")):
            self.assertEqual(mailbox(*args)["reason"], "awaiting_registration")
            self.flow.s["parallel"]["registered_agents"] = {"1": a["agent_id"]}
            self.flow.save()
            self.assertEqual(mailbox(*args)["agent_id"], a["agent_id"])
            with self.assertRaises(ValueError):
                mailbox(a["ticket"], self.tickets[1]["lease"], "identity")
            with self.assertRaises(ValueError):
                run_worker(a["ticket"], a["lease"], "read")

    def test_stream_send_yields_only_its_page_and_accepts_other_worker_results(self):
        a, b = self.tickets
        self.flow.s["parallel"]["registered_agents"] = {str(t["slot"]): t["agent_id"] for t in self.tickets}
        self.flow.s.update(phase="sending", jd_batch_stage="stream", inflight={"jobId": "example"},
                           tab_id=a["tab_id"])
        self.flow.save()
        self.assertEqual("awaiting_receipt", mailbox(a["ticket"], a["lease"], "identity")["reason"])
        wait = self.step(a)
        self.assertEqual(("wait", "read"), (wait["status"], wait["next"]))
        self.assertEqual("assigned", mailbox(b["ticket"], b["lease"], "identity")["status"])
        verdict = review.RoundWorkflow.approval(self.step(b)["job"]["jobId"])
        self.flow.s["jd_batch_stage"] = "delivery"
        self.flow.save()
        wait = self.step(b, "submit", decision=verdict)
        self.assertEqual(("wait", "submit", "awaiting_receipt"), (wait["status"], wait["next"], wait["reason"]))
        self.assertIsNone(read_result(b))
        self.flow.s["jd_batch_stage"] = "stream"
        self.flow.save()
        receipt = self.step(b, "submit", decision=verdict)["receipt"]
        self.flow.s["parallel"]["agents"] = {"2": b["agent_id"]}
        self.flow.s["parallel"]["last_agent_tickets"] = {"2": dict(handle=b, agent_id=b["agent_id"], receipt=receipt)}
        successor = create_ticket(self.flow, wave="fixture", slot=b["slot"], agent_id=b["agent_id"], renewal=True,
                                  lane=self.flow.s["parallel"]["lanes"][b["keyword"]])
        self.flow.s["subagent_wave"]["tickets"] = [a, successor]
        self.flow.save()
        with patch.object(Browser, "_request", side_effect=AssertionError("Receipt replay never opens a page")):
            self.assertEqual(receipt, self.step(b, "submit", decision=verdict)["receipt"])
            with self.assertRaisesRegex(ValueError, "已提交"):
                self.step(b, "submit", decision=dict(verdict, reason="Different verdict"))
            with self.assertRaises(ValueError):
                self.step(b)
            response = mailbox(b["ticket"], b["lease"], "next", agent_id=b["agent_id"])
            self.assertEqual((successor["ticket"], successor["lease"]), (response["ticket"], response["lease"]))
            self.assertTrue(revoke([successor], cancel=True))
            with self.assertRaisesRegex(ValueError, "停止"):
                self.step(b, "submit", decision=verdict)

    def test_legacy_dash_lease_can_reach_cli_identity_using_both_argument_forms(self):
        a = self.tickets[0]
        self.assertRegex(a["lease"], r"^[0-9a-f]{48}$")
        path = Path(a["ticket"])
        legacy = "-" + "x" * 31
        original = read_json(path)
        original["handle"]["lease"] = legacy
        write_json(path, original)
        a.update(lease=legacy, assignment_sha256=subagent_worker._digest(original))
        self.flow.s["parallel"]["registered_agents"] = {"1": a["agent_id"]}
        self.flow.save()
        for flags in (["--lease", legacy], ["--lease=" + legacy]):
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(0, review_worker.main(["--ticket", str(path), "--step", "identity", *flags]))
                self.assertEqual("assigned", json.loads(out.getvalue())["data"]["status"])

    def test_revocation_while_validating_a_decision_keeps_old_result_unpublished(self):
        a = self.tickets[0]
        verdict = review.RoundWorkflow.approval(self.step(a)["job"]["jobId"])
        decide = subagent_worker._decision
        def withdraw(*args):
            accepted = decide(*args)
            self.assertFalse(revoke(self.tickets, cancel=True))
            return accepted
        with patch.object(subagent_worker, "_decision", side_effect=withdraw):
            with self.assertRaisesRegex(ValueError, "已收回"):
                self.step(a, "submit", decision=verdict)
        self.assertIsNone(read_result(a))

    def test_joined_receipt_unlocks_only_own_next_ticket_without_browser_or_shared_writes(self):
        a = self.seed_mailbox()
        self.assertTrue(revoke(self.tickets))  # join fences the old page reads
        second = [create_ticket(self.flow, wave="nextwave", slot=t["slot"],
                                agent_id=t["agent_id"], lane=self.flow.s["parallel"]["lanes"][t["keyword"]])
                  for t in self.tickets]
        self.flow.s["subagent_wave"] = dict(id="nextwave", tickets=second)
        self.flow.save()
        before = self.flow.cp.path.read_bytes()
        with patch.object(Browser, "_request", side_effect=AssertionError("Mailbox must never use WebBridge")):
            result = mailbox(a["ticket"], a["lease"], "next", agent_id=a["agent_id"])
            self.assertEqual((result["status"], result["lease"], result["ticket"]), ("assigned", second[0]["lease"], second[0]["ticket"]))
            with self.assertRaises(ValueError):
                mailbox(a["ticket"], a["lease"], "next", agent_id=second[1]["agent_id"])
            with self.assertRaises(ValueError):
                mailbox(a["ticket"], second[1]["lease"], "next", agent_id=a["agent_id"])
        self.assertEqual(before, self.flow.cp.path.read_bytes())
        self.flow.s["parallel"]["last_agent_tickets"]["1"]["receipt"] = "unverified"
        self.flow.save()
        with self.assertRaises(ValueError):
            mailbox(a["ticket"], a["lease"], "next", agent_id=a["agent_id"])

    def test_cancelling_new_wave_ends_a_wait_even_if_older_slot_ticket_is_being_polled(self):
        a = self.seed_mailbox()
        successor = create_ticket(self.flow, wave="pending", slot=a["slot"], agent_id=a["agent_id"],
                                  lane=self.flow.s["parallel"]["lanes"][a["keyword"]])
        self.flow.s["subagent_wave"] = dict(id="pending", tickets=[successor])
        self.flow.s.update(phase="halted", stop_reason="risk_control")
        self.flow.save()
        self.assertTrue(revoke([successor], cancel=True))
        reply = mailbox(a["ticket"], a["lease"], "next", agent_id=a["agent_id"])
        self.assertEqual(("halted", "ticket_cancelled", "stop"), (reply["status"], reply["reason"], reply["next"]))

    def test_mailbox_waits_through_early_delivery_and_hold_and_reports_round_end_or_revocation(self):
        a = self.seed_mailbox()
        def poll():
            return mailbox(a["ticket"], a["lease"], "next", agent_id=a["agent_id"])
        state = self.flow.s
        state["cross_page"]["early_delivery"] = {"triggered": True}
        self.flow.save()
        self.assertEqual(poll()["reason"], "early_delivery")
        del state["cross_page"]["early_delivery"]
        state["phase"] = "tier_hold"
        self.flow.save()
        self.assertEqual((poll()["status"], poll()["reason"]), ("wait", "tier_hold"))
        state.update(phase="halted", stop_reason="risk_control")
        self.flow.save()
        self.assertEqual((poll()["status"], poll()["next"], poll()["reason"]), ("wait", "next", "risk_control"))
        state.update(phase="finished")
        self.flow.save()
        self.assertEqual(poll()["status"], "done")
        state.update(phase="parallel_discovery")
        self.flow.save()
        self.assertTrue(revoke(self.tickets, cancel=True))
        self.assertEqual(poll()["reason"], "ticket_cancelled")
        state["round_id"] = "other-round"
        self.flow.save()
        self.assertEqual(poll()["reason"], "round_ended")

    def test_simultaneous_reviewers_read_exact_tabs_and_store_separate_decisions(self):
        self.site.bridge.barrier = threading.Barrier(2)
        trace = {}
        local = threading.local()
        fake = self.site.bridge
        def request(driver, route, payload=None, timeout=44):
            if route == "/command" and payload["action"] == "evaluate":
                trace.setdefault(local.slot, set()).add(payload["args"]["tabId"])
            return fake.request(driver, route, payload, timeout)
        def review_ticket(handle):
            local.slot = handle["slot"]
            result = self.step(handle)
            key = result["job"]["jobId"]
            self.assertEqual(result, self.step(handle))
            verdict = review.RoundWorkflow.approval(key)
            acknowledged = self.step(handle, "submit", decision=verdict)
            self.assertEqual(acknowledged, self.step(handle, "submit", decision=verdict))
            with self.assertRaisesRegex(ValueError, "已提交"):
                self.step(handle, "submit", decision=dict(verdict, reason="Contradictory later input"))
            self.assertEqual(read_result(handle)["decision"]["jobId"], key)
            return key, acknowledged["receipt"]
        with patch.object(Browser, "_request", request), ThreadPoolExecutor(2) as workers:
            reviewed = list(workers.map(review_ticket, self.tickets))
        self.assertCountEqual([key for key, _ in reviewed], ["low", "high"])
        self.assertNotEqual(reviewed[0][1], reviewed[1][1])
        for ticket in self.tickets:
            self.assertEqual(trace[ticket["slot"]], {ticket["tab_id"]})
        self.assertEqual(self.checkpoint, self.flow.cp.path.read_bytes())
        self.assertEqual([], fake.contacts)

    def test_foreign_or_edited_tickets_fail_before_reading_and_cannot_submit_for_each_other(self):
        a, b = self.tickets
        with self.assertRaises(ValueError):
            run_worker(a["ticket"], b["lease"], "read", agent_id=a["agent_id"])
        with self.assertRaises(ValueError):
            run_worker(a["ticket"], a["lease"], "read", agent_id=b["agent_id"])
        self.assertEqual(self.site.bridge.details, [])
        self.step(b)
        with self.assertRaisesRegex(ValueError, "jobId"):
            self.step(b, "submit", decision=review.RoundWorkflow.approval("low"))
        path = Path(a["ticket"])
        changed = read_json(path)
        changed["lane"]["target"] = read_json(Path(b["ticket"]))["lane"]["target"]
        write_json(path, changed)
        with self.assertRaisesRegex(ValueError, "工单内容"):
            self.step(a)
        self.assertIsNone(read_result(b))

    def test_pending_revision_fences_old_work_even_without_wave_markers(self):
        a, b = self.tickets
        job = self.step(a)["job"]
        self.flow.s["pending_revision"] = {"version": 1}
        self.flow.save()
        with patch.object(Browser, "_request", side_effect=AssertionError("Pending revisions cannot touch a page")):
            with self.assertRaisesRegex(ValueError, "修订"):
                self.step(b)
            with self.assertRaisesRegex(ValueError, "修订"):
                self.step(a, "submit", decision=review.RoundWorkflow.approval(job["jobId"]))
            self.assertIsNone(read_result(a))
            for ticket, action in [(a, "next"), (b, "identity")]:
                response = mailbox(ticket["ticket"], ticket["lease"], action, agent_id=ticket["agent_id"])
                self.assertEqual(("wait", "requirement_revision_pending"), (response["status"], response["reason"]))
                self.assertNotIn("ticket", response)
                with self.assertRaises(ValueError):
                    mailbox(ticket["ticket"], "wrong-lease", action, agent_id=ticket["agent_id"])

    def test_inflight_worker_rechecks_revision_between_page_actions_and_before_publishing_approval(self):
        a, b = self.tickets
        job = self.step(a)["job"]
        def revise():
            self.flow.s["pending_revision"] = {"version": 1}
            self.flow.save()
        def during_page(lane, *, stop_event, **kwargs):
            self.assertFalse(stop_event.is_set())
            revise()
            stop_event.is_set()
            self.fail("A second page operation would have been admitted")
        with patch.object(subagent_worker, "advance_lane", side_effect=during_page):
            with self.assertRaisesRegex(ValueError, "修订"):
                self.step(b)
        self.assertIsNone(read_result(b))
        del self.flow.s["pending_revision"]
        self.flow.save()
        existing_decision = subagent_worker._decision
        def during_judgment(*args):
            result = existing_decision(*args)
            revise()
            return result
        with patch.object(subagent_worker, "_decision", side_effect=during_judgment):
            with self.assertRaisesRegex(ValueError, "修订"):
                self.step(a, "submit", decision=review.RoundWorkflow.approval(job["jobId"]))
        self.assertIsNone(read_result(a))

    def test_retired_idle_agent_gets_terminal_reply_when_old_roster_has_been_replaced(self):
        a = self.seed_mailbox()
        self.flow.s["parallel"]["agents"] = {}
        self.flow.s["parallel"]["last_agent_tickets"] = {}
        for field in ("review_epoch", "subagent_pool_revision"):
            with self.subTest(field=field):
                self.flow.s[field] = 1
                self.flow.save()
                result = mailbox(a["ticket"], a["lease"], "next", agent_id=a["agent_id"])
                self.assertEqual(("halted", "requirements_superseded", "stop"),
                                 (result["status"], result["reason"], result["next"]))
                self.assertNotIn("ticket", result)
                with self.assertRaises(ValueError):
                    mailbox(a["ticket"], "foreign-lease", "next", agent_id=a["agent_id"])
                with self.assertRaises(ValueError):
                    mailbox(a["ticket"], a["lease"], "next", agent_id="another-agent")
                del self.flow.s[field]

    def test_revision_after_transport_status_stops_the_next_actual_bridge_command(self):
        routes = []
        def receive(request, *, timeout):
            routes.append(request.selector)
            self.assertEqual(["/status"], routes, "A WebBridge command was started after the saved revision")
            info = self.site.bridge.request(None, "/status", None, timeout)
            self.flow.s["pending_revision"] = {"version": 1}
            self.flow.save()
            return io.BytesIO(json.dumps(info).encode())
        with patch.object(Browser, "_request", WEBBRIDGE_REQUEST), patch("browser.build_opener") as build:
            build.return_value.open.side_effect = receive
            with self.assertRaisesRegex(ValueError, "修订"):
                self.step(self.tickets[0])
        self.assertEqual(["/status"], routes)
        self.assertIsNone(read_result(self.tickets[0]))

    def test_pending_wave_revocation_prevents_new_browser_commands_even_while_another_slot_is_locked(self):
        a, b = self.tickets
        with exclusive(Path(a["ticket"]).parent):
            self.assertFalse(revoke(self.tickets))
            with self.assertRaisesRegex(ValueError, "停止"):
                self.step(b)
        self.assertTrue(revoke(self.tickets))
        self.assertEqual([], self.site.bridge.details)
        self.assertEqual(self.checkpoint, self.flow.cp.path.read_bytes())

    def test_unbound_host_ids_can_be_attested_at_join_without_synthesizing_an_id(self):
        lane = self.flow.s["parallel"]["lanes"]["alpha"]
        h = create_ticket(self.flow, wave="replacement", slot=1, lane=lane)
        self.flow.s["subagent_wave"] = dict(id="replacement", tickets=[h])
        self.flow.save()
        with self.assertRaises(ValueError):
            self.step(self.tickets[0])
        observation = self.step(h)
        acknowledgment = self.step(h, "submit", decision=review.RoundWorkflow.approval(observation["job"]["jobId"]))
        self.assertIsNone(read_result(h)["agent_id"])
        self.assertEqual(acknowledgment["receipt"], read_result(h)["receipt"])

    def test_platform_stop_is_durable_and_prevents_reads_on_other_leases(self):
        a, b = self.tickets
        self.site.bridge.failures["low"] = "risk_control"
        self.assertEqual(self.step(a)["status"], "incident")
        self.assertEqual(read_result(a)["code"], "risk_control")
        before = list(self.site.bridge.details)
        self.assertEqual(self.step(b)["observation"], "stopped")
        self.assertEqual(self.site.bridge.details, before)
        self.assertEqual(self.checkpoint, self.flow.cp.path.read_bytes())

    def test_scoped_driver_rejects_contact_and_cursor_changes_before_any_webbridge_call(self):
        a = self.tickets[0]
        driver = Browser(tab_id=a["tab_id"])
        driver.review_tab = a["tab_id"]
        with patch.object(driver, "_request", side_effect=AssertionError("Operation must not reach browser")):
            for op in ("begin", "send", "filter_choose"):
                with self.assertRaises(BrowserError):
                    driver._op(op, {})
            for name, args in [("close_tab", {"tabId": a["tab_id"]}), ("navigate", {"newTab": True}),
                               ("attach_tab", {"tabId": 123}), ("evaluate", {"tabId": self.tickets[1]["tab_id"]})]:
                with self.assertRaises(BrowserError):
                    driver._command(name, args, page_guarded=True)


class InterruptedDotRound(unittest.TestCase):
    def test_slow_child_acknowledges_locally_and_both_original_agents_resume_after_verified_recovery(self):
        site = dot_fixture.DotInbox()
        site.setUp()
        self.addCleanup(site.doCleanups)
        site.start()
        wave = site.step("subagent-dispatch")
        first, late = wave["tickets"]
        identities = ["fixture-child-1", "fixture-child-2"]
        site.register(wave, identities)
        def poll(ticket, step, identity=None):
            return mailbox(ticket["ticket"], ticket["lease"], step, agent_id=identity)

        job_id = site.bridge.pages[first["keyword"]][0]
        site.bridge.failures[job_id] = "risk_control"
        self.assertEqual("risk_control", site.worker(first, "read")["code"])
        with patch.object(Browser, "_request", side_effect=AssertionError("Paused workers cannot use the browser")):
            self.assertEqual("wait", poll(first, "next", identities[0])["status"])
            local = poll(late, "identity")
            self.assertEqual(("record_wave_stop", "submit", identities[1]),
                             (local["reason"], local["next"], local["agent_id"]))
            self.assertEqual("stopped", site.worker(late, local["next"])["observation"])
            self.assertEqual("wait", poll(late, "next", identities[1])["status"])
        manifest = site.poll(wave["wave_id"])["join_manifest"]
        manifest_file = site.root / "returned.json"
        write_json(manifest_file, manifest)
        self.assertEqual("risk_control", site.step("subagent-join", "--agents-file", str(manifest_file))["code"])
        with patch.object(Browser, "_request", side_effect=AssertionError("Waiting for human verification is local")):
            for ticket, identity in zip(wave["tickets"], identities):
                self.assertEqual("wait", poll(ticket, "next", identity)["status"])
                with self.assertRaises(ValueError):
                    site.worker(ticket, "read")
            self.assertEqual("halted", site.step("resume")["phase"])
        del site.bridge.failures[job_id]
        site.step("init", "--ack-risk")
        next_wave = site.step("subagent-dispatch")
        for old, new, identity in zip(wave["tickets"], next_wave["tickets"], identities):
            assigned = poll(old, "next", identity)
            self.assertEqual(("read", new["ticket"], identity),
                             (assigned["next"], assigned["ticket"], assigned["agent_id"]))
            self.assertEqual("review", site.worker(new, assigned["next"])["status"])
        self.assertFalse(site.bridge.contacts)

    def test_disappearing_external_marker_never_turns_a_local_ack_into_a_browser_read(self):
        site = dot_fixture.DotInbox()
        site.setUp()
        self.addCleanup(site.doCleanups)
        site.start()
        wave = site.step("subagent-dispatch")
        site.register(wave, ["fixture-child-1", "fixture-child-2"])
        ticket = wave["tickets"][0]
        marker = site.root / "batch_delivery_stop.json"
        write_json(marker, {"code": "risk_control"})
        with patch.object(Browser, "_request", side_effect=AssertionError("Acknowledgments cannot use the browser")):
            reply = mailbox(ticket["ticket"], ticket["lease"], "identity")
            self.assertEqual("submit", reply["next"])
            marker.unlink()
            with self.assertRaisesRegex(ValueError, "尚未读取"):
                site.worker(ticket, reply["next"])
            self.assertIsNone(read_result(ticket))

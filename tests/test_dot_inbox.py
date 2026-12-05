"""Dot registers only actual started children; collecting a wave does not require their exit."""
import unittest

import test_native_subagents as native_fixture
from storage import write_json
from subagent_worker import mailbox


class DotInbox(unittest.TestCase):
    setUp = native_fixture.NativeSubagents.setUp
    step = native_fixture.NativeSubagents.step
    state = native_fixture.NativeSubagents.state
    start = native_fixture.NativeSubagents.start
    worker = native_fixture.NativeSubagents.worker
    review = native_fixture.NativeSubagents.review

    def register(self, batch, ids, parent=None, wave_id=None):
        data = {"wave_id": wave_id or batch["wave_id"], "agents": [
            {"slot": i + 1, "agent_id": identity} for i, identity in enumerate(ids)]}
        if parent is not None:
            data["parent_id"] = parent
        path = self.root / "native-starts.json"
        write_json(path, data)
        return self.step("subagent-register", "--agents-file", str(path))

    def poll(self, wave_id):
        return self.step("subagent-inbox", "--wave-id", wave_id)

    def test_live_results_are_wave_scoped_and_reusable_across_sources(self):
        self.start()
        first = self.step("subagent-dispatch")
        ids = ["fixture-child-1", "fixture-child-2"]
        with self.assertRaises(ValueError):
            self.poll(first["wave_id"])
        self.register(first, ids, parent="fixture-parent")
        self.register(first, ids, parent="fixture-parent")
        self.assertEqual(first["tickets"], self.step("subagent-dispatch")["tickets"])
        self.assertFalse(self.state["parallel"].get("agents"))
        previous = {}
        for index in range(3):
            batch = first if index == 0 else self.step("subagent-dispatch")
            results = []
            for ticket in batch["tickets"]:
                slot = ticket["slot"]
                identity = ids[slot - 1]
                if index == 0:
                    assigned = mailbox(ticket["ticket"], ticket["lease"], "identity")
                else:
                    seed = previous[slot]
                    assigned = mailbox(seed["ticket"], seed["lease"], "next", agent_id=identity)
                self.assertEqual(("assigned", identity, ticket["ticket"]),
                                 (assigned["status"], assigned["agent_id"], assigned["ticket"]))
                previous[slot] = ticket
                results.append(self.review(ticket))
                report = self.poll(batch["wave_id"])
                self.assertEqual(results, [{k: row[k] for k in ("slot", "agent_id", "receipt")}
                                           for row in report["results"]])
                if len(results) < len(batch["tickets"]):
                    self.assertNotIn("join_manifest", report)
                    self.assertTrue(report["waiting_for_slots"])
            manifest = report["join_manifest"]
            self.assertEqual(results, manifest["agents"])
            self.assertEqual("fixture-parent", manifest["parent_id"])
            if index == 2:
                self.assertTrue(all(row["observation"] == "exhausted" for row in report["results"]))
            path = self.root / "observed-receipts.json"
            write_json(path, manifest)
            self.step("subagent-join", "--agents-file", str(path))
            anchors = self.state["parallel"]["last_agent_tickets"]
            for row in results:
                self.assertEqual(row["receipt"], anchors[str(row["slot"])]["receipt"])
            with self.assertRaises(ValueError):
                self.poll(batch["wave_id"])
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.assertEqual([], self.bridge.contacts)

    def test_register_refuses_partial_stale_duplicate_parent_or_replacement(self):
        self.start()
        batch = self.step("subagent-dispatch")
        for ids, parent, wave in [
                (["fixture-1"], None, None),
                (["fixture-1", ""], None, None),
                (["fixture-1", "fixture-2"], None, "stale-wave"),
                (["fixture-1", "fixture-1"], None, None),
                (["fixture-1", "fixture-parent"], "fixture-parent", None)]:
            with self.assertRaises(ValueError):
                self.register(batch, ids, parent=parent, wave_id=wave)
        self.register(batch, ["fixture-1", "fixture-2"])
        with self.assertRaises(ValueError):
            self.register(batch, ["replacement", "fixture-2"])
        with self.assertRaises(ValueError):
            self.poll("stale-wave")
        self.assertEqual([1, 2], self.poll(batch["wave_id"])["waiting_for_slots"])

    def test_cancel_preserves_prior_reviews_and_invalidates_old_receipt_claims(self):
        self.start()
        first = self.step("subagent-dispatch")
        self.register(first, ["fixture-child-1", "fixture-child-2"])
        for ticket in first["tickets"]:
            self.review(ticket)
        path = self.root / "joined.json"
        write_json(path, self.poll(first["wave_id"])["join_manifest"])
        self.step("subagent-join", "--agents-file", str(path))
        reviewed = self.state["jd_reviews"]
        second = self.step("subagent-dispatch")
        self.step("subagent-cancel", "--reason", "Fixture ended its outstanding tasks")
        self.assertEqual(reviewed, self.state["jd_reviews"])
        self.assertFalse(self.state["parallel"]["last_agent_tickets"])
        with self.assertRaises(ValueError):
            self.poll(second["wave_id"])
        for ticket in second["tickets"]:
            result = mailbox(ticket["ticket"], ticket["lease"], "next", agent_id=ticket["agent_id"])
            self.assertEqual("ticket_cancelled", result["reason"])

    def test_receipt_free_registration_cannot_follow_anonymous_bootstrap_output(self):
        self.start()
        batch = self.step("subagent-dispatch")
        ticket = batch["tickets"][0]
        item = self.worker(ticket, "read", agent=None)
        from test_round_workflow import RoundWorkflow, FIRST
        decision = RoundWorkflow.approval(item["job"]["jobId"])
        decision["tier"] = FIRST
        self.worker(ticket, "submit", agent=None, decision=decision)
        with self.assertRaisesRegex(ValueError, "工单已开始审核"):
            self.register(batch, ["fixture-1", "fixture-2"])
        with self.assertRaisesRegex(ValueError, "subagent-register"):
            self.poll(batch["wave_id"])

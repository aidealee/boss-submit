"""Receipt reconciliation through real workflow entry points and an offline chat reader."""
import unittest
from datetime import datetime
from unittest.mock import patch

import test_immediate_delivery as immediate
import test_native_subagents as native
import test_round_workflow as serial
from browser import Browser, BrowserError
from ledger import FIRST_CONTACT_MAX_LEAD_MS, Ledger
from storage import Checkpoint, read_json
from workflow import Workflow


class ChatReceiptWorkflow(unittest.TestCase):
    def setUp(self):
        self.messages = {}
        self.checked = []
        self.baselines = []

    def scenario(self, case_class):
        fixture = case_class()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.ledger = Ledger(fixture.root)
        return fixture

    def install_reader(self, driver):
        reader = patch.object(driver, "inspect_chat_receipt", staticmethod(self.inspect_chat), create=True)
        reader.start()
        self.addCleanup(reader.stop)

    def inspect_chat(self, attempt, *, state, checkpoint, baseline_only=False):
        key, op = attempt["jobId"], attempt["operation_id"]
        self.assertEqual(state["account_name"], attempt["account_name"])
        self.assertEqual(state["round_id"], attempt["round_id"])
        if baseline_only:
            self.baselines.append(op)
            return {"status":"baseline", "baseline":{"outgoing_ids":["older-greeting"]}}
        self.checked.append(op)
        self.assertEqual(attempt["chat_baseline"], {"outgoing_ids":["older-greeting"]})
        self.assertLessEqual(datetime.fromisoformat(attempt["attempted_at"]), datetime.fromisoformat(attempt["finished_at"]))
        answer = self.messages.get(key)
        if isinstance(answer, Exception):
            raise answer
        if not answer:
            return {"status":"unverified","code":"no_unique_message"}
        return {"status":"confirmed", "evidence_kind":"chat_outgoing", "operation_id":op, "jobId":key,
                "message_id":answer, "account_name":attempt["account_name"], "message_status":"delivered",
                "attribution":"send_window", "sent_at_ms":int(datetime.fromisoformat(attempt["finished_at"]).timestamp()*1000)}

    def serial(self, *keys):
        fixture = self.scenario(immediate.ImmediateDelivery)
        original = serial.OfflineDriver.read_complete
        def read(driver, job):
            return dict(original(driver,job), boss_name="Fixture Recruiter")
        reader = patch.object(serial.OfflineDriver, "read_complete", read)
        reader.start()
        self.addCleanup(reader.stop)
        self.install_reader(serial.OfflineDriver)
        fixture.site.weak_receipts.update(keys)
        fixture.begin(list(keys), goal=len(keys)+1)
        return fixture

    def send(self, fixture, key):
        fixture.assess(key, category=immediate.CATEGORY)
        return fixture.finish_immediate(key)

    def test_parallel_deliver_reviewed_counts_one_chat_message_at_goal(self):
        fixture = self.scenario(native.NativeSubagents)
        self.install_reader(Browser)
        original = fixture.bridge.dom
        def dom(tid, op, args):
            result = original(tid,op,args)
            return dict(result,boss_name="Fixture Recruiter") if op == "detail" else result
        fixture.bridge.dom = dom
        fixture.start()
        fixture.discover_all()
        fixture.bridge.unconfirmed.add("high")
        self.messages["high"] = "fixture-delivery"
        outcome = fixture.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual(1, outcome["round_confirmed"])
        self.assertEqual("target_reached", outcome["code"])
        self.assertEqual(self.baselines, self.checked)
        op, = self.checked
        self.assertEqual("unknown", self.ledger.get_operation(op)["status"])
        reviewed = self.ledger.get_operation(op + "/review")
        self.assertEqual(op, reviewed["reviewed_operation"])
        self.assertTrue(reviewed["receipt_review"])
        self.assertEqual("fixture-delivery",reviewed["receipt"]["message_id"])
        self.assertEqual([], self.ledger.unresolved_round_attempts(fixture.state["round_id"]))
        fixture.step("resume")
        self.assertEqual(["high"], [key for _,key in fixture.bridge.contacts])

    def test_combined_sender_refreshes_reports_as_soon_as_chat_confirms(self):
        fixture = self.scenario(native.NativeSubagents)
        self.install_reader(Browser)
        dom = fixture.bridge.dom
        def read(tid, op, args):
            page = dom(tid, op, args)
            return dict(page, boss_name="Fixture Recruiter") if op == "detail" else page
        fixture.bridge.dom = read
        fixture.start()
        cp = Checkpoint(fixture.root)
        cp.state["round_target"] += 1
        cp.save()
        fixture.discover_all()
        fixture.bridge.unconfirmed.add("high")
        self.messages["high"] = "fixture-delivery"
        outcome = fixture.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual(1, outcome["remaining"])
        report = (fixture.root / "投递汇总.html").read_text(encoding="utf-8")
        self.assertIn("chat_outgoing", report)
        self.assertEqual(1, read_json(fixture.root / "delivery_unified.json")["round_confirmed"])
        self.assertEqual(1, read_json(fixture.root / "stream_progress.json")["round_progress"]["confirmed"])

    def test_delayed_evidence_reconciles_without_manual_outcome(self):
        key = "pending"
        fixture = self.serial(key,"next")
        self.assertEqual("unknown", self.send(fixture,key)["status"])
        op, = self.checked
        state = fixture.state
        self.assertTrue(self.ledger.seen(key))
        self.assertEqual(0, self.ledger.confirmed_round_success(state["round_id"]))
        self.messages[key] = "new-visible-message"
        result = fixture.step("reconcile", "--job-id", key, "--operation-id", op)
        self.assertEqual([op], result["confirmed_operations"])
        self.assertEqual(1, result["round_confirmed"])
        self.assertEqual([], result["pending"])
        fixture.step("resume")
        self.assertEqual(state["round_id"], fixture.state["round_id"])
        self.assertEqual(0, fixture.step("status")["unknown_streak"])
        self.assertEqual([key], [key for key,_ in fixture.contacts()])

    def test_batch_reconciliation_refreshes_the_saved_stop_detail_after_each_resolution(self):
        keys = ["earlier", "middle", "last"]
        fixture = self.serial(*keys)
        for key in keys:
            self.send(fixture, key)
        self.assertEqual("consecutive_unknown", fixture.state["stop_reason"])
        self.messages.update(earlier="proof-one", middle="proof-two")
        result = fixture.step("reconcile")
        state = fixture.state
        self.assertEqual(2, result["round_confirmed"])
        self.assertEqual("receipt_streak_resolved", state["stop_reason"])
        self.assertEqual(1, state["unknown_streak"])
        self.assertIn("1 次", state["stop_detail"])
        self.assertEqual("resume", result["next"])

    def test_replayed_delayed_review_repairs_all_checkpoint_projections_once(self):
        fixture = self.serial("pending", "later")
        cp = Checkpoint(fixture.root)
        cp.state["cross_page"]["confirmed_share"] = {"tiers": [serial.FIRST], "gt_percent": 50}
        cp.save()
        self.send(fixture, "pending")
        op, = self.checked
        self.messages["pending"] = "late-visible-message"
        with patch.object(Workflow, "_after_receipt_review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fixture.step("reconcile", "--job-id", "pending", "--operation-id", op)
        self.assertEqual("unknown", fixture.state["results"][-1]["status"])
        for _ in range(2):
            result = fixture.step("reconcile", "--job-id", "pending", "--operation-id", op)
            self.assertTrue(result["already_reconciled"])
            self.assertEqual(1, result["round_confirmed"])
            cp = fixture.state
            self.assertEqual("success", cp["results"][-1]["status"])
            self.assertEqual("confirmed", cp["cross_page"]["candidates"]["pending"]["status"])
            self.assertEqual(1, sum(run["delivered"] for run in cp["page"]["keyword_runs"]))
            self.assertEqual(0, cp["unknown_streak"])
            status = fixture.step("status")
            share = status["cross_page_priority"]["confirmed_share_progress"]
            self.assertEqual((1, 1, 0), (share["in_group"], share["total"], share["reserved_outside"]))
            exported = read_json(fixture.root / "delivery_unified.json")
            self.assertEqual(1, exported["round_progress"]["confirmed"])
            self.assertEqual([], exported["round_progress"]["pending"])
            self.assertEqual("chat_outgoing", exported["delivered"][0]["receipt"]["evidence_kind"])
        self.assertEqual(1, len(fixture.contacts()))
        self.assertEqual([op, op], self.checked)  # initial check and delayed evidence only

    def test_delayed_receipt_is_reflected_when_restoring_the_page_hits_a_safety_stop(self):
        fixture = self.serial("pending", "later")
        self.send(fixture, "pending")
        op, = self.checked
        self.messages["pending"] = "unique-chat"
        def restore_failure(attempt, **options):
            proof = self.inspect_chat(attempt, **options)
            attempt["publish_proof"](proof)
            raise BrowserError("account_mismatch", "Account changed after the receipt was recorded")
        with patch.object(serial.OfflineDriver, "inspect_chat_receipt", staticmethod(restore_failure)):
            result = fixture.step("reconcile", "--job-id", "pending", "--operation-id", op)
        self.assertEqual("account_mismatch", result["code"])
        self.assertEqual("account_mismatch", fixture.state["stop_reason"])
        self.assertEqual(1, result["round_confirmed"])
        self.assertEqual(0, fixture.state["unknown_streak"])
        self.assertEqual("success", fixture.state["results"][-1]["status"])
        self.assertEqual("confirmed", fixture.state["cross_page"]["candidates"]["pending"]["status"])
        self.assertEqual(1, read_json(fixture.root / "delivery_unified.json")["round_confirmed"])

    def test_job_card_witness_must_be_complete_to_enter_effective_round_totals(self):
        fixture = self.serial("pending")
        self.send(fixture, "pending")
        op, = self.checked
        original = self.ledger.get_operation(op)
        proof = dict(status="confirmed", evidence_kind="chat_outgoing", jobId="pending", operation_id=op,
                     account_name=original["account_name"], message_id="greeting", message_status="read",
                     attribution="first_contact_card", card_message_id="companion", clock_lead_ms=750, sent_at_ms=12345)
        for malformed in ({"card_message_id": ""}, {"card_message_id": "greeting"}, {"clock_lead_ms": True},
                          {"clock_lead_ms": 0}, {"clock_lead_ms": FIRST_CONTACT_MAX_LEAD_MS + 1}):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                self.ledger.review_attempt(op, "success", "Chat receipt", receipt={**proof, **malformed})
        self.ledger.review_attempt(op, "success", "Chat receipt", receipt=proof)
        self.ledger.review_attempt(op, "success", "Chat receipt", receipt=proof)
        self.assertEqual(1, self.ledger.confirmed_round_success(fixture.state["round_id"]))
        self.assertEqual(0, self.ledger.consecutive_unknown(fixture.state["session_id"], fixture.state["round_id"]))
        self.assertEqual([], self.ledger.unresolved_round_attempts(fixture.state["round_id"]))

    def test_one_message_cannot_discharge_two_independent_attempts(self):
        fixture = self.serial("first","second")
        self.messages.update(first="same-message",second="same-message")
        self.assertEqual("success", self.send(fixture,"first")["status"])
        self.assertEqual("unknown", self.send(fixture,"second")["status"])
        first, second = self.checked
        self.assertNotEqual(first, second)
        self.assertIsNone(self.ledger.get_operation(second + "/review"))
        result = fixture.step("reconcile")
        self.assertEqual("pending", result["status"])
        self.assertFalse(result["needs_user"])  # One pending send still leaves room for other approved jobs.
        self.assertEqual([second], [item["operation_id"] for item in result["pending"]])
        self.assertEqual(1, self.ledger.confirmed_round_success(fixture.state["round_id"]))
        self.assertEqual(1, fixture.step("status")["unknown_streak"])
        self.assertEqual(["first","second"], [key for key,_ in fixture.contacts()])

    def test_manual_evidence_still_resolves_an_unverified_attempt(self):
        fixture = self.serial("pending")
        self.send(fixture,"pending")
        op, = self.checked
        fixture.step("reconcile", "--job-id", "pending", "--operation-id", op,
                     "--outcome", "success", "--reason", "Observed the outgoing message for this attempt")
        self.assertTrue(self.ledger.get_operation(op + "/review")["manual_review"])
        self.assertEqual(1, fixture.step("status")["round_confirmed"])
        self.assertEqual([op], self.checked)
        self.assertEqual(1,len(fixture.contacts()))

    def test_mismatched_chat_proof_cannot_write_a_ledger_review(self):
        fixture = self.serial("pending")
        self.send(fixture, "pending")
        op, = self.checked
        original = self.ledger.get_operation(op)
        proof = dict(status="confirmed", evidence_kind="chat_outgoing", jobId="pending", operation_id=op,
                     account_name=original["account_name"], message_id="outgoing-id", message_status="delivered", attribution="send_window", sent_at_ms=1234)
        for field in ("jobId", "operation_id", "account_name", "message_status", "attribution", "sent_at_ms"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.ledger.review_attempt(op, "success", "Nonmatching proof", receipt=dict(proof, **{field:"different"}))
        self.assertIsNone(self.ledger.get_operation(op + "/review"))
        self.assertEqual(0, self.ledger.confirmed_round_success(fixture.state["round_id"]))

    def test_recover_finished_contact_window_before_original_ledger_row(self):
        fixture = self.serial("recover", "next")
        self.messages["recover"] = "new-message"
        fixture.assess("recover", category=immediate.CATEGORY)
        with patch.object(Workflow, "commit", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fixture.finish_immediate("recover")
        intent = fixture.state["inflight"]
        op = intent["operation_id"]
        self.assertTrue(intent["chat_finished_at"])
        self.assertIsNone(self.ledger.get_operation(op))
        outcome = fixture.step("resume")
        self.assertEqual(1, outcome["round_confirmed"])
        self.assertEqual(op, self.ledger.get_operation(op + "/review")["reviewed_operation"])
        self.assertEqual([op], self.checked)
        self.assertEqual(["recover"], [key for key, _ in fixture.contacts()])

    def test_after_contact_account_failure_retains_original_pending_send(self):
        fixture = self.serial("held")
        self.messages["held"] = BrowserError("account_mismatch","Fixture account changed")
        result = self.send(fixture,"held")
        self.assertEqual("account_mismatch", result["code"])
        self.assertEqual(0, result["round_confirmed"])
        op, = self.checked
        state = fixture.state
        self.assertTrue(self.ledger.seen("held"))
        self.assertEqual([op],[r["operation_id"] for r in self.ledger.unresolved_round_attempts(state["round_id"])])
        fixture.step("resume")
        self.assertEqual("account_mismatch", fixture.state["stop_reason"])
        self.assertEqual([op], self.checked)
        self.assertEqual(1,len(fixture.contacts()))

    def test_resume_after_receipt_commit_before_checkpoint_is_idempotent(self):
        fixture = self.serial("interrupted","next")
        self.messages["interrupted"] = "durable-message"
        fixture.assess("interrupted", category=immediate.CATEGORY)
        with patch.object(Workflow, "complete", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fixture.finish_immediate("interrupted")
        state = fixture.state
        op = state["inflight"]["operation_id"]
        self.assertTrue(self.ledger.get_operation(op + "/review")["receipt_review"])
        result = fixture.step("resume")
        self.assertEqual(1, result["round_confirmed"])
        self.assertIsNone(fixture.state["inflight"])
        self.assertEqual(state["round_id"], fixture.state["round_id"])
        self.assertEqual([op], self.baselines)
        self.assertEqual([op], self.checked)
        self.assertEqual(["interrupted"], [key for key,_ in fixture.contacts()])
        self.assertEqual(0, fixture.step("status")["unknown_streak"])

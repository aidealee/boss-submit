"""Offline checks for receipt identity, lifetime deduplication and session accounting."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ledger import ChatReceiptConflict, Ledger
from reporting import write_report


class DeliveryLedger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Ledger(Path(temp.name))

    def test_sql_round_filter_keeps_cross_session_order_and_legacy_fallback(self):
        def receipt(job, session, round_id, operation, kind="delivery_notice"):
            return self.ledger.record(session,{"jobId":job,"jd_text":"Offline receipt detail"},
                "success","APPROVE",operation_id=operation,round_id=round_id,receipt={"evidence_kind":kind})
        for i in range(60):
            receipt(f"other-{i}","s-old", "other-round", f"other-op-{i}")
        receipt("twice","s1","round","first")
        receipt("once","s2","round","second")
        receipt("twice","s2","round","later")
        weak=receipt("button-only","s2","round","weak",kind="contact_transition")
        with closing(self.ledger._connect()) as db, db:
            # Simulate a historical writer that stored UI-only evidence as success.
            db.execute("UPDATE records SET outcome=?,payload=? WHERE operation_id=?",
                       ("success",json.dumps(dict(weak,status="success")),"weak"))
        receipt("legacy","s1",None,"historic")
        readonly=Ledger(self.ledger.directory,readonly=True)
        results=readonly.confirmed_round_receipts("round")
        self.assertEqual({"twice":"first","once":"second"},{k:v["operation_id"] for k,v in results.items()})
        self.assertEqual({"twice","once"},readonly.confirmed_job_ids({"round_id":"round","session_id":"s2"}))
        self.assertEqual(4,len(readonly._round_success_rows("round")))
        raw_lookup=readonly._read
        def no_json(sql, args=()):
            if "json_valid" in sql:
                raise sqlite3.OperationalError("no such function: json_valid")
            return raw_lookup(sql,args)
        with patch.object(readonly,"_read",side_effect=no_json):
            self.assertEqual(results,readonly.confirmed_round_receipts("round"))

    def test_scoped_round_query_does_not_silence_corrupt_ledger(self):
        with closing(self.ledger._connect()) as db, db:
            db.execute("INSERT INTO records VALUES(?,?,?,?,?,?)",
                       ("bad", "job", "s", "2025-01-01", "success", "{invalid"))
        with self.assertRaises(json.JSONDecodeError):
            self.ledger.confirmed_round_receipts("round")

    def test_overlapping_first_contact_attempts_cannot_race_to_claim_the_message(self):
        start = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)
        sent = start + timedelta(milliseconds=300)
        def attempt(op, at, account="fixture"):
            window = dict(started_at=at.isoformat(timespec="microseconds"),
                          finished_at=(at + timedelta(seconds=1)).isoformat(timespec="microseconds"))
            return self.ledger.record("session", {"jobId":"role", "account_name":account}, "unknown",
                                      "APPROVE", operation_id=op, attempted_at=window["started_at"],
                                      round_id="round", receipt={"first_contact_clicked":True}, chat_window=window)
        def check(row, attribution):
            proof = dict(status="confirmed", evidence_kind="chat_outgoing", jobId="role",
                         operation_id=row["operation_id"], account_name=row["account_name"], message_id="outgoing",
                         message_status="delivered", sent_at_ms=int(sent.timestamp()*1000), attribution=attribution)
            if attribution == "first_contact_card":
                proof.update(card_message_id="card", clock_lead_ms=1700)
            return self.ledger.review_attempt(row["operation_id"], "success", "Chat evidence", receipt=proof)

        direct = attempt("direct", start)
        offset = attempt("offset", start + timedelta(seconds=2))
        for row, mode in ((offset, "first_contact_card"), (direct, "send_window")):
            with self.assertRaises(ChatReceiptConflict) as err:
                check(row, mode)
            self.assertEqual("ambiguous_operation", err.exception.code)
            self.assertIsNone(self.ledger.get_operation(row["operation_id"] + "/review"))
        self.assertEqual(0, self.ledger.confirmed_round_success("round"))
        independent = attempt("independent", start + timedelta(seconds=2), account="other")
        self.assertTrue(check(independent, "first_contact_card")["receipt_review"])
        self.assertTrue(check(independent, "first_contact_card")["receipt_review"])
        self.assertEqual(1, self.ledger.confirmed_round_success("round"))

    def test_session_totals_cannot_inherit_another_sessions_success(self):
        self.ledger.record("older", {"jobId": "same"}, "success", attempted_at="2023-01-02",
                           receipt={"evidence_kind": "delivery_notice"}, round_id="old-round")
        self.ledger.record("current", {"jobId": "same"}, "rejected", reason="Duplicate")
        self.ledger.record("current", {"jobId": "pending"}, "unknown", operation_id="unsettled")
        stats = self.ledger.stats("current", round_id="current-round")
        self.assertEqual(1, stats["cumulative"]["success"])
        self.assertEqual(0, stats["session"]["success"])
        self.assertEqual(1, stats["session"]["rejected"])
        self.assertEqual(1, stats["session"]["unknown"])
        self.assertEqual(0, stats["round_confirmed"])
        self.assertEqual(["unsettled"], [r["operation_id"] for r in self.ledger.unresolved_attempts(session_id="current")])
        self.assertEqual([], self.ledger.unresolved_attempts(job_id="same"))

    def test_unconfirmed_tail_uses_original_operations_and_round_scope(self):
        ledger = self.ledger
        for key in ("before", "middle", "recent"):
            ledger.record("session", {"jobId": key}, "unknown", "APPROVE", operation_id=key, round_id="round")
        ledger.review_attempt("before", "success", "Verified prior greeting")
        ledger.record("session", {"jobId":"other-round"}, "success", "APPROVE", round_id="other")
        ledger.record("session", {"jobId":"review-only"}, "rejected", "REJECT", round_id="round")
        ledger.record("other-session", {"jobId":"elsewhere"}, "success", "APPROVE", round_id="other")
        # The later review of the first contact leaves two newer unknowns.
        self.assertEqual(2, ledger.consecutive_unknown("session", "round"))
        ledger.review_attempt("middle", "failed", "Verified message was not sent")
        self.assertEqual(1, ledger.consecutive_unknown("session", "round"))
        ledger.record("resumed-session", {"jobId":"another"}, "unknown", "APPROVE", operation_id="late", round_id="round")
        self.assertEqual(2, ledger.consecutive_unknown("resumed-session", "round"))
        ledger.review_attempt("late", "success", "Verified newest greeting")
        self.assertEqual(0, ledger.consecutive_unknown("session", "round"))
        self.assertEqual(["recent"], [r["jobId"] for r in ledger.unresolved_round_attempts("round")])

    def test_explicit_no_contact_results_do_not_reset_actual_unresolved_tail(self):
        def record(key,status,**extra):
            return self.ledger.record("s",{"jobId":key},status,"APPROVE",
                                      operation_id=key,round_id="r",**extra)
        record("pre","unknown")
        record("known-history","skipped",receipt={"evidence_kind":"preexisting_contact"})
        record("mid","unknown")
        record("broken-before-contact","failed",outcome_code="selector_broken")
        record("unavailable-before-contact","skipped",contact_attempted=False)
        record("tail","unknown")
        self.assertEqual(3,self.ledger.consecutive_unknown("s","r"))
        pending=[r["jobId"] for r in self.ledger.unresolved_round_attempts("r")]
        self.assertEqual(["pre","mid","tail"],pending)
        self.ledger.review_attempt("mid","success","Exact synthetic original operation proof")
        self.assertEqual(1,self.ledger.consecutive_unknown("s","r"))
        self.assertEqual(1,self.ledger.confirmed_round_success("r"))

    def test_saved_unified_report_keeps_session_totals_and_unsettled_operations(self):
        root = self.ledger.directory
        self.ledger.record("past", {"jobId": "shared"}, "success", receipt={"evidence_kind": "delivery_notice"})
        self.ledger.record("present", {"jobId": "shared"}, "unknown", "APPROVE", operation_id="still-unsettled")
        snapshot = self.ledger.write_unified("present", state={})
        self.assertEqual([], snapshot["unknown"])  # Cumulative row is a success.
        live = write_report(root, state={}, stats=snapshot, output=root / "live.html")
        saved = write_report(root, progress=root / "delivery_unified.json", output=root / "saved.html")
        self.assertEqual(live.read_bytes(), saved.read_bytes())
        self.assertIn("still-unsettled", saved.read_text(encoding="utf8"))
        with self.assertRaisesRegex(ValueError, "--session-id"):
            write_report(root, "past", progress=root / "delivery_unified.json", output=root / "other.html")

    def test_pre_upgrade_button_transition_needs_message_confirmation_without_resending(self):
        row = self.ledger.record("session", {"jobId": "job"}, "unknown", operation_id="old-click",
                                 round_id="round", receipt={"evidence_kind": "contact_transition"})
        # Reproduce the exact distinction in an old DB: the event was stored as success.
        row["status"] = "success"
        with closing(sqlite3.connect(self.ledger.database)) as db, db:
            db.execute("UPDATE records SET outcome='success', payload=? WHERE operation_id='old-click'",
                       (json.dumps(row),))
        self.assertEqual(0, self.ledger.confirmed_round_success("round"))
        self.assertEqual(0, self.ledger.cumulative_success())
        self.assertEqual(0, self.ledger.today_success())
        self.assertTrue(self.ledger.seen("job"))
        self.assertEqual("unknown", self.ledger.get_operation("old-click")["status"])
        self.assertEqual(["old-click"], [r["operation_id"] for r in self.ledger.pending_round_contacts("round")])
        self.assertEqual(1, self.ledger.stats("session")["session"]["unknown"])
        for _ in range(2):
            self.ledger.review_attempt("old-click", "success", "Verified the outbound message for this job.")
            self.assertEqual(1, self.ledger.confirmed_round_success("round"))
            self.assertEqual(1, self.ledger.cumulative_success())
            self.assertTrue(self.ledger.seen("job"))
            self.assertEqual([], self.ledger.pending_round_contacts("round"))
        with closing(sqlite3.connect(self.ledger.database)) as db:
            self.assertEqual("success", db.execute("SELECT outcome FROM records WHERE operation_id='old-click'").fetchone()[0])

    def test_bulk_dedup_uses_bounded_queries_and_preserves_reviews(self):
        for key, status, detail in [
            ("receipt", "success", ""), ("pending", "unknown", ""), ("resolved", "unknown", ""),
            ("prior", "skipped", "已沟通"), ("terminal", "failed", "职位已关闭"),
            ("retryable", "failed", "网络超时"), ("rejected", "rejected", ""),
        ]:
            self.ledger.record("session", {"jobId": key}, status, detail=detail, operation_id=key)
        self.ledger.review_attempt("resolved", "failed", "网络超时")
        keys = ["receipt", "pending", "resolved", "prior", "terminal", "retryable", "rejected",
                *(f"missing-{i}" for i in range(501))]
        expected = {"receipt", "pending", "prior", "terminal"}
        with patch.object(self.ledger, "_read", wraps=self.ledger._read) as queries:
            self.assertEqual(expected, self.ledger.seen_job_ids(keys))
            self.assertEqual(2, queries.call_count)
        self.assertEqual(expected | {"resolved", "retryable"}, self.ledger.seen_job_ids(keys, True))
        self.assertEqual(expected, Ledger(self.ledger.directory, readonly=True).seen_job_ids(keys))

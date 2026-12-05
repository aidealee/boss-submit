"""Offline checks for receipt identity, lifetime deduplication and session accounting."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ledger import Ledger
from reporting import write_report


class DeliveryLedger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Ledger(Path(temp.name))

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

"""Drive explicit termination, fresh startup and legacy receipt reconciliation without a site connection."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from browser import BrowserError
from ledger import Ledger
from scripts.serial_loop import parser, validate_options
from storage import Checkpoint, now, read_json, write_json
from workflow import Workflow
from test_startup_recovery import ListPage


class NewRound(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = self.root / "user_profile.json"
        write_json(self.profile, {"daily_target": 8, "location_mode": "any"})
        for module in ("workflow", "round_lifecycle"):
            fake = patch(module + ".Browser", ListPage)
            fake.start()
            self.addCleanup(fake.stop)

    def run_step(self, step, *args):
        options = parser().parse_args(["--step", step, *map(str, args)])
        validate_options(options)
        return Workflow(self.root, options).run()

    def test_serial_receipt_migration_keeps_goal_and_platform_holds(self):
        self.run_step("init", "--additional", "4")
        cp = Checkpoint(self.root)
        state = cp.state
        ledger = Ledger(self.root)
        for key in ("one", "two", "three"):
            ledger.record(state["session_id"], {"jobId":key}, "unknown", "APPROVE",
                          operation_id=key, round_id=state["round_id"])
            ledger.review_attempt(key, "success", "Confirmed the corresponding outgoing message")
        phase = state["phase"]
        state.update(phase="halted", halted_from=phase, stop_manual=True, unknown_streak=3,
                     stop_reason="daily_limit", stop_at=now().isoformat())
        cp.save()
        status = self.run_step("status")
        self.assertEqual("daily_limit", status["stop_reason"])
        self.assertEqual(0, status["unknown_streak"])
        state["stop_reason"] = "consecutive_unknown"
        cp.save()
        self.assertEqual("resume", self.run_step("status")["next"])
        self.run_step("init")
        saved = Checkpoint(self.root).state
        self.assertEqual((phase, state["round_id"], 4, 0),
                         (saved["phase"], saved["round_id"], saved["round_target"], saved["unknown_streak"]))
        self.assertEqual(3, ledger.confirmed_round_success(state["round_id"]))

    def test_new_task_detaches_legacy_workorders_revision_and_unconfirmed_operation(self):
        self.run_step("init", "--additional", "3")
        cp = Checkpoint(self.root)
        old = cp.state
        ident = old["round_id"]
        wave = self.root / "subagent_rounds" / ident / "abc"
        (wave / "1").mkdir(parents=True)
        old.update(phase="halted", stop_reason="stale_page", pending_revision={"version": 99},
                   revision_profile_path=str(self.root / "old-profile.json"),
                   subagent_wave={"id": "abc", "tickets": [{"ticket": "obsolete-path"}]},
                   inflight={"operation_id": "unclear", "jobId": "job-x", "round_id": ident},
                   round_plan={"subagent_count": 1})
        cp.save()
        ledger = Ledger(self.root)
        ledger.record(old["session_id"], {"jobId": "done"}, "success", operation_id="done",
                      round_id=ident, receipt={"evidence_kind":"delivery_notice"})
        result = self.run_step("end-round")
        self.assertEqual("finished", result["phase"])
        self.assertTrue((wave / "CANCELLED").exists())
        self.assertEqual("stale_page", read_json(Path(result["archive"]))["stop_reason"])
        self.assertEqual("init", self.run_step("resume")["next"])
        self.assertEqual("init", self.run_step("end-round")["next"])
        fresh = self.run_step("init", "--additional", 2, "--profile", self.profile)
        self.assertEqual((0, 2), (fresh["round_confirmed"], fresh["remaining"]))
        state = Checkpoint(self.root).state
        self.assertNotEqual(ident, state["round_id"])
        self.assertNotEqual(old["bridge_session"], state["bridge_session"])
        self.assertEqual({"done", "job-x"}, ledger.seen_job_ids(["done","job-x"]))
        self.assertEqual(["unclear"], [r["operation_id"] for r in ledger.unresolved_attempts(round_id=ident)])
        self.assertFalse(ledger.unresolved_attempts(round_id=state["round_id"]))
        self.run_step("reconcile", "--job-id", "job-x", "--operation-id", "unclear", "--outcome", "success",
                      "--reason", "fixture receipt")
        self.assertEqual(0, ledger.confirmed_round_success(state["round_id"]))

    def test_history_is_accounting_only_except_unresolved_operation_holds(self):
        ledger = Ledger(self.root)
        current = {"round_id":"new", "session_id":"b", "account_name":"same"}
        for key, status, rcpt in [
            ("open-again","success",{"evidence_kind":"delivery_notice"}),
            ("old-skipped","skipped",{"status":"skip","evidence_kind":"preexisting_contact"}),
            ("old-fail","failed",{}), ("pending","unknown",{}), ("other-account","unknown",{})
        ]:
            ledger.record("a", {"jobId":key}, status, "APPROVE", detail="职位已关闭",
                          operation_id="a-"+key, round_id="old", receipt=rcpt,
                          account_name="other" if key=="other-account" else "same")
        keys = ["open-again","old-skipped","old-fail","pending","other-account"]
        self.assertEqual({"pending"},ledger.delivery_blocks(current, keys))
        self.assertFalse(ledger.confirmed_job_ids(current))
        self.assertFalse(ledger.precontact_skips(keys, current))
        ledger.record("b", {"jobId":"open-again"}, "success", operation_id="b-open",
                      round_id="new", receipt={"evidence_kind":"delivery_notice"})
        ledger.record("b", {"jobId":"old-skipped"}, "skipped", operation_id="b-skip",
                      round_id="new", receipt={"status":"skip","evidence_kind":"preexisting_contact"})
        self.assertEqual({"open-again", "old-skipped", "pending"},ledger.delivery_blocks(current, keys))
        self.assertEqual({"open-again"},ledger.confirmed_job_ids(current))
        self.assertEqual(1,ledger.confirmed_round_success("new"))
        self.assertEqual(1,ledger.confirmed_round_success("old"))

    def test_explicit_restart_can_use_new_profile_and_cannot_ignore_a_live_restriction(self):
        self.run_step("init", "--additional", 1)
        cp = Checkpoint(self.root)
        cp.state.update(phase="halted", stop_reason="risk_control", stop_manual=True,
                        revision_profile_path=str(self.root / "missing.json"))
        cp.save()
        marker = self.root / "batch_delivery_stop.json"
        write_json(marker, {"code": "risk_control", "at": now().isoformat()})
        for code in ("risk_control", "account_mismatch"):
            with patch.object(ListPage, "verify_current_account", create=True, side_effect=BrowserError(code, "fixture")):
                result = self.run_step("init", "--new-round", "--profile", self.profile, "--additional", 2)
            self.assertEqual(code, result["code"])
            self.assertTrue(marker.exists())
            self.assertEqual("finished", Checkpoint(self.root).state["phase"])
        with patch.object(ListPage, "verify_current_account", create=True, return_value={"user": ListPage.user}):
            result = self.run_step("init", "--profile", self.profile, "--additional", 2)
        self.assertEqual((0, 2), (result["round_confirmed"], result["remaining"]))
        self.assertFalse(marker.exists())

    def test_old_platform_marker_is_released_even_if_the_new_source_needs_filters(self):
        self.run_step("init", "--additional", 1)
        marker = self.root / "batch_delivery_stop.json"
        write_json(marker, {"code": "risk_control", "at": now().isoformat()})
        with patch.object(ListPage, "verify_current_account", create=True, return_value={"user": ListPage.user}), \
                patch.object(ListPage, "open", side_effect=BrowserError("page_filter_unverified", "fixture")):
            result = self.run_step("init", "--new-round", "--additional", 2)
        self.assertEqual("page_filter_unverified", result["code"])
        self.assertFalse(marker.exists())
        self.assertEqual(2, Checkpoint(self.root).state["round_target"])

    def test_explicit_restart_preserves_a_same_day_platform_limit(self):
        self.run_step("init", "--additional", 2)
        cp = Checkpoint(self.root)
        cp.state.update(phase="halted", stop_reason="daily_limit", stop_at=now().isoformat())
        cp.save()
        with patch.object(ListPage, "open", side_effect=AssertionError("live limit")):
            self.assertEqual("daily_limit", self.run_step("init", "--new-round", "--additional", 2)["code"])

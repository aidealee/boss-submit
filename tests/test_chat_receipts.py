"""Offline receipt attribution, page limits and recovery through the Kimi adapter."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from browser import Browser, BrowserError
from chat_receipts import CHAT_URL, VISIT, _receipt, inspect_attempt, restore_visit
from ledger import first_contact_witness
from receipt_check import _legacy_start


STAMP = datetime(2026, 1, 10, 10, 34, 21, 234000, tzinfo=timezone.utc)
EPOCH = int(STAMP.timestamp() * 1000)
ROLE = dict(
    operation_id="operation",
    jobId="fixture-role",
    company="Example",
    title="Engineer",
    boss_name="Recruiter",
    account_name="Account",
    attempted_at=STAMP.isoformat(),
    finished_at=(STAMP + timedelta(seconds=4)).isoformat(),
    round_id="round",
)
LIST = "https://www.zhipin.com/web/geek/jobs"
BASE = {k: v for k, v in ROLE.items() if k not in {"attempted_at", "finished_at"}}
BASE["observed_at"] = (STAMP - timedelta(seconds=2)).isoformat()


def message(key, ms=0):
    return dict(message_id=key, sent_at_ms=EPOCH + ms, status="delivered")


def thread(*entries):
    return dict(
        status="ready", account="Account", job_id="fixture-role", conversation_key="peer", outgoing=entries
    )


class Attribution(unittest.TestCase):
    def test_legacy_contact_requires_actual_click_path_and_traceable_operation_time(self):
        result = {"status": "unknown", "detail": "页面未提供可归属的送达证据，已保留记录防止重复联系"}
        row = dict(ROLE, receipt=result, identity_basis="selected_card", session_id="session")
        self.assertTrue(first_contact_witness(row))
        self.assertFalse(first_contact_witness(dict(row, receipt=dict(result, first_contact_clicked=False))))
        self.assertFalse(first_contact_witness(dict(row, receipt={"detail":"interrupted dispatch"})))
        self.assertFalse(first_contact_witness(dict(row, identity_basis="")))
        with TemporaryDirectory() as tmp:
            flow = SimpleNamespace(root=Path(tmp))
            self.assertFalse(_legacy_start(flow, row)[1])
            event = {k:row[k] for k in ("operation_id","jobId","session_id","round_id")}
            event.update(event="contact_intent", started_at=ROLE["attempted_at"])
            path = flow.root / "run.jsonl"
            path.write_text(json.dumps(dict(event, session_id="different")), encoding="utf-8")
            self.assertFalse(_legacy_start(flow, row)[1])
            path.write_text(json.dumps(event), encoding="utf-8")
            self.assertEqual((ROLE["attempted_at"], True), _legacy_start(flow, row))

    def test_exact_interval_and_stable_message_key(self):
        evidence = thread(message("old", -2), message("fresh", 1), message("later", 7000))
        proof = _receipt(ROLE, evidence)
        self.assertEqual((proof["status"], proof["attribution"]), ("confirmed", "send_window"))
        same = _receipt(ROLE, thread(message("fresh", 1)))
        self.assertEqual(proof["message_id"], same["message_id"])
        for wrong in (
            dict(evidence, account="Other"),
            dict(evidence, job_id="other"),
            thread(message("old", -1)),
            thread(message("late", 4500)),
            thread(message("one", 2), message("two", 3)),
            thread(dict(message("x", 1), status="failed")),
        ):
            self.assertEqual(_receipt(ROLE, wrong)["status"], "unverified")

    def test_truncated_intent_and_unproven_server_offset_keep_old_message_unclaimed(self):
        legacy = dict(ROLE, attempted_at=STAMP.replace(microsecond=0).isoformat())
        self.assertEqual(_receipt(legacy, thread(message("same-second", -32)))["status"], "unverified")
        self.assertEqual(_receipt(legacy, thread(message("next-second", 1000)))["status"], "confirmed")
        self.assertEqual(_receipt(ROLE, thread(message("earlier", -1250)))["status"], "unverified")

    def test_clock_lead_requires_click_and_neighbouring_platform_card_for_exact_job(self):
        attempt = dict(ROLE, first_contact_clicked=True)
        card = dict(message_id="card", job_id=ROLE["jobId"], sent_at_ms=EPOCH-1680)
        greeting = dict(message("greeting", -1700), first_contact_card=card)
        evidence = dict(thread(greeting), visible_message_ids=["greeting", "card"])
        proof = _receipt(attempt, evidence)
        self.assertEqual(("first_contact_card", 1700), (proof["attribution"], proof["clock_lead_ms"]))
        self.assertNotEqual(proof["card_message_id"], proof["message_id"])
        for other in (
            dict(ROLE),
            dict(attempt, attempted_at=(STAMP + timedelta(seconds=1)).isoformat()),
            dict(attempt, attempted_at=STAMP.replace(microsecond=0).isoformat()),
        ):
            self.assertEqual("unverified", _receipt(other, evidence)["status"])
        for wrong in (
            dict(evidence, visible_message_ids=["card", "greeting"]),
            dict(evidence, visible_message_ids=["greeting", "other", "card"]),
            dict(evidence, outgoing=[dict(greeting,first_contact_card=dict(card, sent_at_ms=EPOCH+1500))]),
            dict(evidence, outgoing=[dict(greeting,first_contact_card=dict(card, job_id="other-role"))]),
            dict(evidence, outgoing=[greeting, message("another", 100)]),
            dict(evidence, outgoing=[message("greeting", -1700)]),
        ):
            self.assertEqual("unverified", _receipt(attempt, wrong)["status"])
        # Even a message inside the clock window cannot override the platform's conflicting job link.
        other_role = dict(greeting, sent_at_ms=EPOCH+2, first_contact_card=dict(card, job_id="other-role"))
        self.assertEqual("unverified", _receipt(attempt, thread(other_role))["status"])
        baseline = dict(BASE, conversation_key="peer", last_message_id="greeting", last_sent_at_ms=EPOCH-1700)
        self.assertEqual("unverified", _receipt(dict(attempt, chat_baseline=baseline), evidence)["status"])

    def test_before_and_after_same_operation_with_server_clock_offset(self):
        for baseline in (
            dict(BASE, conversation_key="peer", last_message_id="older", last_sent_at_ms=EPOCH - 4500),
            dict(BASE, recent_prefix_since_ms=EPOCH - 4500),
            dict(BASE, absence_complete=True),
        ):
            attempt = dict(ROLE, chat_baseline=baseline, live_check=True)
            self.assertEqual(_receipt(attempt, thread(message("sent", -1300)))["attribution"], "before_after")
            self.assertEqual(
                _receipt(dict(attempt, live_check=False), thread(message("sent", -1300)))["status"],
                "unverified",
            )
            self.assertEqual(
                _receipt(dict(attempt, operation_id="other"), thread(message("sent", -1300)))["status"],
                "unverified",
            )
        same = dict(BASE, conversation_key="peer", last_message_id="same", last_sent_at_ms=EPOCH - 1700)
        self.assertEqual(
            _receipt(dict(ROLE, chat_baseline=same, live_check=True), thread(message("same", -1200)))[
                "status"
            ],
            "unverified",
        )

    def test_same_second_in_summary_uses_verified_message_order(self):
        cutoff = EPOCH - 1234  # the server reported the previous message at a whole second
        sample = dict(BASE, conversation_key="peer", last_sent_at_ms=cutoff, last_message_id="marker")
        attempt = dict(ROLE, chat_baseline=sample, live_check=True)
        past, fresh = message("old", -1000), message("new", -950)
        # Both message timestamps can lie after a rounded *summary* timestamp.
        self.assertEqual(_receipt(attempt, thread(past))["status"], "unverified")
        evidence = dict(thread(past, fresh), visible_message_ids=["old", "marker", "new"])
        self.assertEqual(_receipt(attempt, evidence)["status"], "confirmed")


class LocalTabs(Browser):
    def __init__(self):
        super().__init__(tab_id=4, session="boss-submit-test", expected_url=LIST)
        self.expected_user = "Account"
        self.tabs = {4: dict(tabId=4, url=LIST, borrowed=False), 80: dict(tabId=80, url=LIST, borrowed=True)}
        self.touched = []
        self.guard_issue = None
        self.restored = []

    def _command(self, name, args=None, **kwargs):
        args = args or {}
        if name in ("list_tabs", "list_browser_tabs"):
            return {"tabs": [v.copy() for v in self.tabs.values()]}
        tid = args.get("tabId")
        self.touched.append((name, tid))
        if name == "attach_tab":
            return self.tabs[tid].copy()
        if name == "navigate":
            if args.get("newTab"):
                tid = max(self.tabs) + 1
            self.tabs[tid] = dict(tabId=tid, url=args["url"], borrowed=False)
            return self.tabs[tid].copy()
        if name == "close_tab":
            del self.tabs[tid]
            return {"closed": True}
        raise AssertionError(name)

    def _verified_page(self, **_):
        return {"user": "Account", "target_url": self.tabs[self.tab_id]["url"]}

    def restore_filters(self, profile, kw, filters, *, source_url):
        self.restored.append(self.tab_id)
        return self._verified_page()


class ReceiptTabs(unittest.TestCase):
    def setUp(self):
        self.b = LocalTabs()
        self.s = dict(
            bridge_session=self.b.session,
            round_id="round",
            account_name="Account",
            tab_id=4,
            source_tabs={
                "4": dict(
                    tab_id=4,
                    session=self.b.session,
                    url=LIST,
                    created_in_round="round",
                    applied_filters=[{"group": "category", "value": "type"}],
                )
            },
            round_plan={"parallel_pages": 1},
        )
        self.marks = []

    def save(self):
        self.marks.append(bool(self.s.get(VISIT)))

    def inspect(self, baseline=False):
        return inspect_attempt(self.b, ROLE, self.s, self.save, baseline_only=baseline)

    @staticmethod
    def observe(driver, tid, op, fields):
        if op == "guard":
            if driver.guard_issue:
                raise BrowserError(driver.guard_issue, "gate")
            return {"status": "ready", "account": "Account"}
        if op == "lookup":
            return dict(
                status="found",
                job_id=ROLE["jobId"],
                account="Account",
                conversation_key="peer",
                last_message_id="previous",
                last_sent_at_ms=EPOCH - 5000,
            )
        if op == "select":
            return {"status": "selected"}
        if op == "messages":
            return thread(message("sent", 5))
        raise AssertionError(op)

    def test_at_cap_reuse_and_restore_own_list_preserving_user_tab(self):
        with patch("chat_receipts._page", side_effect=self.observe):
            result = self.inspect()
        self.assertEqual(result["status"], "confirmed")
        self.assertTrue(result["source_reloaded"])
        self.assertEqual(self.b.tabs[4]["url"], LIST)
        self.assertEqual(self.b.restored, [4])
        self.assertNotIn(80, [t for _, t in self.b.touched])
        self.assertNotIn(VISIT, self.s)
        self.assertEqual(self.marks[-1], False)

    def test_ambiguous_owned_or_leased_page_never_reused(self):
        self.s["subagent_wave"] = {"tickets": [{"tab_id": 4}]}
        self.assertEqual(self.inspect()["status"], "unverified")
        del self.s["subagent_wave"]
        self.b.tabs[4]["borrowed"] = True
        self.assertEqual(self.inspect()["status"], "unverified")
        self.assertFalse(self.b.touched)

    def test_before_send_never_reloads_the_approved_card_at_capacity(self):
        self.assertEqual(self.inspect(True)["status"], "unverified")
        self.assertFalse(self.b.touched)
        # A saved, unleased alternate source can still provide the baseline at cap.
        self.s["round_plan"]["parallel_pages"] = 2
        self.s["source_tabs"]["5"] = dict(self.s["source_tabs"]["4"], tab_id=5)
        self.b.tabs[5] = dict(tabId=5, url=LIST, borrowed=False)
        with patch("chat_receipts._page", side_effect=self.observe):
            result = self.inspect(True)
        self.assertEqual(result["status"], "baseline")
        self.assertFalse(result["source_reloaded"])
        self.assertEqual(self.b.restored, [5])
        self.assertNotIn(4, [t for _, t in self.b.touched])

    def test_contact_search_recovers_offscreen_thread_without_matching_by_name_alone(self):
        searches = []

        def offscreen(driver, tab, op, fields):
            if op == "lookup":
                return {"status": "absent", "window_key": "end"}
            if op == "advance":
                return {"status": "end"}
            if op == "search":
                searches.append(fields["search_by"])
                return {"status": "searching"}
            if op == "search_lookup":
                if fields["search_by"] == "company":
                    return {"status": "absent"}
                return self.observe(driver, tab, "lookup", fields)
            return self.observe(driver, tab, op, fields)

        with patch("chat_receipts._page", side_effect=offscreen):
            result = self.inspect()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(searches, ["company", "peer"])

    def test_temporary_page_is_closed_and_baseline_returned(self):
        self.s["round_plan"]["parallel_pages"] = 2
        with patch("chat_receipts._page", side_effect=self.observe):
            result = self.inspect(True)
        self.assertEqual(result["status"], "baseline")
        self.assertEqual(result["baseline"]["last_message_id"], "previous")
        self.assertFalse(result["source_reloaded"])
        self.assertEqual(set(self.b.tabs), {4, 80})
        self.assertEqual([t for op, t in self.b.touched if op == "close_tab"], [81])

    def test_publish_precedes_cleanup_gate_and_keeps_incident_on_actual_inbox_tab(self):
        self.s["round_plan"]["parallel_pages"] = 2
        receipts = []

        def publish(proof):
            receipts.append(proof)
            self.b.guard_issue = "risk_control"

        attempt = dict(ROLE, publish_proof=publish)
        with patch("chat_receipts._page", side_effect=self.observe):
            with self.assertRaises(BrowserError) as caught:
                inspect_attempt(self.b, attempt, self.s, self.save)
        self.assertEqual([p["status"] for p in receipts], ["confirmed"])
        self.assertEqual(caught.exception.incident_tab, 81)
        self.assertEqual(self.s[VISIT]["tab_id"], 81)
        self.assertNotIn("publish_proof", self.s[VISIT]["attempt"])

    def test_acknowledged_platform_return_requires_same_account_on_the_exact_tab(self):
        self.s["round_plan"]["parallel_pages"] = 2
        self.b.guard_issue = "risk_control"
        with patch("chat_receipts._page", side_effect=self.observe):
            with self.assertRaises(BrowserError):
                self.inspect()
        self.b.tabs[81]["url"] = LIST
        with self.assertRaises(BrowserError):
            restore_visit(self.b, self.s, self.save)
        with patch.object(self.b, "_op", return_value=dict(user="Different", target_url=LIST)):
            with self.assertRaises(BrowserError) as caught:
                restore_visit(self.b, self.s, self.save, acknowledged=True)
        self.assertEqual(caught.exception.code, "account_mismatch")
        self.assertIn(81, self.b.tabs)
        with patch.object(self.b, "_op", return_value=dict(user="Account", target_url=LIST)):
            restore_visit(self.b, self.s, self.save, acknowledged=True)
        self.assertNotIn(81, self.b.tabs)
        self.assertNotIn(VISIT, self.s)

    def test_challenge_retains_owned_scene_until_account_and_list_are_reverified(self):
        self.b.guard_issue = "risk_control"
        with patch("chat_receipts._page", side_effect=self.observe):
            with self.assertRaises(BrowserError):
                self.inspect()
            self.assertEqual(self.b.tabs[4]["url"], CHAT_URL)
            self.assertTrue(self.s.get(VISIT))
            self.b.guard_issue = None
            restore_visit(self.b, self.s, self.save)
        self.assertEqual(self.b.tabs[4]["url"], LIST)
        self.assertNotIn(VISIT, self.s)

"""Offline ownership, receipt protection and cursor recovery for released search tabs."""
import unittest
from unittest.mock import patch

import test_conditional_discovery as conditional
import test_round_workflow as fixture
from ledger import Ledger
from storage import Checkpoint

from browser import Browser, BrowserError


class BridgeTabs(Browser):
    def __init__(self):
        super().__init__(session="boss-submit-fixture")
        self.known_keep_metadata = True
        self.expected_user = "fixture-user"
        self.tab_id = self.cursor = self.borrowed_tab = 31
        self.expected_url = "https://www.zhipin.com/web/geek/job?query=current"
        self.source = {"tab_id": 17, "session": self.session,
                       "url": "https://www.zhipin.com/web/geek/job?query=previous",
                       "applied_filters": [{"group": "Fixture group", "value": "Option"}]}
        self.tabs = {31: {"tabId": 31, "active": True, "url": self.expected_url, "borrowed": True},
                     17: {"tabId": 17, "active": False, "url": self.source["url"], "borrowed": False}}
        self.closed = []
        self.after_attach = {}
        self.error = None
        self.vanish = False
        self.outside = []
        self.user = self.expected_user

    def _command(self, name, args=None, **kwargs):
        if name == "list_tabs":
            return {"tabs": list(self.tabs.values())}
        if name == "list_browser_tabs":
            return {"tabs": [*self.tabs.values(), *self.outside]}
        if name == "attach_tab":
            self.cursor = args["tabId"]
            if self.cursor == 17:
                if self.vanish:
                    self.tabs.pop(17, None)
                    raise BrowserError("bridge_error", "Fixture tab no longer attached")
                self.tabs[17].update(self.after_attach)
            return dict(self.tabs[self.cursor])
        if name == "close_tab":
            assert self.cursor == args["tabId"] == 17
            self.closed.append(self.cursor)
            del self.tabs[self.cursor]
            return {"success": True, "closed": True}
        raise AssertionError(name)

    def _op(self, name):
        assert name == "inspect" and self.tab_id == self.cursor == 17
        assert self.page_filters == self.source["applied_filters"]
        if self.error:
            raise BrowserError(self.error, "Fixture guard")
        return {"target_url": self.tabs[17]["url"], "user": self.user}


class SourceTabLifecycle(unittest.TestCase):
    def test_only_verified_idle_tab_is_closed_and_current_cursor_restored(self):
        bridge = BridgeTabs()
        self.assertTrue(bridge.close_idle_source(bridge.source, bridge.expected_user))
        self.assertEqual([17], bridge.closed)
        self.assertEqual((31, 31, 31, []), (bridge.cursor, bridge.borrowed_tab, bridge.tab_id, bridge.page_filters))
        self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))

    def test_borrowed_active_marked_or_changed_source_is_never_closed(self):
        for change in ({"borrowed": True}, {"active": True}, {"active": None},
                       {"keep": "handoff"}, {"keep": "deliverable"}, {"url": "https://example.test/"}):
            for after_attach in (False, True):
                with self.subTest(change=change, after_attach=after_attach):
                    bridge = BridgeTabs()
                    if after_attach:
                        bridge.after_attach = change
                    else:
                        bridge.tabs[17].update(change)
                    self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))
                    self.assertEqual(([], 31), (bridge.closed, bridge.cursor))
        bridge = BridgeTabs()
        bridge.known_keep_metadata = False
        self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))
        self.assertEqual([], bridge.closed)

    def test_old_filter_drift_retains_tab_and_platform_or_account_stop_propagates(self):
        bridge = BridgeTabs()
        bridge.error = "page_filter_unverified"
        self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))
        for reason in ("risk_control", "account_mismatch"):
            bridge.error = reason
            with self.assertRaises(BrowserError) as error:
                bridge.close_idle_source(bridge.source, bridge.expected_user)
            self.assertEqual(reason, error.exception.code)
            self.assertEqual(([], 31), (bridge.closed, bridge.cursor))

    def test_external_close_is_distinct_from_ownership_or_transport_loss(self):
        bridge = BridgeTabs()
        bridge.vanish = True
        self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))
        self.assertEqual(([], 31), (bridge.closed, bridge.cursor))
        bridge = BridgeTabs()
        bridge.vanish = True
        bridge.outside = [dict(bridge.tabs[17])]
        with self.assertRaises(BrowserError) as error:
            bridge.close_idle_source(bridge.source, bridge.expected_user)
        self.assertEqual("bridge_error", error.exception.code)
        self.assertEqual(([], 31), (bridge.closed, bridge.cursor))

class ParkedSourceTabs(unittest.TestCase):
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state
    contacts = fixture.RoundWorkflow.contacts
    start = conditional.ConditionalDiscovery.start
    review = conditional.ConditionalDiscovery.review

    def setUp(self):
        fixture.RoundWorkflow.setUp(self)
        self.closed = []
        original_open = fixture.OfflineDriver.open

        def open_owned(driver, *args, **kwargs):
            page = original_open(driver, *args, **kwargs)
            driver.created_tab_id = page["tabId"]
            return page

        def close(driver, source, account):
            disk = self.state
            self.assertEqual(disk["target_page"]["tab_id"], driver.tab_id)
            self.assertNotEqual(driver.tab_id, source["tab_id"])
            self.assertEqual(disk["account_name"], account)
            self.assertNotIn("pending_page", disk)
            if source["keyword"] not in disk["cross_page"]["finished_pages"]:
                saved = disk["cross_page"]["parked_sources"][source["keyword"]]
                self.assertEqual(source, saved["target"])
                self.assertIn("seen_ids", saved["progress"])
            if source["tab_id"] not in self.site.tabs:
                return False
            self.closed.append(source["tab_id"])
            del self.site.tabs[source["tab_id"]]
            return True

        for mock in (patch.object(fixture.OfflineDriver, "open", open_owned),
                     patch.object(fixture.OfflineDriver, "close_idle_source", close, create=True)):
            mock.start()
            self.addCleanup(mock.stop)
        self.start({"switch_after_no_new_top": 1}, ["approved", "remaining"], ["approved"])
        self.original = self.state["tab_id"]
        self.review("approved")

    def test_resume_after_closed_parked_tab_keeps_cursor_approvals_and_provenance(self):
        self.step("evolve")
        self.assertEqual([self.original], self.closed)
        saved_plan = self.state["cross_page"]
        self.assertNotIn(fixture.QUERY, saved_plan["finished_pages"])
        self.assertEqual(2, saved_plan["parked_sources"][fixture.QUERY]["progress"]["next_index"])
        # Simulate interruption after the bridge confirmed closure but before the release flag was saved.
        disk = Checkpoint(self.root)
        del disk.state["source_tabs"][str(self.original)]["released"]
        disk.save()
        self.step("next-batch")
        self.step("build-queue")
        self.step("next-batch")
        self.step("revisit-source", "--keyword", fixture.QUERY, "--reason", "New fixture information")
        new = self.state["tab_id"]
        self.assertNotEqual(new, self.original)
        self.assertEqual(2, self.state["next_index"])
        self.assertEqual("remaining", self.step("read")["job"]["jobId"])
        candidate = self.state["cross_page"]["candidates"]["approved"]
        for observation in (candidate, candidate["jd"], candidate["job"], self.state["queue"][1]):
            self.assertEqual((self.original, new),
                             (observation["original_source_tab_id"], observation["source_tab_id"]))
        self.assertEqual([], self.contacts())

    def test_unresolved_receipt_protects_tab_until_reviewed(self):
        db = Ledger(self.root)
        state = self.state
        job = state["cross_page"]["candidates"]["approved"]["job"]
        pending = db.record(state["session_id"], job, "unknown", round_id=state["round_id"])
        disk = Checkpoint(self.root)
        disk.state["cross_page"]["candidates"]["approved"]["status"] = "unconfirmed"
        disk.save()
        self.step("evolve")
        self.assertEqual([], self.closed)
        db.review_attempt(pending["operation_id"], "failed", "Synthetic receipt resolved as a failed attempt.")
        self.step("resume")
        self.assertEqual([self.original], self.closed)
        self.assertEqual([], self.contacts())

    def test_failed_new_binding_save_keeps_parked_tab(self):
        save = Checkpoint.save
        def fail_at_binding(checkpoint, **kwargs):
            if checkpoint.state["target_page"].get("keyword") == "second" and not checkpoint.state.get("pending_page"):
                raise OSError("Fixture disk unavailable")
            return save(checkpoint, **kwargs)
        with patch.object(Checkpoint, "save", fail_at_binding), self.assertRaises(OSError):
            self.step("evolve")
        self.assertIn(self.original, self.site.tabs)
        self.assertEqual([], self.closed)
        self.assertEqual(self.original, self.state["target_page"]["tab_id"])

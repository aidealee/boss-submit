"""Offline ownership, receipt protection and cursor recovery for released search tabs."""
import unittest
from unittest.mock import patch

import test_conditional_discovery as conditional
import test_round_workflow as fixture
from ledger import Ledger
from storage import Checkpoint, write_json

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
    def test_close_response_must_be_confirmed_by_browser_inventory(self):
        bridge = BridgeTabs()
        bridge.outside = [dict(bridge.tabs[17])]
        self.assertFalse(bridge.close_idle_source(bridge.source, bridge.expected_user))
        self.assertEqual([17], bridge.closed)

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

        def close(driver, source, account, *, release_current=False):
            disk = self.state
            self.assertEqual(disk["target_page"]["tab_id"], driver.tab_id)
            self.assertEqual(driver.tab_id == source["tab_id"], release_current)
            self.assertEqual(disk["account_name"], account)
            if release_current and disk.get("pending_page"):
                self.assertFalse(any(tab.get("keyword") == disk["pending_page"]["keyword"]
                                     for tab in self.site.tabs.values() if isinstance(tab, dict)))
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

    def test_resume_after_closing_parked_tab_keeps_cursor_approvals_and_provenance(self):
        self.step("evolve")
        self.assertEqual([self.original], self.closed)
        saved_plan = self.state["cross_page"]
        self.assertNotIn(fixture.QUERY, saved_plan["finished_pages"])
        self.assertEqual(2, saved_plan["parked_sources"][fixture.QUERY]["progress"]["next_index"])
        self.assertNotIn(self.original, self.site.tabs)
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

    def test_unresolved_receipt_keeps_original_operation_without_holding_its_tab(self):
        db = Ledger(self.root)
        state = self.state
        job = state["cross_page"]["candidates"]["approved"]["job"]
        pending = db.record(state["session_id"], job, "unknown", round_id=state["round_id"])
        disk = Checkpoint(self.root)
        disk.state["cross_page"]["candidates"]["approved"]["status"] = "unconfirmed"
        disk.save()
        self.step("evolve")
        self.assertEqual([self.original], self.closed)
        self.assertEqual(pending["operation_id"], db.unresolved_round_attempts(state["round_id"])[0]["operation_id"])
        db.review_attempt(pending["operation_id"], "failed", "Synthetic receipt resolved as a failed attempt.")
        self.step("resume")
        self.assertEqual([self.original], self.closed)
        self.assertEqual([], self.contacts())

    def test_failed_source_checkpoint_prevents_both_close_and_replacement(self):
        with patch.object(Checkpoint, "save", side_effect=OSError("Fixture disk unavailable")), self.assertRaises(OSError):
            self.step("evolve")
        self.assertIn(self.original, self.site.tabs)
        self.assertEqual([], self.closed)

    def test_user_retention_is_explicit(self):
        self.step("retain-tab", "--tab-id", str(self.original))
        self.step("evolve")
        self.assertEqual([], self.closed)
        self.assertIn(self.original, self.site.tabs)
        self.step("retain-tab", "--tab-id", str(self.original), "--clear-retention")
        self.assertNotIn(self.original, self.state["retained_tab_ids"])


class SharedRecommendationTabs(unittest.TestCase):
    def test_unacknowledged_close_blocks_unrelated_search_create_even_with_spare_capacity(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock
        from source_lifecycle import before_open

        old = dict(tab_id=8, keyword="previous", url="https://www.zhipin.com/web/geek/job?query=previous",
                   session="fixture", created_in_round="round")
        lane = dict(keyword="previous", status="parked", target=old.copy())
        s = dict(round_id="round", bridge_session="fixture", account_name="account", round_plan={"parallel_pages": 3},
                 source_tabs={"8": old}, parallel={"lanes": {"previous": lane}})
        with TemporaryDirectory() as tmp, patch("parallel_lanes.close_lane", return_value=False) as close:
            flow = SimpleNamespace(s=s, root=Path(tmp), cp=Mock(), args=SimpleNamespace(daemon_url=None), log=Mock())
            with self.assertRaises(BrowserError) as hold:
                before_open(flow, visible_ids={8, 9}, owned_ids={8: {"keep": None}})
            self.assertEqual("page_limit_reached", hold.exception.code)
            self.assertEqual(1, close.call_count)
            # A user-held handoff still consumes one slot and may stay when another is free.
            before_open(flow, visible_ids={8, 9}, owned_ids={8: {"keep": "handoff"}})
            # Unbound session-owned pages also consume capacity. Unrelated browser tabs do not.
            s["round_plan"]["parallel_pages"] = 2
            with self.assertRaises(BrowserError):
                before_open(flow, visible_ids={8, 9, 10}, owned_ids={8: {"keep": "handoff"}, 10: {}})
            self.assertFalse(old.get("released"))
            close.return_value = True
            before_open(flow, visible_ids={8, 9, 10}, owned_ids={8: {}, 10: {}})
            self.assertTrue(old["released"])

    def test_saved_retired_tabs_release_independently_of_new_dispatch_and_shared_url(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock
        from source_lifecycle import cleanup

        url = "https://www.zhipin.com/web/geek/jobs"
        s = {"round_id": "round", "account_name": "account", "bridge_session": "session", "phase": "parallel_wait",
             "parallel": {"lanes": {}}, "source_tabs": {}, "subagent_wave": {"tickets": [{"tab_id": 2}]},
             "cross_page": {"candidates": {"approved": {"status": "ready", "source_url": url, "source_tab_id": 3}},
                            "unread": {}, "conflicts": {}}, "retained_tab_ids": [4]}
        for tid in range(1, 7):
            kw = "" if tid == 1 else f"@recommend/{tid}"
            src = dict(tab_id=tid, keyword=kw, url=url, session="session", created_in_round="round")
            s["source_tabs"][str(tid)] = src
            s["parallel"]["lanes"][kw] = dict(keyword=kw, target=src.copy(), status="parked")
        db = Mock()
        db.unresolved_round_attempts.return_value = [{"source_tab_id": 5, "source_url": url}]
        s["cross_page"]["conflicts"] = {"held": [{"source_tab_id": 6, "source_url": url}]}
        with TemporaryDirectory() as temp, patch("parallel_lanes.close_lane", return_value=True):
            flow = SimpleNamespace(root=Path(temp), s=s, ledger=db, cp=Mock(), args=SimpleNamespace(daemon_url=None), log=Mock())
            wave_dir = Path(temp) / "wave"
            wave_dir.mkdir()
            s["subagent_wave"]["tickets"][0]["ticket"] = str(wave_dir / "work" / "ticket.json")
            stop = wave_dir / "incident-fixture.json"
            write_json(stop, {"code": "risk_control"})
            self.assertEqual({}, cleanup(flow))
            stop.unlink()
            self.assertEqual([1, 3, 5, 6], cleanup(flow)["closed"])
            self.assertEqual("parked", s["parallel"]["lanes"][""]["status"])
            db.unresolved_round_attempts.return_value = []
            s["cross_page"]["conflicts"].clear()
            s["cross_page"]["candidates"]["approved"]["status"] = "confirmed"
            self.assertEqual({}, cleanup(flow))
            self.assertNotIn("released", s["source_tabs"]["2"])
            self.assertNotIn("released", s["source_tabs"]["4"])


class SerialRecommendationTab(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state
    review = fixture.RoundWorkflow.review
    review_card = fixture.RoundWorkflow.review_card

    @staticmethod
    def approval(key):
        result = fixture.RoundWorkflow.approval(key)
        result.update(decision="REJECT", reason=fixture.DUTIES)
        return result

    def test_parked_last_serial_tab_closes_after_save_and_reopens_only_on_explicit_revisit(self):
        self.plan["cross_page_priority"].update(keywords=[], recommendation_only=True, recommendation_replacement_limit=0)
        write_json(self.criteria, self.plan)
        self.site.pages = {"": ["observed"]}
        self.site.verified_end = False
        open_page = fixture.OfflineDriver.open

        def owned(driver, *args, **kw):
            info = open_page(driver, *args, **kw)
            driver.created_tab_id = info["tabId"]
            return info

        def close_current(driver, source, account, *, release_current):
            self.assertTrue(release_current)
            self.assertEqual((source["tab_id"], self.state["account_name"]), (driver.tab_id, account))
            parked = self.state["cross_page"]["parked_sources"][""]
            self.assertEqual(["observed"], parked["progress"]["seen_ids"])
            self.assertEqual(driver.tab_id, parked["target"]["tab_id"])
            del self.site.tabs[driver.tab_id]
            return True

        with patch.object(fixture.OfflineDriver, "open", owned), patch.object(
                fixture.OfflineDriver, "close_idle_source", close_current, create=True):
            self.step("init", "--round-plan", str(self.criteria), "--additional", "3")
            original = self.state["tab_id"]
            self.review(["observed"])
            self.assertTrue(self.state["source_tabs"][str(original)]["released"])
            self.assertIsNone(self.state["tab_id"])
            self.assertEqual([], self.state["cross_page"]["finished_pages"])
            self.step("resume")
            self.assertEqual({}, self.site.tabs)
            self.step("revisit-source", "--keyword", "", "--reason", "Fresh local evidence")
            self.assertNotEqual(original, self.state["tab_id"])
            self.assertEqual(["observed"], self.state["seen_ids"])
            self.assertEqual("rejected", self.state["jd_reviews"]["observed"]["status"])

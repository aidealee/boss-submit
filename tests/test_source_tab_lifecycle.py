"""Offline bridge ownership and cursor checks for completed source tabs."""
import unittest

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

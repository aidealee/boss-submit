"""Prove interrupted navigation and cleanup boundaries using the ordinary WebBridge protocol offline."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from browser import Browser, BrowserError
from parallel_lanes import close_lane, prepare_lane, recheck_lane_safety
from test_parallel_discovery import OfflineBridge


class LaneBinding(unittest.TestCase):
    def setUp(self):
        self.site = OfflineBridge()
        self.params = dict(profile={"location_mode": "any"}, plan={}, filters=[],
                           session="boss-submit-fixture", round_id="fixture-round", account="fixture-user")
        self.close_params = {k: self.params[k] for k in ("session", "round_id", "account")}
        for stub in (patch("browser.load_local_plan", return_value=(self.site.plan, "fixtureDOM")),
                     patch.object(Browser, "_native_witness", return_value=True),
                     patch.object(Browser, "_request", lambda driver, *a, **k: self.site.request(driver, *a, **k)),
                     patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("Offline only"))):
            stub.start()
            self.addCleanup(stub.stop)

    def test_lost_navigate_reply_adopts_only_new_owned_page_with_saved_route(self):
        lane, disk = {"keyword": "alpha"}, []
        def save(data):
            disk.append(deepcopy(data))
        original = self.site.request
        def lost(driver, route, payload=None, timeout=None):
            response = original(driver, route, payload, timeout)
            if payload and payload["action"] == "navigate":
                raise OSError("Lost navigation acknowledgement")
            return response
        with patch.object(self.site, "request", lost), self.assertRaises(BrowserError):
            prepare_lane(lane, **self.params, checkpoint=save)
        self.assertNotIn("tab_id", disk[-1]["opening"])
        count = len(self.site.tabs)
        target = prepare_lane(disk[-1], **self.params)
        self.assertEqual(count, len(self.site.tabs))
        self.assertEqual(self.params["round_id"], target["created_in_round"])

    def test_borrowed_partial_filter_reuses_original_without_claiming_ownership(self):
        required = [{"group": "Field", "value": "selected", "query_key": "option"}]
        self.params["filters"] = required
        lane = {"keyword": "alpha"}
        base = "https://www.zhipin.com/web/geek/job?query=alpha"
        tid = self.site.user_tab
        self.site.tabs[tid]["url"] = base
        # The synthetic DOM requires a session attachment for its explicit evaluate.
        # Decorate its metadata to represent a user-owned tab attached by this session.
        self.site.owner[tid] = self.params["session"]
        original = self.site.request
        def borrowed(driver, route, payload=None, timeout=None):
            reply = original(driver, route, payload, timeout)
            if payload and payload["action"] in {"list_tabs", "list_browser_tabs"}:
                for tab in reply["data"]["tabs"]:
                    if tab["tabId"] == tid:
                        tab["borrowed"] = True
            return reply
        lane["pending_filter"] = dict(tabId=tid, borrowed=True, base_url=base,
                                      applied_filters=required, account_name=self.params["account"])
        with patch.object(self.site, "request", borrowed):
            target = prepare_lane(lane, **self.params)
        self.assertEqual(tid, target["tab_id"])
        self.assertTrue(target["borrowed"])
        self.assertNotIn("created_in_round", target)
        self.assertFalse(close_lane(lane, **self.close_params))
        self.assertEqual([tid], list(self.site.tabs))

    def test_protected_tab_is_not_closed_even_with_an_initial_ownership_record(self):
        lane = {"keyword": "alpha"}
        target = prepare_lane(lane, **self.params)
        tid = target["tab_id"]
        # A marked user handoff is protected even if created by this task.
        self.site.tabs[tid]["active"] = True
        self.site.marked[tid] = "handoff"
        self.assertFalse(close_lane(lane, **self.close_params))
        del self.site.marked[tid]
        self.site.owner[tid] = "other-session"
        self.assertFalse(close_lane(lane, **self.close_params))
        self.site.owner[tid] = self.params["session"]
        self.assertFalse(close_lane(lane, **self.close_params))  # Still user foreground.
        self.site.tabs[tid]["active"] = False
        self.assertTrue(close_lane(lane, **self.close_params))
        self.assertIn(self.site.user_tab, self.site.tabs)

    def test_stale_or_challenged_incident_is_never_reopened_for_safety_recheck(self):
        lane = {"keyword": "alpha"}
        target = prepare_lane(lane, **self.params)
        self.site.tabs[target["tab_id"]]["url"] = "https://www.zhipin.com/verify/"
        with self.assertRaisesRegex(BrowserError, "验证"):
            recheck_lane_safety(lane, **self.params)
        del self.site.tabs[target["tab_id"]]
        with self.assertRaisesRegex(BrowserError, "原异常标签"):
            recheck_lane_safety(lane, **self.params)
        self.assertEqual([self.site.user_tab], list(self.site.tabs))

    def test_missing_or_unbound_incident_rechecks_live_account_without_adopting_the_witness(self):
        lane = {"keyword": "alpha"}
        target = prepare_lane(lane, **self.params)
        tid = target["tab_id"]
        self.site.owner.pop(tid)  # Still visible, no longer bound to this session.
        witness = self.site.tabs[self.site.user_tab]
        witness["url"] = "https://www.zhipin.com/web/geek/job?query=beta"
        dom = self.site.dom
        def missing_old_account(tab_id, *args):
            result = dom(tab_id, *args)
            return dict(result, user="") if tab_id == tid else result
        with patch.object(self.site, "dom", side_effect=missing_old_account):
            page = recheck_lane_safety(lane, **self.params, incident_code="risk_control")
        self.assertEqual((self.site.user_tab, self.params["account"]), (page["tabId"], page["user"]))
        self.assertEqual(tid, lane["target"]["tab_id"])
        self.assertEqual([], self.site.closed)
        self.assertEqual([], self.site.contacts)
        del self.site.tabs[tid]
        for account, code in (("different", "account_mismatch"), ("", "account_unverified")):
            with self.subTest(account=account), patch.object(
                    self.site, "dom", side_effect=lambda *args: dict(dom(*args), user=account)
            ), self.assertRaises(BrowserError) as error:
                recheck_lane_safety(lane, **self.params, incident_code="risk_control")
            self.assertEqual(code, error.exception.code)
        self.site.tabs[tid + 1] = dict(tabId=tid + 1, active=False, url="https://www.zhipin.com/verify/")
        with self.assertRaises(BrowserError) as still_blocked:
            recheck_lane_safety(lane, **self.params, incident_code="risk_control")
        self.assertEqual("risk_control", still_blocked.exception.code)

    def test_multiple_foreground_witnesses_must_all_verify_the_same_account(self):
        self.site.tabs[self.site.user_tab]["url"] = "https://www.zhipin.com/web/geek/job?query=alpha"
        second = self.site.user_tab + 1
        self.site.tabs[second] = dict(tabId=second, active=True, url="https://www.zhipin.com/web/geek/job?query=beta")
        driver = Browser()
        driver.expected_user = self.params["account"]
        self.assertEqual(self.params["account"], driver.verify_current_account()["user"])
        original = self.site.dom
        def changed(tid, *args):
            result = original(tid, *args)
            return dict(result, user="another") if tid == second else result
        with patch.object(self.site, "dom", side_effect=changed), self.assertRaises(BrowserError) as err:
            driver.verify_current_account()
        self.assertEqual("account_mismatch", err.exception.code)
        self.assertIsNone(driver.tab_id)

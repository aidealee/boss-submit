"""Exercise discarded, never-bound recommendations through native Kimi fixtures."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from browser import BrowserError
from ledger import Ledger
from storage import Checkpoint, write_json
import test_safe_slot_rotation as rotation


class FailedSourcePreparation(unittest.TestCase):
    setUp = rotation.SlotRotation.setUp
    step = rotation.SlotRotation.step
    state = rotation.SlotRotation.state
    worker = rotation.SlotRotation.worker
    review = rotation.SlotRotation.review
    register = rotation.SlotRotation.register
    start = rotation.SlotRotation.start
    cycle = rotation.SlotRotation.cycle
    drain = rotation.SlotRotation.drain
    native_lifecycle = rotation.SlotRotation.native_lifecycle

    def unfinished_segment(self):
        self.native_lifecycle()
        ids = [[str(n)] for n in range(9)]
        tickets = self.start(ids[:3], replacements=ids[3:], stalled=range(9),
                             replacement_limit=6, goal=15)
        old = {t["tab_id"] for t in tickets}
        self.drain(tickets)
        self.assertEqual(old, set(self.step("recheck-source-slots")["verified_closed_tab_ids"]))
        self.soft_missing = self.bridge.next_tab
        self.bridge.plan["timing"]["page_ready_seconds"] = 0.03
        self.bridge.plan["timing"]["panel_poll_seconds"] = 0.005
        original = self.bridge.dom.side_effect

        def no_account(tid, op, args):
            result = original(tid, op, args)
            if tid == self.soft_missing and op == "filter_state":
                result["user"] = ""
                result["states"] = [{"state":"missing"} for _ in args["filters"]]
            return result

        self.bridge.dom.side_effect = no_account
        new = self.step("subagent-dispatch")
        self.wave = new["wave_id"]
        self.assertEqual({2,3}, {t["slot"] for t in new["tickets"]})
        self.drain(new["tickets"])
        s = self.state
        self.key, self.prior = next((k,v) for k,v in s["parallel"]["lanes"].items()
                                     if (v.get("opening") or {}).get("tab_id") == self.soft_missing)
        self.active_segment = {t["tab_id"] for t in new["tickets"]} | {self.soft_missing}
        self.assertEqual("parallel_wait",s["phase"])
        self.assertEqual("account_unverified",self.prior["code"])
        self.assertEqual(self.soft_missing,self.prior["pending_filter"]["tabId"])
        self.assertEqual(self.active_segment, set(self.bridge.tabs) - {self.bridge.user_tab})
        self.assertTrue(str(self.soft_missing) not in s["source_tabs"])
        self.assertEqual(1, self.finishes)
        self.only_inventory = True
        self.calls.clear()
        return self.soft_missing

    def test_no_account_on_exact_new_temporary_tab_does_not_block_native_group_finish(self):
        tid = self.unfinished_segment()
        before = deepcopy(self.state["jd_reviews"])
        answer = self.step("recheck-source-slots")
        self.assertEqual(self.active_segment, set(answer["verified_closed_tab_ids"]))
        self.assertEqual(tid, answer["verified_abandoned_opening_tab_id"])
        self.assertEqual(2, self.finishes)
        lane = self.state["parallel"]["lanes"][self.key]
        self.assertNotIn("opening",lane)
        self.assertNotIn("pending_filter",lane)
        self.assertEqual(self.prior["opening"],lane["failed_openings_closed"][0]["opening"])
        self.assertEqual(self.prior["pending_filter"],lane["failed_openings_closed"][0]["filter"])
        self.assertNotIn(str(tid),self.state["source_tabs"])
        self.assertIsNone(lane.get("target"))
        self.assertEqual(before,self.state["jd_reviews"])
        self.assertEqual({"list_tabs","list_browser_tabs","finish_browser_work"}, set(self.calls))
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.only_inventory = False
        refill = self.step("subagent-dispatch")["tickets"]
        self.assertEqual({1,2,3},{t["slot"] for t in refill})
        self.assertEqual(3,len(set(self.bridge.tabs)-{self.bridge.user_tab}))
        self.assertFalse(self.active_segment & {t["tab_id"] for t in refill})
        self.assertFalse(self.bridge.contacts)

    def test_new_native_keep_or_account_conflict_preserves_markers(self):
        tid = self.unfinished_segment()
        self.bridge.marked[tid] = "deliverable"
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        del self.bridge.marked[tid]
        cp = Checkpoint(self.root)
        peer = next(l for l in cp.state["parallel"]["lanes"].values()
                    if (l.get("target") or {}).get("tab_id") in self.active_segment - {tid})
        peer["account_name"] = "another fixture account"
        cp.save(refresh_views=False)
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        self.assertEqual(1,self.finishes)
        self.assertTrue(self.active_segment <= self.bridge.tabs.keys())
        self.assertFalse(self.bridge.contacts)

    def test_unknown_unregistered_native_page_or_wrong_original_ownership_never_finishes(self):
        tid = self.unfinished_segment()
        other = self.bridge.next_tab + 20
        self.bridge.tabs[other] = dict(tabId=other,url=self.bridge.tabs[tid]["url"],active=False)
        self.bridge.owner[other] = self.state["bridge_session"]
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        del self.bridge.tabs[other]
        cp = Checkpoint(self.root)
        cp.state["parallel"]["lanes"][self.key]["opening"]["before"].append(tid)
        cp.save(refresh_views=False)
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual(1,self.finishes)
        self.assertFalse(self.bridge.contacts)

    def test_real_challenge_blocks_release_without_moving_any_tab(self):
        tid = self.unfinished_segment()
        self.bridge.tabs[tid]["url"] = "https://www.zhipin.com/web/user/safe"
        answer = self.step("recheck-source-slots")
        self.assertEqual("auth_fail",answer["code"])
        self.assertIn(tid,self.bridge.tabs)
        self.assertEqual(1,self.finishes)
        self.assertIn("opening",self.state["parallel"]["lanes"][self.key])
        self.assertNotIn("finish_browser_work",self.calls)
        self.assertFalse(self.bridge.contacts)

    def test_late_keep_only_releases_confirmed_registered_peers_not_unfinished_slot(self):
        tid = self.unfinished_segment()
        self.late_keep = tid
        ans = self.step("recheck-source-slots")
        self.assertEqual(self.active_segment - {tid},set(ans["verified_closed_tab_ids"]))
        self.assertNotIn("verified_abandoned_opening_tab_id",ans)
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        self.assertIn(tid,self.bridge.tabs)
        self.assertEqual("handoff",self.bridge.marked[tid])
        self.assertEqual(2,self.finishes)
        self.assertFalse(self.bridge.contacts)

    def test_failure_after_native_action_does_not_retry_or_record_capacity(self):
        tid = self.unfinished_segment()
        self.hide_receipt = True
        first = self.step("recheck-source-slots")
        self.assertEqual([],first["verified_closed_tab_ids"])
        self.assertEqual(2,self.finishes)
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        self.hide_receipt = False
        second = self.step("recheck-source-slots")
        self.assertEqual([],second["verified_closed_tab_ids"])
        self.assertEqual(2,self.finishes)
        self.assertNotIn("acknowledged",self.state["parallel"]["slot_cleanup"])
        self.assertEqual(tid,self.state["parallel"]["slot_cleanup"]["failed_preparation"]["tab_id"])
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        self.assertFalse(self.bridge.contacts)

    def test_acknowledged_finish_then_interrupted_inventory_resumes_without_repeating_finish(self):
        tid = self.unfinished_segment()
        import parallel_coordinator as coordinator
        real = coordinator._slot_snapshot
        def lose_after_finish(*args, **kwargs):
            if kwargs.get("after_finish"):
                raise BrowserError("bridge_error","simulated post-finish inventory timeout")
            return real(*args, **kwargs)
        with patch.object(coordinator,"_slot_snapshot",side_effect=lose_after_finish):
            self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertTrue(self.state["parallel"]["slot_cleanup"]["acknowledged"])
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        resumed = self.step("recheck-source-slots")
        self.assertEqual(self.active_segment,set(resumed["verified_closed_tab_ids"]))
        self.assertEqual(tid,resumed["verified_abandoned_opening_tab_id"])
        self.assertEqual(2,self.finishes)
        self.assertFalse(self.bridge.contacts)

    def test_unresolved_send_or_saved_platform_stop_prevents_new_finish(self):
        tid = self.unfinished_segment()
        with patch.object(Ledger,"unresolved_round_attempts",return_value=[{"operation_id":"fixture-op"}]):
            self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        write_json(self.root / "batch_delivery_stop.json", {"code":"daily_limit","detail":"fixture native gate"})
        self.step("recheck-source-slots")
        self.assertEqual(1,self.finishes)
        self.assertIn(tid,self.bridge.tabs)
        self.assertEqual(self.prior,self.state["parallel"]["lanes"][self.key])
        self.assertFalse(self.bridge.contacts)

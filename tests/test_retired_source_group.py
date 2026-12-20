"""A zero-yield replacement is part of its task segment, not a new source grant."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from browser import BrowserError
from ledger import Ledger
from storage import Checkpoint
import parallel_coordinator as coordinator
import test_safe_slot_rotation as rotation


class RetiredSourceGroup(unittest.TestCase):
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

    def retired_segment(self):
        self.native_lifecycle()
        tickets = self.start([["a"],["b"],["c"]], replacements=[["a"],["fresh-b"],["fresh-c"],["b-again"],["c-again"]],
                             stalled=range(8), goal=20)
        self.drain(tickets)
        self.assertEqual({t["tab_id"] for t in tickets},set(self.step("recheck-source-slots")["verified_closed_tab_ids"]))
        fresh = self.step("subagent-dispatch")
        self.wave = fresh["wave_id"]
        self.assertEqual({1,2,3},{t["slot"] for t in fresh["tickets"]})
        self.drain(fresh["tickets"])
        s = self.state
        self.retired = next(t for t in fresh["tickets"] if t["slot"] == 1)
        self.peers = {t["tab_id"] for t in fresh["tickets"] if t["slot"] != 1}
        self.current = set(self.peers) | {self.retired["tab_id"]}
        self.key = self.retired["keyword"]
        self.tid = self.retired["tab_id"]
        self.assertEqual("parallel_wait",s["phase"])
        self.assertEqual(self.peers,set(coordinator._rotation_parents(s)))
        self.assertEqual([],coordinator._replacement_parents(s))
        self.assertEqual(0,s["parallel"]["lanes"][self.key]["global_new_count"])
        self.assertNotIn(self.key,s["cross_page"]["recommendation_successors"])
        self.assertEqual(1,self.finishes)
        self.calls.clear()
        self.only_inventory=True

    def assert_no_contact(self):
        self.assertFalse(self.bridge.contacts)
        self.assertEqual(0,Ledger(self.root,readonly=True).cumulative_success())

    def test_retired_replaceable_policy_stays_the_same_and_two_planned_successors_refill(self):
        self.retired_segment()
        old=self.state
        answer=self.step("recheck-source-slots")
        self.assertEqual(self.current,set(answer["verified_closed_tab_ids"]))
        self.assertEqual(2,self.finishes)
        self.assertEqual({"list_tabs","list_browser_tabs","finish_browser_work"},set(self.calls))
        self.assertEqual([self.tid],self.state["parallel"]["slot_cleanup"]["retired_source_tab_ids"])
        self.assertTrue(self.state["source_tabs"][str(self.tid)]["released"])
        self.assertEqual(old["jd_reviews"],self.state["jd_reviews"])
        self.assertEqual(old["cross_page"]["recommendation_source_count"],self.state["cross_page"]["recommendation_source_count"])
        self.assertEqual(old["cross_page"]["recommendation_successors"],self.state["cross_page"]["recommendation_successors"])
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.only_inventory=False
        refilled=self.step("subagent-dispatch")["tickets"]
        self.assertEqual({2,3},{t["slot"] for t in refilled})
        self.assertNotIn(self.key,self.state["cross_page"]["recommendation_successors"])
        self.assertEqual(old["cross_page"]["recommendation_source_count"],self.state["cross_page"]["recommendation_source_count"])
        self.assert_no_contact()

    def test_missing_guard_other_account_and_borrowed_never_join_group(self):
        self.retired_segment()
        saved=deepcopy(self.state)
        for label in ("guard","account","borrowed","protected","newly_eligible"):
            with self.subTest(label=label):
                cp=Checkpoint(self.root)
                cp.state.update(deepcopy(saved))
                s=cp.state
                lane=s["parallel"]["lanes"][self.key]
                if label=="guard":
                    lane["guarded_park_work"]="prior-segment"
                elif label=="account":
                    lane["account_name"]="different fixture account"
                elif label=="borrowed":
                    del self.bridge.owner[self.tid]
                    self.bridge.attached.setdefault(s["bridge_session"],set()).add(self.tid)
                elif label=="protected":
                    s["retained_tab_ids"]=[self.tid]
                else:
                    s["cross_page"]["recommendation_replacement_limit"]=20
                cp.save(refresh_views=False)
                result=self.step("recheck-source-slots")
                self.assertEqual([],result["verified_closed_tab_ids"])
                self.assertIn(self.tid,self.bridge.tabs)
                self.assertEqual(1,self.finishes)
                if label=="borrowed":
                    self.bridge.attached[s["bridge_session"]].remove(self.tid)
                    self.bridge.owner[self.tid]=s["bridge_session"]
        self.assert_no_contact()

    def test_foreground_and_native_kept_retired_page_are_not_touched(self):
        self.retired_segment()
        self.bridge.tabs[self.tid]["active"]=True
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.bridge.tabs[self.tid]["active"]=False
        self.bridge.marked[self.tid]="deliverable"
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual(1,self.finishes)
        self.assertNotIn("finish_browser_work",self.calls)
        self.assert_no_contact()

    def test_keep_after_last_inventory_is_native_protected_and_not_counted_closed(self):
        self.retired_segment()
        self.late_keep=self.tid
        answer=self.step("recheck-source-slots")
        self.assertEqual(self.peers,set(answer["verified_closed_tab_ids"]))
        self.assertFalse(self.state["source_tabs"][str(self.tid)].get("released"))
        self.assertEqual("handoff",self.bridge.marked[self.tid])
        self.assertIn(self.tid,self.bridge.tabs)
        self.assertEqual(2,self.finishes)
        self.assert_no_contact()

    def test_acknowledged_group_close_resumes_absence_proof_without_repeating(self):
        self.retired_segment()
        real=coordinator._slot_snapshot
        def missing_postproof(*args,**kwargs):
            if kwargs.get("after_finish"):
                raise BrowserError("bridge_error","fixture delayed browser inventory")
            return real(*args,**kwargs)
        with patch.object(coordinator,"_slot_snapshot",side_effect=missing_postproof):
            self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertFalse(self.state["source_tabs"][str(self.tid)].get("released"))
        self.assertTrue(self.state["parallel"]["slot_cleanup"]["acknowledged"])
        self.assertEqual(self.current,set(self.step("recheck-source-slots")["verified_closed_tab_ids"]))
        self.assertTrue(self.state["source_tabs"][str(self.tid)]["released"])
        self.assertEqual(2,self.finishes)
        self.assert_no_contact()

    def test_active_real_challenge_still_blocks_group_finish(self):
        self.retired_segment()
        self.bridge.tabs[self.tid]["url"]="https://www.zhipin.com/web/user/safe"
        answer=self.step("recheck-source-slots")
        self.assertEqual("auth_fail",answer["code"])
        self.assertEqual(1,self.finishes)
        self.assertIn(self.tid,self.bridge.tabs)
        self.assertFalse(self.state["source_tabs"][str(self.tid)].get("released"))
        self.assert_no_contact()

    def test_unacknowledged_native_finish_cannot_release_retired_or_be_replayed(self):
        self.retired_segment()
        self.hide_receipt=True
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertFalse(self.state["source_tabs"][str(self.tid)].get("released"))
        self.assertNotIn("acknowledged",self.state["parallel"]["slot_cleanup"])
        self.hide_receipt=False
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual(2,self.finishes)
        self.assertFalse(self.state["source_tabs"][str(self.tid)].get("released"))
        self.assert_no_contact()

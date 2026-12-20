"""Native same-round recovery from a single deliberately retained saved-detail visit."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from ledger import Ledger
from scripts.serial_loop import parser
from storage import Checkpoint, read_json, write_json
import test_safe_slot_rotation as fixture
from workflow import Workflow


class SavedDetailSlotRotation(unittest.TestCase):
    setUp = fixture.SlotRotation.setUp
    step = fixture.SlotRotation.step
    state = fixture.SlotRotation.state
    worker = fixture.SlotRotation.worker
    review = fixture.SlotRotation.review
    register = fixture.SlotRotation.register
    start = fixture.SlotRotation.start
    cycle = fixture.SlotRotation.cycle
    drain = fixture.SlotRotation.drain
    native_lifecycle = fixture.SlotRotation.native_lifecycle
    stuck = fixture.SlotRotation.stuck

    def held_detail(self, *, stall_successors=False):
        old=self.stuck(stall_successors=stall_successors)
        cp=Checkpoint(self.root)
        s=cp.state
        scope=s["cross_page"]
        keyword=next(k for k,v in scope["recommendation_successors"].items() if v=="@recommend/6")
        lane=s["parallel"]["lanes"][keyword]
        self.old_chat=tid=lane["target"]["tab_id"]  # fixture marker supports any exact managed tab
        old=[tid,*(t for t in old if t!=tid)]
        self.allow_mark=True
        src=s["source_tabs"][str(tid)]
        old_child=scope["recommendation_successors"].pop(keyword)
        del s["parallel"]["lanes"][old_child]
        scope["recommendation_source_count"]-=1
        self.assertEqual(src,lane["target"])
        self.assertEqual(s["work_id"],lane["bound_work_id"])
        lane.update(status="parked",code="wrong_landing",reason="Synthetic retained saved-detail visit.")
        key="archived-detail-fixture"
        op="retained-saved-detail-original-op"
        url=f"https://www.zhipin.com/job_detail/{key}.html"
        self.url,self.op,self.job_id=url,op,key
        self.bridge.tabs[tid]["url"]=url
        job=dict(jobId=key,title="Example archived position",company="Example employer",href=url,
                 recheck_detail_url=url,source_url=src["url"],source_tab_id=tid)
        scope["candidates"][key]={"job":deepcopy(job),"operation_id":op,"status":"unconfirmed",
                                  "source_tab_id":tid,"source_url":src["url"],"keyword":keyword,
                                  "account_name":s["account_name"],"bridge_session":s["bridge_session"]}
        s["results"]=[dict(jobId=key,operation_id=op,status="unknown",decision="APPROVE")]
        cp.save(refresh_views=False)
        flow=Workflow(self.root,parser().parse_args(["--step","status","--work-dir",str(self.root)]))
        flow.checkpoint_saved_visit(job,True)
        self.assertTrue(flow.saved_visit(tid))
        Ledger(self.root).record(s["session_id"],job,"unknown","APPROVE",
            operation_id=op,round_id=s["round_id"],account_name=s["account_name"],
            receipt={"status":"unknown","evidence_kind":"contact_transition"},
            detail="Offline fixture: button state is not proof of delivery.")
        self.calls.clear()
        return old

    def test_native_finish_only_releases_independent_idle_lists_then_rebinds_their_slots(self):
        old=self.held_detail()
        before=self.state
        original_visits=deepcopy(before["saved_detail_visits"])
        original_results=deepcopy(before["results"])
        ledger=Ledger(self.root,readonly=True)
        original=ledger.unresolved_round_attempts(before["round_id"])
        with patch("browser.Browser._visit_saved_detail",side_effect=AssertionError("must never visit original")):
            answer=self.step("recheck-source-slots")
        self.assertEqual(sorted(old[1:]),answer["verified_closed_tab_ids"])
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertLess(self.calls.index("mark_tab"),self.calls.index("finish_browser_work"))
        after_finish=self.calls[self.calls.index("finish_browser_work")+1:]
        self.assertEqual(["list_tabs","list_browser_tabs"]*2,after_finish[-4:])
        self.assertNotIn("close_tab",self.calls)
        self.assertNotIn("attach_tab",self.calls)
        self.assertNotIn("navigate",self.calls)
        self.assertIn(old[0],self.bridge.tabs)
        self.assertEqual(self.url,self.bridge.tabs[old[0]]["url"])
        self.assertEqual("handoff",self.bridge.marked[old[0]])
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertEqual(original_visits,self.state["saved_detail_visits"])
        self.assertEqual(original_results,self.state["results"])
        self.assertEqual(original,ledger.unresolved_round_attempts(before["round_id"]))
        self.assertIsNone(ledger.get_operation(self.op+"/review"))
        self.assertEqual(0,ledger.confirmed_round_success(before["round_id"]))
        slots={lane["agent_slot"] for lane in self.state["parallel"]["lanes"].values()
               if (lane.get("target") or {}).get("tab_id") in old[1:]}
        self.only_inventory=False
        issued=self.step("subagent-dispatch")
        self.assertEqual(slots,{t["slot"] for t in issued["tickets"]})
        self.assertNotIn(old[0],{t["tab_id"] for t in issued["tickets"]})
        self.assertEqual(original_visits,self.state["saved_detail_visits"])
        self.assertFalse(self.bridge.contacts)

    def test_an_operation_mismatch_url_mismatch_or_prior_unowned_mark_never_finishes(self):
        old=self.held_detail()
        cp=Checkpoint(self.root)
        saved=cp.state["cross_page"]["candidates"][self.job_id]
        saved["operation_id"]="not-this-original-operation"
        cp.save(refresh_views=False)
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["candidates"][self.job_id]["operation_id"]=self.op
        cp.save(refresh_views=False)
        self.bridge.tabs[old[0]]["url"]="https://www.zhipin.com/job_detail/unrelated.html"
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.bridge.tabs[old[0]]["url"]=self.url
        self.bridge.marked[old[0]]="handoff"
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual((0,0),(self.marks,self.finishes))
        self.assertTrue(set(old)<=self.bridge.tabs.keys())

    def test_one_extra_pending_operation_or_unrelated_protected_list_blocks_finish(self):
        old=self.held_detail()
        self.bridge.marked[old[1]]="deliverable"
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.bridge.marked.pop(old[1])
        s=self.state
        Ledger(self.root).record(s["session_id"],{"jobId":"another-unknown"},"unknown","APPROVE",
                                 operation_id="other-pending",round_id=s["round_id"],account_name=s["account_name"])
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual((0,0),(self.marks,self.finishes))
        self.assertFalse(self.bridge.contacts)

    def test_missing_live_mark_between_mark_acknowledgement_and_finish_does_not_retry(self):
        old=self.held_detail()
        original=self.bridge.request

        def before_finish(driver,route,payload=None,timeout=None):
            if payload and payload.get("action")=="list_tabs" and self.marks:
                self.bridge.marked.pop(old[0],None)
            return original(driver,route,payload,timeout)

        with patch.object(self.bridge,"request",side_effect=before_finish):
            once=self.step("recheck-source-slots")
            twice=self.step("recheck-source-slots")
        self.assertEqual([],once["verified_closed_tab_ids"])
        self.assertEqual([],twice["verified_closed_tab_ids"])
        self.assertEqual((1,0),(self.marks,self.finishes))
        self.assertTrue(set(old)<=self.bridge.tabs.keys())

    def test_missing_post_finish_protected_mark_stays_unreleased_after_restart(self):
        old=self.held_detail()
        original=self.bridge.request

        def after_finish(driver,route,payload=None,timeout=None):
            if payload and payload.get("action")=="list_tabs" and self.finishes:
                self.bridge.marked.pop(old[0],None)
            return original(driver,route,payload,timeout)

        with patch.object(self.bridge,"request",side_effect=after_finish):
            once=self.step("recheck-source-slots")
            twice=self.step("recheck-source-slots")
        self.assertEqual([],once["verified_closed_tab_ids"])
        self.assertEqual([],twice["verified_closed_tab_ids"])
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertIn(old[0],self.bridge.tabs)
        self.assertTrue(set(old[1:]).isdisjoint(self.bridge.tabs))
        self.assertFalse(any(self.state["source_tabs"][str(t)].get("released") for t in old))

    def test_next_segment_uses_same_existing_handoff_without_touching_original(self):
        old=self.held_detail(stall_successors=True)
        self.assertEqual(sorted(old[1:]),self.step("recheck-source-slots")["verified_closed_tab_ids"])
        saved=deepcopy(self.state["parallel"]["slot_chat_handoff"])
        self.only_inventory=False
        issued=self.step("subagent-dispatch")
        self.wave=issued["wave_id"]
        self.register(issued,[f"fixture-child-{i}" for i in range(1,len(issued["tickets"])+1)])
        pages={t["tab_id"] for t in issued["tickets"]}
        self.assertEqual(2,len(pages))
        self.drain(issued["tickets"])
        self.only_inventory=True
        self.calls.clear()
        self.hide_handoff_receipt=True
        answer=self.step("recheck-source-slots")
        self.assertEqual(sorted(pages),answer["verified_closed_tab_ids"])
        self.assertEqual((1,2),(self.marks,self.finishes))
        self.assertNotIn("mark_tab",self.calls)
        self.assertEqual(saved,self.state["parallel"]["slot_chat_handoff"])
        self.assertEqual("handoff",self.bridge.marked[old[0]])
        self.assertIn(old[0],self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)

    def test_explicit_active_platform_stop_cannot_be_converted_to_slot_availability(self):
        old=self.held_detail()
        marker={"code":"risk_control","detail":"Synthetic platform verification."}
        write_json(self.root/"batch_delivery_stop.json",marker)
        halted=self.step("recheck-source-slots")
        self.assertEqual([],halted.get("verified_closed_tab_ids",[]))
        self.assertEqual("risk_control",halted["code"])
        self.assertEqual(marker,read_json(self.root/"batch_delivery_stop.json"))
        self.assertEqual((0,0),(self.marks,self.finishes))
        self.assertTrue(set(old)<=self.bridge.tabs.keys())
        self.assertFalse(self.bridge.contacts)


if __name__=="__main__":
    unittest.main()

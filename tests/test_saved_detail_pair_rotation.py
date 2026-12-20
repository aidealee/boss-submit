"""Two independent saved-detail holds must consume two physical recommendation slots."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from ledger import Ledger
from scripts.serial_loop import parser
from storage import Checkpoint, write_json
from workflow import Workflow
import test_saved_detail_slot_rotation as fixtures


class SavedDetailPairRotation(unittest.TestCase):
    setUp = fixtures.SavedDetailSlotRotation.setUp
    step = fixtures.SavedDetailSlotRotation.step
    state = fixtures.SavedDetailSlotRotation.state
    worker = fixtures.SavedDetailSlotRotation.worker
    review = fixtures.SavedDetailSlotRotation.review
    register = fixtures.SavedDetailSlotRotation.register
    start = fixtures.SavedDetailSlotRotation.start
    cycle = fixtures.SavedDetailSlotRotation.cycle
    drain = fixtures.SavedDetailSlotRotation.drain
    native_lifecycle = fixtures.SavedDetailSlotRotation.native_lifecycle
    stuck = fixtures.SavedDetailSlotRotation.stuck
    held_detail = fixtures.SavedDetailSlotRotation.held_detail

    def add_hold(self,tid,number):
        cp=Checkpoint(self.root)
        s=cp.state
        scope=s["cross_page"]
        pool=s["parallel"]
        src=s["source_tabs"][str(tid)]
        keyword=src.get("keyword") or ""
        lane=pool["lanes"][keyword]
        self.assertEqual(src,lane["target"])
        guarded=lane.get("bound_work_id") or lane.get("guarded_park_work")
        self.assertEqual(s["work_id"],guarded)
        lane.setdefault("bound_work_id",guarded)
        self.assertEqual("coverage_unverified",lane["code"])
        successor=scope["recommendation_successors"].pop(keyword)
        # The fixture pre-created successors for both paused lists. Remove
        # this reservation from scheduling without compacting later IDs:
        # only the other reserved successor has an actually released parent.
        pool["lanes"][successor]["code"]="wrong_landing"
        lane.update(status="parked",code="wrong_landing",reason="Synthetic distinct retained archived detail.")
        key=f"archived-second-example-{number}"
        op=f"retained-second-original-op-{number}"
        url=f"https://www.zhipin.com/job_detail/{key}.html"
        self.bridge.tabs[tid]["url"]=url
        job=dict(jobId=key,title="Distinct example position",company="Distinct example employer",href=url,
                 recheck_detail_url=url,source_url=src["url"],source_tab_id=tid)
        scope["candidates"][key]={"job":deepcopy(job),"operation_id":op,"status":"unconfirmed",
                                  "source_tab_id":tid,"source_url":src["url"],"keyword":keyword,
                                  "account_name":s["account_name"],"bridge_session":s["bridge_session"]}
        s["results"].append(dict(jobId=key,operation_id=op,status="unknown",decision="APPROVE"))
        cp.save(refresh_views=False)
        flow=Workflow(self.root,parser().parse_args(["--step","status","--work-dir",str(self.root)]))
        flow.checkpoint_saved_visit(job,True)
        self.assertTrue(flow.saved_visit(tid))
        Ledger(self.root).record(s["session_id"],job,"unknown","APPROVE",
            operation_id=op,round_id=s["round_id"],account_name=s["account_name"],
            receipt={"status":"unknown","evidence_kind":"contact_transition"},
            detail="Offline fixture: changed contact state, no delivery receipt.")
        return key,op,url

    def issue_replacements(self):
        self.only_inventory=False
        issued=self.step("subagent-dispatch")
        self.wave=issued["wave_id"]
        if issued["next"] == "subagent-register":
            path=self.root/"native-pair-registry.json"
            write_json(path,{"wave_id":self.wave,"agents":[
                {"slot":t["slot"],"agent_id":t.get("agent_id") or f"fixture-child-{t['slot']}"}
                for t in issued["tickets"]]})
            self.step("subagent-register","--agents-file",str(path))
        else:
            self.assertEqual("subagent-pump",issued["next"])
        return issued

    def native_pair_marks(self,allowed):
        native=self.bridge.request
        seen=[]
        def individual_mark(driver,route,payload=None,timeout=None):
            if payload and payload.get("action")=="mark_tab":
                tid=payload["args"]["tabId"]
                self.assertIn(tid,allowed)
                self.assertNotIn(tid,seen)
                seen.append(tid)
                recorded=self.state["parallel"]["slot_saved_detail_handoffs"][str(tid)]
                self.assertEqual((self.work,False),(recorded["work"],recorded["marked"]))
                self.assertEqual({"tabId":tid,"keep":"handoff"},payload["args"])
                self.calls.append("mark_tab")
                self.marks+=1
                if self.invalid_mark:
                    return {"ok":True,"data":{"success":True,"managed":False,"keep":"handoff","workId":self.work}}
                self.bridge.marked[tid]="handoff"
                return {"ok":True,"data":{"success":True,"managed":True,"keep":"handoff","workId":self.work,"tabId":tid}}
            return native(driver,route,payload,timeout)
        mock=patch.object(self.bridge,"request",side_effect=individual_mark)
        mock.start()
        self.addCleanup(mock.stop)
        return seen

    def pair_with_original_carried(self):
        old=self.held_detail(stall_successors=True)
        self.assertEqual(sorted(old[1:]),self.step("recheck-source-slots")["verified_closed_tab_ids"])
        origin=old[0]
        issued=self.issue_replacements()
        self.assertEqual(2,len(issued["tickets"]))
        parked={t["tab_id"] for t in issued["tickets"]}
        self.drain(issued["tickets"])
        self.assertEqual("parallel_wait",self.state["phase"])
        added,fresh=sorted(parked)
        key,operation,url=self.add_hold(added,2)
        self.native_pair_marks({added})
        self.calls.clear()
        self.only_inventory=True
        return origin,added,fresh,key,operation

    def test_existing_protected_detail_is_not_remarked_and_only_one_real_slot_refills(self):
        old,held,free,key,op=self.pair_with_original_carried()
        s=self.state
        scores=deepcopy(s["results"])
        saved=deepcopy(s["parallel"]["slot_chat_handoff"])
        ledger=Ledger(self.root,readonly=True)
        original=ledger.unresolved_round_attempts(s["round_id"])
        with patch("browser.Browser._visit_saved_detail",side_effect=AssertionError("don't visit either original")):
            answer=self.step("recheck-source-slots")
        self.assertEqual([free],answer["verified_closed_tab_ids"])
        self.assertEqual((2,2),(self.marks,self.finishes))
        self.assertEqual(1,self.calls.count("mark_tab"))
        self.assertTrue({old,held,self.bridge.user_tab}<=self.bridge.tabs.keys())
        self.assertEqual(["handoff","handoff"],[self.bridge.marked[t] for t in (old,held)])
        self.assertEqual(saved,self.state["parallel"]["slot_chat_handoff"])
        self.assertEqual(scores,self.state["results"])
        self.assertEqual(s["saved_detail_visits"],self.state["saved_detail_visits"])
        self.assertEqual(original,ledger.unresolved_round_attempts(s["round_id"]))
        self.assertFalse({"attach_tab","evaluate","close_tab","navigate"} & set(self.calls))
        self.assertEqual(0,ledger.confirmed_round_success(s["round_id"]))
        result=self.issue_replacements()
        self.assertEqual(1,len(result["tickets"]))
        self.assertFalse({old,held} & {result["tickets"][0]["tab_id"]})
        self.assertFalse(self.bridge.contacts)

    def test_wrong_new_operation_or_unvalidated_foreground_list_does_not_touch_either(self):
        old,held,free,key,op=self.pair_with_original_carried()
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["candidates"][key]["operation_id"]="wrong-synthetic-op"
        cp.save(refresh_views=False)
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["candidates"][key]["operation_id"]=op
        cp.save(refresh_views=False)
        self.bridge.tabs[free]["active"]=True
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertTrue({old,held,free} <= self.bridge.tabs.keys())

    def test_an_unrelated_third_unknown_never_frees_the_only_idle_page(self):
        old,held,free,_,_=self.pair_with_original_carried()
        s=self.state
        Ledger(self.root).record(s["session_id"],{"jobId":"unrelated-unknown"},"unknown","APPROVE",
                  round_id=s["round_id"],account_name=s["account_name"],operation_id="third-unknown-fixture")
        self.assertEqual([],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertTrue({old,held,free} <= self.bridge.tabs.keys())

    def test_ambiguous_new_mark_is_not_repeated_or_used_to_accept_a_close(self):
        old,held,free,_,_=self.pair_with_original_carried()
        self.invalid_mark=True
        once=self.step("recheck-source-slots")
        twice=self.step("recheck-source-slots")
        self.assertEqual([],once["verified_closed_tab_ids"])
        self.assertEqual([],twice["verified_closed_tab_ids"])
        self.assertEqual((2,1),(self.marks,self.finishes))
        self.assertTrue({old,held,free} <= self.bridge.tabs.keys())

    def test_lost_native_finish_reply_is_not_recovered_as_a_confirmed_slot(self):
        old,held,free,_,_=self.pair_with_original_carried()
        self.hide_receipt=True
        once=self.step("recheck-source-slots")
        twice=self.step("recheck-source-slots")
        self.assertEqual([],once["verified_closed_tab_ids"])
        self.assertEqual([],twice["verified_closed_tab_ids"])
        self.assertFalse(self.state["source_tabs"][str(free)].get("released"))
        self.assertEqual((2,2),(self.marks,self.finishes))
        self.assertTrue({old,held} <= self.bridge.tabs.keys())
        self.assertFalse(self.bridge.contacts)

    def test_post_finish_loss_of_one_keep_is_not_recovered_or_refilled(self):
        old,held,free,_,_=self.pair_with_original_carried()
        native=self.bridge.request
        def lose_only_after_finish(driver,route,payload=None,timeout=None):
            if payload and payload.get("action")=="list_tabs" and self.finishes==2:
                self.bridge.marked.pop(old,None)
            return native(driver,route,payload,timeout)
        with patch.object(self.bridge,"request",side_effect=lose_only_after_finish):
            once=self.step("recheck-source-slots")
            twice=self.step("recheck-source-slots")
        self.assertEqual([],once["verified_closed_tab_ids"])
        self.assertEqual([],twice["verified_closed_tab_ids"])
        self.assertFalse(self.state["source_tabs"][str(free)].get("released"))
        self.assertEqual((2,2),(self.marks,self.finishes))
        self.assertTrue({old,held} <= self.bridge.tabs.keys())

    def test_both_previously_marked_details_can_be_carried_again_without_remarking(self):
        old,held,free,_,_=self.pair_with_original_carried()
        self.assertEqual([free],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        issued=self.issue_replacements()
        only=issued["tickets"][0]["tab_id"]
        self.drain(issued["tickets"])
        self.only_inventory=True
        self.calls.clear()
        self.hide_handoff_receipt=True
        only_check=self.step("recheck-source-slots")
        self.assertEqual([only],only_check["verified_closed_tab_ids"])
        self.assertEqual((2,3),(self.marks,self.finishes))
        self.assertNotIn("mark_tab",self.calls)
        self.assertTrue({old,held} <= self.bridge.tabs.keys())
        self.assertFalse(self.bridge.contacts)

    def test_two_first_time_holds_must_both_receive_independent_marks(self):
        old=self.held_detail(stall_successors=True)
        held,free=old[1:]
        self.add_hold(held,2)
        allowed={old[0],held}
        seen=self.native_pair_marks(allowed)
        answer=self.step("recheck-source-slots")
        self.assertEqual([free],answer["verified_closed_tab_ids"])
        self.assertEqual(allowed,set(seen))
        self.assertTrue(allowed <= self.bridge.tabs.keys())
        self.assertEqual((2,1),(self.marks,self.finishes))
        self.assertFalse(self.bridge.contacts)


if __name__=="__main__":
    unittest.main()

"""An unresolved identity can yield its discovery cursor without a terminal result."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from browser import Browser
from ledger import Ledger
from parallel_lanes import identity_wait_observation, waiting_for_identity, _same_observed_card
import parallel_coordinator
from scripts.serial_loop import parser
from storage import Checkpoint, exclusive, read_json
import test_recorded_recommendation_echo as fixture
from workflow import Workflow


class IdentityWaitCursor(unittest.TestCase):
    setUp = fixture.RecordedRecommendationEcho.setUp
    step = fixture.RecordedRecommendationEcho.step
    state = fixture.RecordedRecommendationEcho.state
    start = fixture.RecordedRecommendationEcho.start
    register = fixture.RecordedRecommendationEcho.register
    review = fixture.RecordedRecommendationEcho.review
    worker = fixture.RecordedRecommendationEcho.worker
    cycle = fixture.RecordedRecommendationEcho.cycle
    seed_signed_heads = fixture.RecordedRecommendationEcho.seed_signed_heads

    def ambiguous(self):
        tickets, cards = self.seed_signed_heads()
        cp=Checkpoint(self.root)
        review=cp.state["jd_reviews"]["old-failed"]
        review.update(code="job_identity_unverified",
                      reason="现有面板证据无法在同名或相互冲突的卡片之间确认当前岗位")
        cp.state["cross_page"]["unread"]["old-failed"]["reason"]=review["reason"]
        cp.save(refresh_views=False)
        return tickets,cards

    def invoke(self,step,*args):
        argv=parser().parse_args(["--work-dir",str(self.root),"--step",step,"--actor-id","executor-fixture",*args])
        with exclusive(self.root,step=step):
            return Workflow(self.root,argv).run()

    def test_frozen_old_signed_head_yields_to_new_and_keeps_every_failure(self):
        tickets,cards=self.ambiguous()
        s=self.state
        before_assignments=[Path(t["ticket"]).read_bytes() for t in tickets]
        original_reviews=deepcopy(s["jd_reviews"])
        original_unread=deepcopy(s["cross_page"]["unread"])
        original_audit=deepcopy(s["execution_audits"])
        self.assertTrue(waiting_for_identity(s,cards[0]))
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("old unverified head cannot open a page")):
            for ticket in tickets:
                self.assertEqual("complete",self.worker(ticket,"read")["status"])
        out=self.invoke("subagent-pump","--wave-id",self.wave)
        self.assertEqual(["identity_wait","terminal_echo"],[r["observation"] for r in out["results"]])
        s=self.state
        new=s["subagent_wave"]["tickets"]
        self.assertEqual(["new-left","new-right"],[t["claim_card"]["jobId"] for t in new])
        lane=s["parallel"]["lanes"][tickets[0]["keyword"]]
        self.assertEqual(cards[0],lane["identity_wait_cards"]["old-failed"])
        self.assertTrue(all(job["jobId"]!="old-failed" for job in lane["pending"]))
        self.assertIsNone(identity_wait_observation(lane,s))
        self.assertEqual(original_reviews,s["jd_reviews"])
        self.assertEqual(original_audit,s["execution_audits"])
        self.assertEqual(original_unread,s["cross_page"]["unread"])
        self.assertEqual(before_assignments,[Path(t["ticket"]).read_bytes() for t in tickets])
        self.assertFalse(s["queue"] or s.get("inflight") or self.bridge.contacts)
        self.assertEqual(0,Ledger(self.root,readonly=True).cumulative_success())

    def test_distinct_same_title_new_fields_or_unbound_card_is_not_deferred(self):
        tickets, cards=self.ambiguous()
        s=self.state
        old=cards[0]
        for variant in ({**old,"jobId":"other-id"}, {**old,"salary":"changed real salary"},
                        {**old,"company":"changed employer"}, {**old,"contact_state":"changed"},
                        {**old,"href":"https://www.zhipin.com/job_detail/different.html"}):
            self.assertFalse(waiting_for_identity(s,variant))
        changed=deepcopy(s)
        del changed["source_tabs"][str(old["source_tab_id"])]
        self.assertFalse(waiting_for_identity(changed,old))
        changed=deepcopy(s)
        changed["jd_reviews"]["old-failed"]["reason"]="同名旧卡已离开列表"
        self.assertFalse(waiting_for_identity(changed,old))
        l=deepcopy(read_json(Path(tickets[0]["ticket"]))["lane"])
        l["force_full_ids"]=[old["jobId"]]
        self.assertIsNone(identity_wait_observation(l,s))
        changed=deepcopy(s)
        changed["cross_page"]["retry"]={"job":old}
        self.assertFalse(waiting_for_identity(changed,old))

    def test_changed_evidence_while_returning_ticket_is_requeued_before_browser_work(self):
        tickets,cards=self.ambiguous()
        l=deepcopy(read_json(Path(tickets[0]["ticket"]))["lane"])
        event=identity_wait_observation(l,self.state)
        self.assertIn("old-failed",l["identity_wait_cards"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["conflicts"]["old-failed"]=["new conflicting evidence"]
        cp.save(refresh_views=False)
        args=parser().parse_args(["--work-dir",str(self.root),"--step","status"])
        flow=Workflow(self.root,args)
        before=deepcopy(flow.s["jd_reviews"])
        self.assertIsNone(parallel_coordinator.accept_observation(flow,tickets[0]["keyword"],l,event))
        self.assertEqual(cards[0],l["pending"][0])
        self.assertNotIn("old-failed",l["identity_wait_cards"])
        self.assertEqual(before,flow.s["jd_reviews"])

    def test_guarded_list_does_not_cycle_exact_copy_and_exposes_new_card_evidence(self):
        tickets,cards=self.ambiguous()
        s=self.state
        old=cards[0]
        driver=Browser.__new__(Browser)
        driver.expected_user=s["account_name"]
        driver.expected_url=old["source_url"]
        driver.tab_id=old["source_tab_id"]
        driver.timing={"landing_checks":1}
        surface=dict(old)
        driver._page_key=lambda url:url
        driver._owned_tab=lambda:None
        driver.changed_waiting_card=lambda card: not _same_observed_card(old,card)
        driver._op=lambda name: {"account_name":s["account_name"],"source_url":old["source_url"],
                                 "jobs":[dict(surface)],"position":0,"list_end_verified":True,"at_end":True}
        first=driver.collect([old["jobId"]],{},loaded_only=True)
        self.assertEqual(([],[]),(first["new_jobs"],first["changed_cards"]))
        surface["salary"]="Different newly observed salary"
        next_card=driver.collect([old["jobId"]],{},loaded_only=True)
        self.assertEqual([] ,next_card["new_jobs"])
        self.assertEqual([old["jobId"]],[j["jobId"] for j in next_card["changed_cards"]])
        self.assertFalse(waiting_for_identity(s,next_card["changed_cards"][0]))

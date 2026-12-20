"""Cross-round read avoidance with exact native archives and unchanged original contact state."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch

from ledger import Ledger
from parallel_lanes import PriorReaderEvidence, terminal_observation
from scripts.serial_loop import parser, validate_options
from storage import Checkpoint, exclusive, read_json, write_json
import test_recorded_recommendation_echo as native_fixture
import test_safe_slot_rotation as slot_fixture
from workflow import Workflow


class PriorReader(unittest.TestCase):
    setUp = native_fixture.RecordedRecommendationEcho.setUp
    step = native_fixture.RecordedRecommendationEcho.step
    state = native_fixture.RecordedRecommendationEcho.state
    start = native_fixture.RecordedRecommendationEcho.start
    register = native_fixture.RecordedRecommendationEcho.register
    review = native_fixture.RecordedRecommendationEcho.review
    worker = native_fixture.RecordedRecommendationEcho.worker
    cycle = native_fixture.RecordedRecommendationEcho.cycle
    seed_signed_heads = native_fixture.RecordedRecommendationEcho.seed_signed_heads

    def run_native(self, step, *args):
        ns=parser().parse_args(["--step",step,"--work-dir",str(self.root),"--actor-id","executor-fixture",*args])
        validate_options(ns)
        with exclusive(self.root,step=step):
            return Workflow(self.root,ns).run()

    def archive(self, state, card, suffix, *, partial=False):
        key=card["jobId"]
        rid,session,bridge=(kind+"-"+suffix for kind in ("old-round","old-session","old-bridge"))
        target=deepcopy(state["source_tabs"][str(card["source_tab_id"])])
        target.update(session=bridge,created_in_round=rid)
        old=deepcopy(state)
        old.update(round_id=rid,session_id=session,bridge_session=bridge,subagent_wave=None,inflight=None,
                   phase="parallel_discovery" if partial else "finished",
                   target_met=not partial,stop_reason="" if partial else "target_reached")
        source=dict(account_name=state["account_name"],bridge_session=bridge,page_type="recommend",
                    keyword=target.get("keyword"),source_url=card["source_url"],source_tab_id=card["source_tab_id"],
                    job=deepcopy(card),borrowed_tab=None)
        reason="未能在已核验的岗位面板中读取完整展开的 JD"
        old["jd_reviews"]={key:dict(status="incomplete",code="incomplete_jd",reason=reason,
                                    jobId=key,source_url=card["source_url"],source_tab_id=card["source_tab_id"],
                                    review_source=source)}
        old["cross_page"]["unread"]={key:dict(source,reason=reason)}
        old["source_tabs"]={str(card["source_tab_id"]):target}
        path=self.root/"ended_rounds"/(sha256(session.encode()).hexdigest()+".json")
        write_json(path,old)
        return path,old

    def ready(self, *, partial=False, two=True):
        tickets,cards=self.seed_signed_heads()
        cp=Checkpoint(self.root)
        s=cp.state
        s["jd_reviews"]={};s["execution_audits"]={}
        s["cross_page"]["unread"]={};s["cross_page"]["candidates"]={}
        p1,x1=self.archive(s,cards[1],"a")
        p2=x2=None
        if two:
            p2,x2=self.archive(s,cards[1],"b",partial=partial)
        ledger=Ledger(self.root)
        ledger.record("real-prior-attempt-fixture",cards[0],"unknown","APPROVE",
                      account_name=s["account_name"],round_id="separate-prior-contact",operation_id="test-original-unknown")
        if partial:
            proof=ledger.record(x2["session_id"], {"jobId":"test-unrelated-old-risk"},"unknown","APPROVE",
                                account_name=s["account_name"],round_id=x2["round_id"],operation_id="old-partial-unknown",
                                outcome_code="risk_control")
            s["prior_partial_risk_close"]={"outcome":"partial_unmet","unknown":1,"round_id":x2["round_id"],
                "session_id":x2["session_id"],"account":x2["account_name"],"date":x2["date"],
                "operation_id":proof["operation_id"],"job_id":proof["jobId"],"verified_later_operations":["older-confirmed"]}
        cp.save(refresh_views=False)
        return tickets,cards,[(p1,x1),(p2,x2)]

    def test_real_signed_workers_echo_only_then_renew_distinct_new_cards(self):
        tickets,cards,prior=self.ready(partial=True)
        s=self.state; ledger=Ledger(self.root,readonly=True)
        baseline=ledger.unresolved_attempts()
        archived={p:p.read_bytes() for p,_ in prior}
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("no historical detail navigation")):
            for ticket in tickets:
                result=self.worker(ticket,"read")
                self.assertEqual(("complete","terminal_echo"),(result["status"],result["observation"]))
        out=self.run_native("subagent-pump","--wave-id",self.wave)
        self.assertEqual(["terminal_echo","terminal_echo"],[x["observation"] for x in out["results"]])
        self.assertEqual(["new-left","new-right"],[t["claim_card"]["jobId"] for t in self.state["subagent_wave"]["tickets"]])
        self.assertEqual(archived,{p:p.read_bytes() for p,_ in prior})
        self.assertEqual(baseline,ledger.unresolved_attempts())
        self.assertFalse(self.state["jd_reviews"] or self.state["queue"] or self.bridge.contacts)
        self.assertEqual(0,ledger.cumulative_success())

    def test_two_independent_same_account_archives_and_same_current_card_are_required(self):
        tickets,cards,prior=self.ready(two=False)
        s=self.state;card=cards[1]
        lane=read_json(Path(tickets[1]["ticket"]))["lane"]
        self.assertIsNone(PriorReaderEvidence(self.root,s).classify(lane,card))
        path,old=self.archive(s,card,"second")
        self.assertEqual("prior_repeated_incomplete_jd",PriorReaderEvidence(self.root,s).classify(lane,card))
        for key,value in (("salary","different current range"),("title","different responsibilities")):
            self.assertIsNone(PriorReaderEvidence(self.root,s).classify(lane,{**card,key:value}))
        for field,value in (("account_name","wrong account"),("profile_hash","changed scope"),
                            ("round_id",prior[0][1]["round_id"]),("stop_reason","comm_limit")):
            write_json(path,dict(old,**{field:value}))
            self.assertIsNone(PriorReaderEvidence(self.root,s).classify(lane,card),field)
        write_json(path,old)
        copy=deepcopy(lane);copy["force_full_ids"]=[card["jobId"]]
        self.assertIsNone(terminal_observation(copy,s,prior=PriorReaderEvidence(self.root,s)))
        self.assertFalse(self.bridge.contacts)

    def test_late_original_receipt_resolution_restores_only_the_prior_card(self):
        tickets,cards,_=self.ready()
        ledger=Ledger(self.root)
        self.assertEqual("terminal_echo",self.worker(tickets[0],"read")["observation"])
        ledger.review_attempt("test-original-unknown","failed","Synthetic original receipt resolution.")
        out=self.run_native("subagent-pump","--wave-id",self.wave,"--drain")
        lane=self.state["parallel"]["lanes"][tickets[0]["keyword"]]
        self.assertEqual(cards[0],lane["pending"][0])
        self.assertEqual("terminal_echo",out["results"][0]["observation"])
        self.assertFalse(self.state["jd_reviews"] or self.bridge.contacts)
        self.assertFalse(ledger.unresolved_attempts(job_id=cards[0]["jobId"]))

    def test_historical_evidence_does_not_read_or_recover_through_real_block(self):
        tickets,cards,_=self.ready()
        write_json(self.root/"batch_delivery_stop.json",{"code":"risk_control","detail":"fixture challenge"})
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("must not read through stop")):
            answer=self.worker(tickets[0],"read")
        self.assertNotEqual("terminal_echo",answer.get("observation"))
        self.assertFalse(self.bridge.contacts)
        self.assertEqual(1,len(Ledger(self.root,readonly=True).unresolved_attempts(job_id=cards[0]["jobId"])))

    def test_original_parked_workflow_revisits_same_owned_pages_and_keeps_eligibility_separate(self):
        slot_fixture.SlotRotation.native_lifecycle(self)
        tickets,cards,_=self.ready()
        s=self.state
        before={k:row["target"] for k,row in s["parallel"]["lanes"].items()}
        cancelled=self.root/"native-host-stopped-fixture.json"
        write_json(cancelled,{"wave_id":self.wave,"agents":[{"slot":t["slot"],"agent_id":"fixture-child-"+str(t["slot"]),
                    "status":"cancelled","reason":"Fixture host returned stopped.", "lease":t["lease"]} for t in tickets]})
        self.run_native("subagent-join","--agents-file",str(cancelled))
        self.assertFalse(self.state.get("subagent_wave"))
        for t in tickets:
            self.assertEqual("subagent_unavailable",self.state["parallel"]["lanes"][t["keyword"]]["code"])
            opts = ("--keyword",t["keyword"]) if t["keyword"] else ()
            out=self.run_native("revisit-source",*opts,"--reason","Verified new guarded local handling of recorded old heads.")
            self.assertFalse(out.get("code"))
            self.assertEqual("active",self.state["parallel"]["lanes"][t["keyword"]]["status"])
        group=self.run_native("subagent-dispatch")
        self.assertEqual({t["slot"]:t["tab_id"] for t in tickets},{t["slot"]:t["tab_id"] for t in group["tickets"]})
        self.assertEqual(before,{k:row["target"] for k,row in self.state["parallel"]["lanes"].items()})
        self.assertFalse(self.bridge.closed or self.bridge.contacts)

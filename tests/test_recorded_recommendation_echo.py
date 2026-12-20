"""Native read-ticket deduplication without treating a hold or failure as an approval."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

import execution_roles as roles
import parallel_coordinator
from parallel_lanes import recorded_recommendation, prepare_reader_work, terminal_observation
from ledger import Ledger
from scripts.serial_loop import parser
from storage import Checkpoint, exclusive, now, read_json
import test_recommendation_pool as fixtures
from test_round_workflow import FIRST, LATER
from workflow import Workflow


class RecordedRecommendationEcho(unittest.TestCase):
    setUp = fixtures.RecommendationPool.setUp
    step = fixtures.RecommendationPool.step
    state = fixtures.RecommendationPool.state
    start = fixtures.RecommendationPool.start
    register = fixtures.RecommendationPool.register
    review = fixtures.RecommendationPool.review
    worker = fixtures.RecommendationPool.worker
    cycle = fixtures.RecommendationPool.cycle

    def seed_signed_heads(self, *, tier_mismatch=False):
        original = self.start([["old-failed","new-left"],["old-hold","new-right"]], goal=10)
        for ticket in original:
            self.review(ticket)  # only the two initial windows
        self.step("subagent-pump","--wave-id",self.wave,"--drain")
        cp = Checkpoint(self.root)
        state = cp.state
        self.assertFalse(state.get("subagent_wave"))
        state["round_plan"]["execution_owner"] = roles.OPERATIONAL
        state["execution_grant"] = {
            "authority_model":"workflow_only","scope":"coordinate_and_contact",
            "round_id":state["round_id"],"session_id":state["session_id"],
            "authorization_ref":"SYNTHETIC, NO SENT MESSAGES", "expires_at":(now()+timedelta(minutes=10)).isoformat(),
            "executor":{"agent_id":"executor-fixture"},"auditor":{"agent_id":"auditor-fixture"},
            "host":{"agent_id":"host-fixture"}, "daemon_url":"http://127.0.0.1:1"}
        cp.save(refresh_views=False)
        args=parser().parse_args(["--work-dir",str(self.root),"--step","subagent-dispatch",
                                  "--actor-id","executor-fixture"])
        with exclusive(self.root,step=args.step):
            group=Workflow(self.root,args).run()
        self.wave = group["wave_id"]
        cp=Checkpoint(self.root)
        state=cp.state
        # Sign the continuations first; the immutable terminal records reach
        # the workers afterward, as with existing 2.5.1 wave bytes.
        signed=group["tickets"]
        assigned = [read_json(Path(t["ticket"]))["lane"]["pending"][0] for t in signed]
        self.assertEqual(["old-failed","old-hold"],[card["jobId"] for card in assigned])
        for ticket, card in zip(signed, assigned):
            key = card["jobId"]
            source = {"account_name":state["account_name"],"bridge_session":state["bridge_session"],
                      "page_type":"recommend","keyword":ticket["keyword"],"source_url":card["source_url"],
                      "source_tab_id":card["source_tab_id"],"job":deepcopy(card),"borrowed_tab":None}
            review = {"status":"incomplete","jobId":key, "source_tab_id":source["source_tab_id"],
                      "source_url":source["source_url"],"title":card["title"],"company":card["company"]}
            if key == "old-failed":
                review.update(code="incomplete_jd",reason="未能在已核验的岗位面板中读取完整展开的 JD",
                              review_source=source)
                state["cross_page"]["unread"][key] = dict(source,reason=review["reason"])
            else:
                review.update(code="independent_audit_hold",reason="独审未确认同档可投：职责未能独立确认")
                row = dict(source,status="incomplete",reason=review["reason"],
                           jd={**card,"ready":True,"identity_basis":"panel_id","jd_text":"Fixture full original JD.",
                               "has_more":False,"jd_clipped":False,"account_name":state["account_name"]},
                           decision={"decision":"APPROVE","jobId":key,"tier":FIRST})
                row["tier"] = row["decision"]["tier"]
                state["cross_page"]["candidates"][key] = row
                case={"request":"fixture-original-audit",
                      "fingerprint":roles._candidate_fingerprint(state,key,row,"fixture-child-2","historical-wave"),
                      "auditor_id":"auditor-fixture","verdict":"HOLD","tier":None,"reason":"职责未能独立确认"}
                if tier_mismatch:
                    case.update(verdict="APPROVE", tier=LATER)
                case["digest"] = roles._public_audit_digest(case)
                case["witness"] = {"origin":"auditor-fixture","digest":case["digest"],"observed_by":"executor-fixture"}
                state["execution_audits"] = {key:case}
            state.setdefault("jd_reviews", {})[key] = review
        cp.save(refresh_views=False)
        return signed,assigned

    def test_preexisting_signed_tickets_complete_locally_then_renew_for_new_ids_no_send(self):
        self.assert_signed_echoes_preserve_original_records()

    def test_preexisting_signed_tier_mismatch_echo_never_approves_or_sends(self):
        self.assert_signed_echoes_preserve_original_records(tier_mismatch=True)

    def assert_signed_echoes_preserve_original_records(self, *, tier_mismatch=False):
        tickets,assigned = self.seed_signed_heads(tier_mismatch=tier_mismatch)
        s = self.state
        self.assertEqual(["incomplete_jd","independent_audit_hold"],[recorded_recommendation(s,j) for j in assigned])
        original_reviews = deepcopy(s["jd_reviews"])
        original_audit = deepcopy(s["execution_audits"])
        raw_assignments = [Path(t["ticket"]).read_bytes() for t in tickets]
        # A scheduler deciding a new lease gives precedence to real unread work.
        for ticket in tickets:
            lane = deepcopy(s["parallel"]["lanes"][ticket["keyword"]])
            self.assertTrue(prepare_reader_work(lane,s,{}))
            self.assertTrue(lane["pending"][0]["jobId"].startswith("new-"))
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("no browser on an old terminal receipt")):
            for ticket in tickets:
                self.assertEqual("complete",self.worker(ticket,"read")["status"])
                self.assertEqual("terminal_echo",read_json(Path(ticket["ticket"]).with_name("result.json"))["event"]["kind"])
        args=parser().parse_args(["--work-dir",str(self.root),"--step","subagent-pump","--wave-id",self.wave,
                                  "--actor-id","executor-fixture"])
        with exclusive(self.root,step=args.step):
            out=Workflow(self.root,args).run()
        self.assertEqual(["terminal_echo","terminal_echo"],[r["observation"] for r in out["results"]])
        s=self.state
        new = s["subagent_wave"]["tickets"]
        self.assertEqual(["new-left","new-right"],[t["claim_card"]["jobId"] for t in new])
        self.assertEqual(raw_assignments,[Path(t["ticket"]).read_bytes() for t in tickets])
        self.assertEqual(original_reviews,s["jd_reviews"])
        self.assertEqual(original_audit,s["execution_audits"])
        self.assertEqual("incomplete",s["cross_page"]["candidates"]["old-hold"]["status"])
        self.assertFalse(s["queue"] or s.get("inflight") or self.bridge.contacts)
        self.assertEqual(0,Ledger(self.root,readonly=True).cumulative_success())

    def test_mismatching_approval_needs_two_valid_distinct_tiers_and_intact_attestation(self):
        _, cards = self.seed_signed_heads(tier_mismatch=True)
        s, card = self.state, cards[1]
        key = card["jobId"]
        self.assertEqual("independent_audit_hold", recorded_recommendation(s,card))
        for value in (None, FIRST, "unknown-tier", ["not-a-tier"]):
            with self.subTest(value=value):
                changed=deepcopy(s);case=changed["execution_audits"][key]
                case["tier"]=value
                case["digest"]=case["witness"]["digest"]=roles._public_audit_digest(case)
                self.assertIsNone(recorded_recommendation(changed,card))
        for field in ("witness","digest","fingerprint","request"):
            changed=deepcopy(s);del changed["execution_audits"][key][field]
            self.assertIsNone(recorded_recommendation(changed,card),field)
        for field,value in (("tier",LATER),("status","ready")):
            changed=deepcopy(s);changed["cross_page"]["candidates"][key][field]=value
            self.assertIsNone(recorded_recommendation(changed,card),field)
        self.assertIsNone(recorded_recommendation(s,{**card,"salary":"Different observed range"}))

    def test_changed_evidence_wrong_account_unknown_or_live_conflict_never_dedup(self):
        tickets, assigned=self.seed_signed_heads()
        s=self.state
        for job in assigned:
            with self.subTest(job=job["jobId"]):
                for field,value in (("jobId","different"),("title","Different title"),
                                    ("salary","Higher new salary"),("contact_state","changed"),
                                    ("href","https://www.zhipin.com/job_detail/another.html")):
                    self.assertIsNone(recorded_recommendation(s,{**job,field:value}))
                changed=deepcopy(s);changed["account_name"]="other-account"
                self.assertIsNone(recorded_recommendation(changed,job))
                changed=deepcopy(s);changed["cross_page"]["conflicts"][job["jobId"]]=["conflict"]
                self.assertIsNone(recorded_recommendation(changed,job))
                cursor=deepcopy(read_json(Path(tickets[assigned.index(job)]["ticket"]))["lane"])
                cursor["force_full_ids"]=[job["jobId"]]
                self.assertIsNone(terminal_observation(cursor,s))
        old=assigned[0]
        for code in ("stale_job","job_identity_unverified","risk_control","page_timeout","comm_limit"):
            changed=deepcopy(s);changed["jd_reviews"][old["jobId"]]["code"]=code
            self.assertIsNone(recorded_recommendation(changed,old))
        changed=deepcopy(s);changed["jd_reviews"][old["jobId"]]["reason"]="列表没有可核实的岗位卡"
        self.assertIsNone(recorded_recommendation(changed,old))
        hold=assigned[1]
        changed=deepcopy(s);del changed["execution_audits"][hold["jobId"]]["witness"]
        self.assertIsNone(recorded_recommendation(changed,hold))

    def test_changed_terminal_evidence_between_worker_and_merge_restores_original_card(self):
        tickets,assigned=self.seed_signed_heads()
        s=self.state
        cursor=deepcopy(read_json(Path(tickets[0]["ticket"]))["lane"])
        event=terminal_observation(cursor,s)
        self.assertEqual("terminal_echo",event["kind"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["conflicts"]["old-failed"]=["new conflict"]
        cp.save(refresh_views=False)
        args=parser().parse_args(["--work-dir",str(self.root),"--step","status"])
        flow=Workflow(self.root,args)
        previous_jd=deepcopy(flow.s["jd_reviews"])
        self.assertIsNone(parallel_coordinator.accept_observation(flow,tickets[0]["keyword"],cursor,event))
        self.assertEqual(assigned[0],cursor["pending"][0])
        self.assertEqual(previous_jd,flow.s["jd_reviews"])
        self.assertFalse(self.bridge.contacts)

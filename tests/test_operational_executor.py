"""The coverage below is an offline replay; native actor acceptance is separate."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

from execution_roles import REHEARSAL
from ledger import Ledger
from rehearse_operational_executor import SOURCE, prepare
from storage import Checkpoint, now, read_json, write_json
from test_round_workflow import DUTIES, PAY, FIRST, LATER
import test_round_workflow as fixture
from browser import Browser
from scripts.serial_loop import parser
from storage import exclusive
from test_parallel_discovery import OfflineBridge
from unittest.mock import patch
from workflow import Workflow


class OperationalExecutor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="boss-native-flow-rehearsal-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.control = prepare("fixture-executor", "fixture-auditor", "fixture-finder", "fixture-host", self.root)
        self.step("subagent-inbox","--wave-id",self.control["wave_id"])
        path = Path(self.control["decision_file"])
        proposal = fixture.RoundWorkflow.approval("low")
        self.assertEqual(LATER, proposal["tier"])
        write_json(path,proposal)
        cp = self.proc("review_worker.py","--ticket",self.control["ticket"],"--lease",self.control["lease"],
                       "--agent-id","fixture-finder","--step","submit")
        self.assertEqual("complete", cp["data"]["status"])
        pumped = self.step("subagent-pump","--wave-id",self.control["wave_id"])
        self.assertEqual("audit-request --job-id low",pumped["data"]["next"], pumped)

    def proc(self, script, *args):
        p=subprocess.run([sys.executable,"-B",str(SOURCE/"scripts"/script),*args],
                         cwd=SOURCE,encoding="utf-8",capture_output=True)
        self.assertIn(p.returncode,(0,2),p.stderr)
        return json.loads(p.stdout)

    def step(self, name,*args, role="fixture-executor"):
        return self.proc("serial_loop.py","--work-dir",str(self.root),"--actor-id",role,"--step",name,*args)

    def preflight(self,key="low"):
        return self.step("delivery-preflight","--job-id",key)

    def audit(self):
        request=self.step("audit-request","--job-id","low")["data"]
        ref=request["audit_id"]
        read=self.step("audit-read","--job-id","low","--audit-id",ref,role="fixture-auditor")["data"]
        self.assertNotIn("decision",read)
        self.assertIn(DUTIES,read["jd"]["jd_text"])
        path=self.root/"audit.json"
        write_json(path,dict(jobId="low",audit_id=ref,verdict="APPROVE",tier=LATER,reason=DUTIES+" "+PAY))
        result=self.step("audit-submit","--job-id","low","--audit-id",ref,"--audit-file",str(path),
                         role="fixture-auditor")["data"]
        return ref,result["audit_digest"]

    def witness(self,pair,*,origin="fixture-auditor"):
        aid, committed=pair
        return self.step("audit-witness","--job-id","low","--audit-id",aid,"--audit-digest",committed,
                         "--audit-origin",origin)

    def assertCode(self,code,result):
        self.assertEqual(code,result.get("error",{}).get("code"),result)

    def test_only_witnessed_exact_current_audit_can_pass_while_contact_is_disabled(self):
        self.assertCode("audit_required",self.preflight())
        self.assertCode("audit_mismatch",self.preflight("other-job"))
        receipt=self.audit()
        self.assertCode("audit_witness_required",self.preflight())
        self.assertCode("audit_witness_mismatch",self.witness(receipt,origin="fixture-finder"))
        self.assertCode("audit_witness_mismatch",self.witness((receipt[0],"a"*64)))
        self.assertTrue(self.witness(receipt)["ok"])
        result=self.preflight()["data"]
        self.assertEqual({"jobId":"low","status":"local_checks_passed","browser_checked":False,
                          "delivery_attempted":False,"authority_model":"workflow_only","rehearsal":True},result)
        self.assertCode("rehearsal_no_browser",self.step("deliver-reviewed","--job-id","low"))
        self.assertCode("rehearsal_no_browser",self.step("probe-read"))
        self.assertEqual(0,Ledger(self.root).cumulative_success())

    def test_expiry_and_invalidated_evidence_cannot_reuse_witness(self):
        self.assertTrue(self.witness(self.audit())["ok"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["candidates"]["low"]["jd"]["jd_text"]+=" New fixture text."
        cp.save(refresh_views=False)
        self.assertCode("audit_required",self.preflight())
        self.assertTrue(self.step("executor-revoke")["ok"])
        self.assertCode("execution_role_revoked",self.preflight())

    def test_platform_hold_and_pending_count_survive_workflow_only(self):
        self.assertTrue(self.witness(self.audit())["ok"])
        write_json(self.root/"batch_delivery_stop.json",{"code":"risk_control","detail":"Synthetic challenge"})
        self.assertCode("risk_control",self.preflight())
        (self.root/"batch_delivery_stop.json").unlink()
        s=Checkpoint(self.root).state
        ledger=Ledger(self.root)
        first=dict(jobId="prior-fixture")
        ledger.record(s["session_id"],first,"unknown","APPROVE", operation_id="fixture/previous",
                      round_id=s["round_id"],tier=LATER)
        self.assertCode("awaiting_receipts",self.preflight())
        self.assertEqual(0,ledger.cumulative_success())
        self.assertEqual(1,len(ledger.pending_round_contacts(s["round_id"])))

    def test_static_quota_releases_failed_attempt_without_altering_the_independent_audit(self):
        self.assertTrue(self.witness(self.audit())["ok"])
        cp=Checkpoint(self.root)
        fixed={"target":3,"protected_tiers":[FIRST],"protected_min":1,"tier_caps":{LATER:1}}
        cp.state["cross_page"]["static_quota"]=fixed
        cp.state["round_plan"]["cross_page_priority"]["static_quota"]=fixed
        cp.state["round_target"]=3
        cp.save(refresh_views=False)
        ledger=Ledger(self.root)
        s=cp.state
        ledger.record(s["session_id"],{"jobId":"other"},"unknown","APPROVE", operation_id="quota-unknown",
                      round_id=s["round_id"],tier=LATER)
        self.assertCode("quota_deferred",self.preflight())
        self.assertEqual(0,ledger.cumulative_success())
        ledger.review_attempt("quota-unknown","failed","Offline receipt proof")
        result=self.preflight()["data"]
        self.assertEqual("local_checks_passed",result["status"])
        self.assertFalse(result["browser_checked"] or result["delivery_attempted"])
        self.assertEqual("APPROVE",Checkpoint(self.root).state["execution_audits"]["low"]["verdict"])

    def test_witnessed_operational_delivery_calls_original_mock_transport_at_most_once(self):
        self.assertTrue(self.witness(self.audit())["ok"])
        cp = Checkpoint(self.root)
        # Only this synthetic unit test lifts the dry scope, and every connection is stubbed.
        cp.state["execution_grant"]["scope"] = "coordinate_and_contact"
        fixed={"target":1,"protected_tiers":[LATER],"protected_min":1,"tier_caps":{}}
        cp.state["cross_page"]["static_quota"]=fixed
        cp.state["round_plan"]["cross_page_priority"]["static_quota"]=fixed
        cp.save(refresh_views=False)
        s=cp.state
        target=s["parallel"]["lanes"]["alpha"]["target"]
        tab=target["tab_id"]
        site=OfflineBridge()
        site.pages={"alpha":["low"]}
        site.tabs[tab]=dict(tabId=tab,url=target["url"],active=False)
        site.owner[tab]=target["session"]
        site.cursor[target["session"]]=tab
        args=parser().parse_args(["--step","deliver-reviewed","--actor-id","fixture-executor","--job-id","low"])
        with (patch("browser.load_local_plan", return_value=(site.plan, "fixtureDOM")),
              patch.object(Browser, "_native_witness", return_value=True),
              patch.object(Browser,"_request",lambda drv,*a,**kw:site.request(drv,*a,**kw)),
              patch("urllib.request.OpenerDirector.open",side_effect=AssertionError("No network"))):
            with exclusive(self.root,step=args.step):
                forward=Workflow(self.root,args).run()
            self.assertEqual("target_reached",forward.get("code"),forward)
            try:
                with exclusive(self.root,step=args.step):
                    Workflow(self.root,args).run()
            except ValueError:
                pass
        self.assertEqual(["low"],[job_id for _,job_id in site.contacts])
        self.assertEqual(1,Ledger(self.root).cumulative_success())

    def soft_advisory_delivery(self, when, surface="soft", label="好", *, retain=False, unconfirmed=False):
        self.assertTrue(self.witness(self.audit())["ok"])
        cp = Checkpoint(self.root)
        cp.state["execution_grant"]["scope"] = "coordinate_and_contact"
        cp.state["round_target"] = 3
        target=cp.state["parallel"]["lanes"]["alpha"]["target"]
        tab=target["tab_id"]
        own=cp.state["source_tabs"][str(tab)]
        own.update(borrowed=False,created_in_round=cp.state["round_id"])
        if retain:
            cp.state["retained_tab_ids"]=[tab]
        cp.save(refresh_views=False)
        ledger=Ledger(self.root)
        prior=ledger.record(cp.state["session_id"],{"jobId":"original-unknown"},"unknown","APPROVE",
                            operation_id="original-operation",round_id=cp.state["round_id"],tier=LATER)
        site=OfflineBridge()
        site.pages={"alpha":["low"]}
        site.tabs[tab]=dict(tabId=tab,url=target["url"],active=False)
        site.owner[tab]=target["session"]
        site.cursor[target["session"]]=tab
        if retain:
            site.marked[tab]="handoff"
        if unconfirmed:
            site.unconfirmed.add("low")
        advisory={"used":120,"remaining":30,"url":target["url"],"label":label}
        actions=[]
        observed=[]
        original_dom=site.dom

        def advise(tid, op, args):
            observed.append(op)
            if op == "dismiss":
                self.assertEqual(advisory,args["quotaAdvisory"])
                self.assertTrue(args["quotaAdvisoryOnly"])
                self.assertEqual("fixture-user",args["expectedUser"])
                actions.append("dismiss")
                return {"quota_acknowledged":True}
            visible=not actions and (when=="before_source" or
                    when=="before_click" and op=="begin" or
                    when=="after_click" and "low" in site.begun and op=="inspect_delivery")
            if visible:
                self.assertEqual(tab,tid)
                if surface in {"daily_limit","risk_control"}:
                    return {"error":surface,"detail":"Synthetic platform stop"}
                if surface=="ambiguous":
                    return {"quota_notice":"Synthetic ambiguous reminder"}
                if surface=="post_click_unavailable":
                    return dict(original_dom(tid,op,args),delivery_notice="",snippet="",unavailable="岗位已下线")
                if surface=="conflicting_notices":
                    return dict(original_dom(tid,op,args),failure="Synthetic failure")
                return {"quota_advisory":advisory}
            return original_dom(tid,op,args)

        site.dom=advise
        args=parser().parse_args(["--step","deliver-reviewed","--actor-id","fixture-executor","--job-id","low"])
        with (patch("browser.load_local_plan",return_value=(site.plan,"fixtureDOM")),
              patch.object(Browser,"_native_witness",return_value=True),
              patch.object(Browser,"_request",lambda drv,*a,**kw:site.request(drv,*a,**kw)),
              patch("urllib.request.OpenerDirector.open",side_effect=AssertionError("No network")),
              patch("socket.create_connection",side_effect=AssertionError("No network"))):
            self.assertEqual("local_checks_passed",self.preflight()["data"]["status"])
            self.assertEqual([],site.contacts)
            with exclusive(self.root,step=args.step):
                result=Workflow(self.root,args).run()
        self.assertEqual(prior,ledger.get_operation("original-operation"))
        self.assertIsNone(ledger.get_operation("original-operation/review"))
        return result, actions, observed, site

    def test_exact_soft_advisory_during_predelivery_source_check_does_not_halt_or_count_old_job(self):
        result,actions,observed,site=self.soft_advisory_delivery("before_source")
        self.assertEqual("success",result.get("status"),result)
        self.assertEqual(["dismiss"],actions)
        self.assertLess(observed.index("dismiss"),observed.index("begin"))
        self.assertEqual(2,observed.count("inspect_delivery"))  # before click + after click
        self.assertEqual(["low"],[key for _,key in site.contacts])
        self.assertEqual(1,Ledger(self.root).cumulative_success())
        events=[json.loads(l) for l in (self.root/"run.jsonl").read_text(encoding="utf-8").splitlines()]
        ack=[e for e in events if e.get("event")=="verified_soft_quota_dismissed"]
        self.assertEqual([("predelivery_recheck","好")],[(e.get("stage"),e.get("label")) for e in ack])
        self.assertLess(events.index(ack[0]),next(i for i,e in enumerate(events) if e.get("event")=="contact_intent"))

    def test_exact_soft_advisory_in_postclick_poll(self):
        result,actions,observed,site=self.soft_advisory_delivery("after_click")
        self.assertEqual("success",result.get("status"),result)
        self.assertEqual(["dismiss"],actions)
        i=observed.index("dismiss")
        self.assertEqual("inspect_delivery",observed[i+1])
        self.assertEqual(["low"],[key for _,key in site.contacts])
        rows=Ledger(self.root).confirmed_round_receipts(Checkpoint(self.root).state["round_id"])
        record=next(iter(rows.values()))
        stages=[p["stage"] for p in record["receipt"]["delivery_observations"]]
        self.assertLess(stages.index("begin_acknowledged"),stages.index("quota_acknowledged"))

    def test_exact_soft_advisory_appears_on_first_begin_evaluation_then_one_contact(self):
        result,actions,observed,site=self.soft_advisory_delivery("before_click")
        self.assertEqual("success",result.get("status"),result)
        self.assertEqual(["dismiss"],actions)
        self.assertEqual(["begin","dismiss","begin"],observed[observed.index("begin"):observed.index("begin")+3])
        self.assertEqual(["low"],[key for _,key in site.contacts])

    def test_unknown_prompt_does_not_click_or_send(self):
        result,actions,_,site=self.soft_advisory_delivery("before_source",surface="ambiguous")
        self.assertEqual("comm_limit",result.get("code"),result)
        self.assertEqual([],actions)
        self.assertEqual([],site.contacts)
        self.assertEqual(0,Ledger(self.root).cumulative_success())

    def test_true_cap_never_acknowledges_or_sends(self):
        result,actions,_,site=self.soft_advisory_delivery("before_source",surface="daily_limit")
        self.assertEqual("daily_limit",result.get("code"),result)
        self.assertEqual([],actions)
        self.assertEqual([],site.contacts)
        self.assertEqual(0,Ledger(self.root).cumulative_success())

    def test_guarded_source_rejects_retained_page(self):
        result,actions,_,site=self.soft_advisory_delivery("before_source",retain=True)
        self.assertEqual("comm_limit",result.get("code"),result)
        self.assertEqual([],actions)
        self.assertEqual([],site.contacts)

    def test_explicit_current_soft_label_does_not_substitute_other_control(self):
        result,actions,_,site=self.soft_advisory_delivery("before_source",label="其他")
        self.assertEqual("comm_limit",result.get("code"),result)
        self.assertEqual([],actions)
        self.assertEqual([],site.contacts)

    def test_soft_acknowledgement_alone_does_not_credit_click_or_retry(self):
        result,actions,_,site=self.soft_advisory_delivery("after_click",unconfirmed=True)
        self.assertEqual("unknown",result.get("status"),result)
        self.assertEqual(["dismiss"],actions)
        self.assertEqual(["low"],[key for _,key in site.contacts])
        state=Checkpoint(self.root).state
        self.assertEqual(2,state["unknown_streak"])
        self.assertNotEqual("halted",state["phase"])
        self.assertEqual(0,Ledger(self.root).cumulative_success())

    def test_true_platform_stop_after_click_never_dismisses_or_counts(self):
        result,actions,_,site=self.soft_advisory_delivery("after_click",surface="risk_control")
        self.assertEqual("risk_control",result.get("code"),result)
        self.assertEqual([],actions)
        self.assertEqual(["low"],[key for _,key in site.contacts])
        state=Checkpoint(self.root).state
        self.assertEqual("halted",state["phase"])
        self.assertEqual(0,Ledger(self.root).cumulative_success())

    def test_job_disappearing_after_click_remains_unresolved_not_a_retryable_skip(self):
        result,actions,_,site=self.soft_advisory_delivery("after_click",surface="post_click_unavailable")
        self.assertEqual("unknown",result.get("status"),result)
        self.assertEqual([],actions)
        self.assertEqual(["low"],[key for _,key in site.contacts])
        state=Checkpoint(self.root).state
        ledger=Ledger(self.root)
        self.assertTrue(ledger.seen("low"))
        self.assertEqual(2,state["unknown_streak"])
        self.assertEqual("post_click_unavailable",ledger.unresolved_round_attempts(state["round_id"])[-1]
                         ["receipt"]["evidence_kind"])

    def test_conflicting_success_and_failure_notices_cannot_confirm_or_requeue(self):
        result,actions,_,site=self.soft_advisory_delivery("after_click",surface="conflicting_notices")
        self.assertEqual("unknown",result.get("status"),result)
        self.assertEqual([],actions)
        self.assertEqual(["low"],[key for _,key in site.contacts])
        ledger=Ledger(self.root)
        self.assertTrue(ledger.seen("low"))
        self.assertEqual(0,ledger.cumulative_success())

    def test_operator_label_not_a_grant_or_wrong_role_admission(self):
        self.assertCode("execution_role_denied",self.step("audit-request","--job-id","low",role="fixture-finder"))
        state=Checkpoint(self.root).state
        self.assertEqual(REHEARSAL,state["execution_grant"]["scope"])
        self.assertEqual("workflow_only",state["execution_grant"]["authority_model"])
        self.assertNotIn("sha256",state["execution_grant"]["auditor"])
        self.assertCode("execution_role_denied",self.step("subagent-inbox","--wave-id",self.control["wave_id"],role="fixture-host"))

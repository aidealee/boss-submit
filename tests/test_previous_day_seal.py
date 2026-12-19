"""Verified, local-only previous-day termination and independent new-day startup."""
from datetime import timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from browser import BrowserError
from scripts import serial_loop
from storage import Checkpoint, exclusive, now, read_json, write_json
from test_static_round_quota import ACCOUNT, OLD, plan
import test_static_round_quota as static_fixture
from workflow import fresh_state


class PreviousDaySeal(unittest.TestCase):
    setUp = static_fixture.StaticOldPageHandoff.setUp
    work = "fixture-old-native-work"
    witness = 116
    proofs = {role:{"agent_id":f"fixture-{role}","token":char*64}
              for role,char in zip(("host","executor","auditor"),"abc")}
    next_proof = {"agent_id":"new-fixture-executor","token":"d"*64}

    def seed(self):
        self.controls = []
        self.old_stamp = self.work
        cp=Checkpoint(self.root)
        s=cp.state=fresh_state({"daily_target":None},"fixture",{})
        yesterday=now()-timedelta(days=1)
        s.update(round_id=OLD,round_target=30,date=yesterday.date().isoformat(),session_id="prior",
                 phase="halted",halted_from="parallel_discovery",account_name=ACCOUNT,
                 browser_kind="chrome",bridge_session="boss-submit-old",work_id=self.work,tab_id=114,
                 stop_reason="consecutive_unknown",unknown_streak=3,stop_manual=True,target_met=False,
                 round_plan={"execution_owner":"native_executor","subagent_count":3})
        s["execution_grant"]={**self.grant_data(self.proofs,expiry=now()-timedelta(hours=1)),
                             "round_id":OLD,"session_id":s["session_id"]}
        self.site.tabs[self.witness]=dict(tabId=self.witness,active=True,
                                        url="https://www.zhipin.com/web/geek/job?query=alpha")
        for tid,key in zip(sorted(self.old_tabs),("alpha","beta","gamma")):
            url="https://www.zhipin.com/web/geek/job?query="+key
            self.site.tabs[tid]=dict(tabId=tid,url=url,active=False)
            self.site.owner[tid]="boss-submit-old"
            s.setdefault("source_tabs",{})[str(tid)]=dict(tab_id=tid,session="boss-submit-old",url=url,
                                                       keyword=key,created_in_round=OLD,borrowed=False)
        self.old_operations={}
        for i in range(3):
            key=f"pending-fixture-{i}"
            row=self.ledger.record("prior",{"jobId":key},"unknown","APPROVE",operation_id=key,
                                   attempted_at=yesterday.isoformat(),round_id=OLD,tier="P1",account_name=ACCOUNT)
            self.old_operations[key]=row
            s["results"].append({"jobId":key,"operation_id":key,"status":"unknown"})
        self.ledger.record("prior",{"jobId":"old-delivered"},"success","APPROVE",
                           operation_id="old-delivered",attempted_at=yesterday.isoformat(),
                           round_id=OLD,tier="P1",account_name=ACCOUNT,
                           receipt={"evidence_kind":"delivery_notice"})
        cp.save(refresh_views=False)
        self.original=read_json(cp.path)
        proposed=plan(carry=False)
        proposed["execution_owner"]="native_executor"
        proposed["cross_page_priority"]["static_quota"].update(target=40,protected_min=23,tier_caps={"P4":6})
        write_json(self.profile,proposed)
        next_proofs={**self.proofs,"executor":self.next_proof}
        fresh=self.grant_data(next_proofs)
        fresh["authorization_ref"]="fixture new-day instruction, distinct from the prior day"
        write_json(self.grant,fresh)

    def grant_data(self, proofs, expiry=None):
        return dict(scope="coordinate_and_contact",authorization_ref="synthetic fixture only",
                    expires_at=(expiry or now()+timedelta(minutes=20)).isoformat(),daemon_url="http://127.0.0.1:1",
                    **{r:{"agent_id":x["agent_id"],"sha256":sha256(x["token"].encode()).hexdigest()} for r,x in proofs.items()})

    def request(self, driver, route, payload=None, timeout=None):
        if route=="/status":
            return dict(self.site.request(driver,route,payload,timeout),extension_version="2.0.43")
        cmd,session=payload["action"],payload["session"]
        key=payload["args"].get("tabId")
        self.controls.append((session,cmd,key))
        if session=="boss-submit-old":
            self.assertIn(cmd,{"list_tabs","list_browser_tabs"})
        self.assertNotIn(cmd,{"close_tab","finish_browser_work","mark_tab"})
        response=static_fixture.StaticOldPageHandoff.request(self,driver,route,payload,timeout)
        if session=="boss-submit-old" and cmd=="list_tabs":
            response["data"]["workId"]=self.old_stamp
        return response

    def cli(self,step,*args,role="host",proof=None,declared=None):
        cmd=["boss-submit","--step",step,"--work-dir",str(self.root),*args]
        if declared:
            cmd+=["--actor-id",declared]
        if role or proof is not None:
            cmd+=["--role-stdin"]
        identity=proof if proof is not None else self.proofs.get(role)
        stdin=io.TextIOWrapper(io.BytesIO(json.dumps(identity).encode("utf8")),encoding="utf8")
        with patch("sys.argv",cmd),patch("sys.stdin",stdin),patch("sys.stdout",new_callable=io.StringIO) as capture:
            serial_loop.main()
        payload=json.loads(capture.getvalue())
        return payload.get("data",payload.get("error"))

    def close_yesterday(self,**kwargs):
        return self.cli("seal-previous-day","--old-round-id",OLD,"--reason","Earlier explicit stop from the fixture owner",**kwargs)

    def start_today(self):
        role = ({"role":None,"declared":self.next_proof["agent_id"]}
                if read_json(self.profile)["execution_owner"]=="operational_executor"
                else {"proof":self.next_proof})
        return self.cli("init","--new-round","--execution-grant-file",str(self.grant),
                        "--round-plan",str(self.profile),"--additional","40",**role)

    def use_workflow_only(self):
        cp=Checkpoint(self.root)
        cp.state["round_plan"]["execution_owner"]="operational_executor"
        cp.state["execution_grant"]["authority_model"]="workflow_only"
        for role in self.proofs:
            cp.state["execution_grant"][role].pop("sha256")
        cp.save(refresh_views=False)
        self.original=read_json(cp.path)
        new_grant=read_json(self.grant)
        new_grant["authority_model"]="workflow_only"
        for role in self.proofs:
            new_grant[role].pop("sha256")
        new_plan=read_json(self.profile)
        new_plan["execution_owner"]="operational_executor"
        write_json(self.profile,new_plan)
        write_json(self.grant,new_grant)

    def finish_manual_tab_fixture(self):
        for tid in self.old_tabs:
            del self.site.tabs[tid]
        self.old_stamp="stable-empty-session-stamp"


    def no_browser_work(self):
        self.assertFalse(self.controls)
        self.assertFalse(self.site.contacts)
        self.assertFalse(self.new_opens)

    def test_authentic_host_seals_cross_day_then_same_account_init_preserves_all_original_unknowns(self):
        self.assertEqual("execution_role_expired",self.cli("end-round",role="executor")["code"])
        self.assertEqual("page_limit_reached",self.start_today()["code"])
        self.assertFalse(self.new_opens)
        self.assertFalse((self.root/"inactive_rounds").exists())
        self.controls.clear()
        self.assertEqual(OLD,self.close_yesterday()["sealed_old_round"])
        self.no_browser_work()
        self.assertTrue(self.close_yesterday()["already_sealed"])
        self.no_browser_work()
        archive,=list((self.root/"ended_rounds").glob("*.json"))
        self.assertEqual(self.original,read_json(archive))
        self.assertEqual("page_limit_reached",self.start_today()["code"])  # Previous tabs still exist.
        self.assertFalse(self.new_opens)
        for tid in self.old_tabs:
            del self.site.tabs[tid]  # Physical closure supplied by fixture owner; not by the Skill.
        self.old_stamp=None  # An empty original segment may no longer return a work ID.
        result=self.start_today()
        self.assertNotIn("code",result,result)
        state=Checkpoint(self.root).state
        self.assertNotEqual(OLD,state["round_id"])
        self.assertEqual((0,40),(result["round_confirmed"],result["remaining"]))
        self.assertEqual(1,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.today_success())
        self.assertEqual(self.old_operations.keys(),self.ledger.delivery_blocks(state,self.old_operations))
        self.assertEqual(self.old_operations,{k:self.ledger.get_operation(k) for k in self.old_operations})
        self.assertEqual([0],self.new_opens)
        self.assertIn(self.site.user_tab,self.site.tabs)
        self.assertFalse(any(tid==self.site.user_tab for _,_,tid in self.controls))
        self.assertTrue(any(op=="attach_tab" and tid==self.witness for _,op,tid in self.controls))
        self.assertFalse(self.site.contacts)

    def test_crash_after_archiving_can_retry_without_another_archive_or_contact(self):
        checkpoint=Checkpoint(self.root).path
        original_bytes=checkpoint.read_bytes()
        with patch.object(Checkpoint,"save",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.close_yesterday()
        archive,=list((self.root/"ended_rounds").glob("*.json"))
        self.assertEqual(original_bytes,checkpoint.read_bytes())
        archived=archive.read_bytes()
        self.assertEqual(OLD,self.close_yesterday()["sealed_old_round"])
        self.assertEqual(archived,archive.read_bytes())
        self.assertEqual(self.old_operations,{k:self.ledger.get_operation(k) for k in self.old_operations})
        self.no_browser_work()

    def test_weak_label_cannot_seal_and_strong_credential_is_expected_old_host(self):
        cp=Checkpoint(self.root)
        self.assertEqual("execution_role_denied",self.close_yesterday(role="executor")["code"])
        self.assertEqual("prior_round_mismatch",self.cli("seal-previous-day","--old-round-id","wrong",
                                                       "--reason","synthetic fixture")["code"])
        cp.state["round_plan"]["execution_owner"]="operational_executor"
        cp.state["execution_grant"]["authority_model"]="workflow_only"
        for name in self.proofs:
            cp.state["execution_grant"][name].pop("sha256")
        cp.save(refresh_views=False)
        saved=cp.path.read_bytes()
        self.assertEqual("prior_host_unverified",self.close_yesterday(role=None,declared="fixture-host")["code"])
        self.assertEqual(saved,cp.path.read_bytes())
        self.assertFalse((self.root/"ended_rounds").exists())
        self.no_browser_work()

    def test_same_day_inflight_pending_audit_and_real_platform_marker_all_fail_closed(self):
        checkpoint=Checkpoint(self.root).path
        for patch_state,code in (
                ({"date":now().date().isoformat()},"prior_date_unverified"),
                ({"inflight":{"jobId":"attempt-in-progress"}},"prior_round_not_settled"),
                ({"subagent_wave":{"id":"still-active"}},"prior_round_not_settled"),
                ({"execution_audits":{"pending-fixture-0":{"request":"active-review"}}},"prior_round_not_settled"),
                ({"serial_safety_incident":{"code":"risk_control"}},"prior_round_not_settled")):
            with self.subTest(patch=patch_state):
                write_json(checkpoint,dict(self.original,**patch_state))
                saved=checkpoint.read_bytes()
                self.assertEqual(code,self.close_yesterday()["code"])
                self.assertEqual(saved,checkpoint.read_bytes())
        write_json(checkpoint,self.original)
        with exclusive(self.root,step="deliver-reviewed"):
            self.assertEqual("run_locked",self.close_yesterday()["code"])
        marker=self.root/"batch_delivery_stop.json"
        for code in ("daily_limit","risk_control","comm_limit","account_mismatch"):
            write_json(marker,{"code":code,"at":self.original["execution_grant"]["expires_at"]})
            saved=marker.read_bytes()
            self.assertEqual("prior_round_not_settled",self.close_yesterday()["code"])
            self.assertEqual(saved,marker.read_bytes())
        self.assertFalse((self.root/"ended_rounds").exists())
        self.no_browser_work()

    def test_successor_wont_erase_original_platform_or_open_on_account_mismatch_ambiguity(self):
        self.close_yesterday()
        cp=Checkpoint(self.root).path
        unchanged=cp.read_bytes()
        archive,=list((self.root/"ended_rounds").glob("*.json"))
        for tid in self.old_tabs:
            del self.site.tabs[tid]
        marker=self.root/"batch_delivery_stop.json"
        write_json(marker,{"code":"daily_limit","at":self.original["execution_grant"]["expires_at"]})
        original_marker=marker.read_bytes()
        self.assertEqual("prior_round_not_settled",self.start_today()["code"])
        self.assertEqual(original_marker,marker.read_bytes())
        marker.unlink()
        self.old_stamp="different-unverified-work"
        self.assertEqual("page_limit_reached",self.start_today()["code"])
        self.old_stamp=None
        for stop in ("account_mismatch","daily_limit","auth_fail"):
            with patch("round_lifecycle.Browser.verify_current_account",side_effect=BrowserError(stop,"fixture")):
                self.assertEqual(stop,self.start_today()["code"])
                self.assertEqual(unchanged,cp.read_bytes())
        archived=read_json(archive)
        write_json(archive,dict(archived,unverified_edit=True))
        self.assertEqual("prior_seal_unverified",self.start_today()["code"])
        self.assertEqual(unchanged,cp.read_bytes())
        self.assertFalse(self.new_opens)
        self.assertFalse(self.site.contacts)

    def checked_independent_day(self,mode):
        checkpoint=Checkpoint(self.root).path
        prior=checkpoint.read_bytes()
        self.assertEqual("page_limit_reached",self.start_today()["code"])
        self.assertEqual(prior,checkpoint.read_bytes())
        self.assertFalse((self.root/"inactive_rounds").exists())
        self.finish_manual_tab_fixture()
        result=self.start_today()
        self.assertNotIn("code",result,result)
        new=Checkpoint(self.root).state
        self.assertEqual(mode,new["round_plan"]["execution_owner"])
        self.assertNotEqual(OLD,new["round_id"])
        self.assertEqual((0,40),(result["round_confirmed"],result["remaining"]))
        snapshot,=list((self.root/"inactive_rounds").glob("*.json"))
        self.assertEqual(self.original,read_json(snapshot))
        self.assertEqual("halted",read_json(snapshot)["phase"])
        self.assertFalse((self.root/"ended_rounds").exists())
        self.assertEqual(self.old_operations.keys(),self.ledger.delivery_blocks(new,self.old_operations))
        self.assertEqual(self.old_operations,{k:self.ledger.get_operation(k) for k in self.old_operations})
        self.assertEqual(1,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.today_success())
        self.assertFalse(self.site.contacts)
        self.assertIn(self.site.user_tab,self.site.tabs)
        self.assertFalse(any(tid==self.site.user_tab for _,_,tid in self.controls))
        self.assertTrue(any(op=="attach_tab" and tid==self.witness for _,op,tid in self.controls))
        self.assertEqual([0],self.new_opens)

    def test_independent_new_day_does_not_need_yesterdays_strong_role_seal(self):
        self.checked_independent_day("native_executor")
        self.assertEqual("execution_role_denied",self.cli("resume",role="executor")["code"])

    def test_existing_workflow_only_round_can_start_a_different_day_without_any_old_role_proof(self):
        self.use_workflow_only()
        self.assertEqual("prior_host_unverified",self.close_yesterday(role=None,declared="fixture-host")["code"])
        self.checked_independent_day("operational_executor")
        self.assertEqual("execution_role_denied",self.cli("resume",role=None,declared="fixture-executor")["code"])

    def test_new_day_wont_adopt_old_grant_change_tools_cross_platform_guard_or_ignore_todays_unknown(self):
        self.use_workflow_only()
        self.finish_manual_tab_fixture()
        checkpoint=Checkpoint(self.root).path
        original=checkpoint.read_bytes()
        grant=read_json(self.grant)
        for bad in ({"authorization_ref":self.original["execution_grant"]["authorization_ref"]},
                    {"daemon_url":"http://127.0.0.1:2"}):
            write_json(self.grant,dict(grant,**bad))
            self.assertEqual("new_day_intent_unverified",self.start_today()["code"])
        write_json(self.grant,grant)
        for changed,expected in (
                ({"date":now().date().isoformat()},"execution_role_denied"),
                ({"inflight":{"jobId":"old-actual-attempt"}},"prior_round_not_settled"),
                ({"subagent_wave":{"id":"old-live-readers"}},"prior_round_not_settled"),
                ({"subagent_wave":{"id":"old-live-readers"},"drain_approved":{"reason":"old only"}},"prior_round_not_settled"),
                ({"serial_safety_incident":{"code":"auth_fail"}},"prior_round_not_settled")):
            write_json(checkpoint,dict(self.original,**changed))
            saved=checkpoint.read_bytes()
            self.assertEqual(expected,self.start_today()["code"])
            self.assertEqual(saved,checkpoint.read_bytes())
        write_json(checkpoint,self.original)
        with exclusive(self.root,step="deliver-reviewed"):
            self.assertEqual("run_locked",self.start_today()["code"])
        marker=self.root/"batch_delivery_stop.json"
        write_json(marker,{"code":"daily_limit","at":self.original["execution_grant"]["expires_at"]})
        untouched=marker.read_bytes()
        self.assertEqual("prior_round_not_settled",self.start_today()["code"])
        self.assertEqual(untouched,marker.read_bytes())
        marker.unlink()
        with patch("round_lifecycle.Browser.verify_current_account",side_effect=BrowserError("daily_limit","true live cap fixture")):
            self.assertEqual("daily_limit",self.start_today()["code"])
        with patch("round_lifecycle.Browser.verify_current_account",return_value={"user":"different-account"}):
            self.assertEqual("account_mismatch",self.start_today()["code"])
        self.ledger.record("other",{"jobId":"this-day-unknown"},"unknown","APPROVE",
                           operation_id="this-day-unknown",round_id="this-day",account_name=ACCOUNT)
        self.assertEqual("current_day_receipt_hold",self.start_today()["code"])
        self.assertEqual(self.original,read_json(checkpoint))
        self.assertFalse((self.root/"inactive_rounds").exists())
        self.assertFalse(self.new_opens)
        self.assertFalse(self.site.contacts)

    def test_restart_reuses_an_identical_original_snapshot_and_never_ends_the_old_round(self):
        self.use_workflow_only()
        self.finish_manual_tab_fixture()
        cp=Checkpoint(self.root).path
        original=cp.read_bytes()
        with patch.object(Checkpoint,"save",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.start_today()
        self.assertEqual(original,cp.read_bytes())
        snapshot,=list((self.root/"inactive_rounds").glob("*.json"))
        archived=snapshot.read_bytes()
        self.assertEqual(self.original,read_json(snapshot))
        self.assertFalse(self.new_opens)
        self.assertNotIn("code",self.start_today())
        self.assertEqual(archived,snapshot.read_bytes())
        self.assertFalse((self.root/"ended_rounds").exists())
        self.assertFalse(self.site.contacts)

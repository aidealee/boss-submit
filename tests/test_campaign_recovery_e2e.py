"""Full synthetic BOSS round using the normal coordinator and three signed readers."""
from datetime import timedelta
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from browser import Browser
from ledger import Ledger
from scripts import serial_loop
from storage import exclusive, now, read_json, write_json
import test_recommendation_pool as rec_fixture
from test_round_workflow import DUTIES, PAY, FIRST, LATER
import test_round_workflow as serial_fixture
from workflow import Workflow


class CampaignRecovery(unittest.TestCase):
    setUp = rec_fixture.RecommendationPool.setUp
    state = rec_fixture.RecommendationPool.state
    worker = rec_fixture.RecommendationPool.worker
    cycle = rec_fixture.RecommendationPool.cycle
    drain = rec_fixture.RecommendationPool.drain

    def step(self, step, *args, actor="campaign-executor"):
        if step == "init":
            path = Path(args[args.index("--round-plan") + 1])
            plan = read_json(path)
            plan["execution_owner"] = "operational_executor"
            plan["cross_page_priority"]["immediate_tiers"]=[FIRST,LATER]
            write_json(path, plan)
            grant = self.root / "test-role-grant.json"
            write_json(grant, {
                "authority_model":"workflow_only",
                "scope":"coordinate_and_contact",
                "authorization_ref":"offline campaign test: not live authority",
                "expires_at":(now()+timedelta(minutes=15)).isoformat(),
                "daemon_url":"http://127.0.0.1:1",
                "executor":{"agent_id":"campaign-executor"},
                "auditor":{"agent_id":"campaign-auditor"},
                "host":{"agent_id":"campaign-host"},
            })
            args = (*args, "--execution-grant-file", str(grant))
        argv = ["boss-submit","--work-dir",str(self.root),"--actor-id",actor,"--step",step,*args]
        if step=="subagent-pump":
            argv+=["--wait-seconds","0"]
        # Invoke the public CLI dispatcher: parser, step validation, locks, and
        # Browser/Workflow delivery code are not replaced by test adapters.
        with patch("sys.stdout",new_callable=io.StringIO) as out, patch("sys.argv",argv):
            result = serial_loop.main()
        payload = json.loads(out.getvalue())
        self.assertIn(result,(0,2,3),payload)
        return payload.get("data") if "data" in payload else payload.get("error",{})

    def register(self, batch, ids):
        case=self.root/"three-readers.json"
        write_json(case,{"wave_id":batch["wave_id"],"parent_id":"campaign-executor","agents":[
            {"slot":slot,"agent_id":actor} for slot,actor in enumerate(ids,start=1)]})
        return self.step("subagent-register","--agents-file",str(case))

    def review(self,ticket):
        actor=f"fixture-child-{ticket['slot']}"
        row=self.worker(ticket,"read")
        if row["status"]=="review":
            jd=row["job"]
            self.assertEqual((jd["source_tab_id"],row["review_criteria"]),
                             (ticket["tab_id"],"Read the example duties."))
            decision=serial_fixture.RoundWorkflow.approval(jd["jobId"])
            if jd["jobId"].startswith("retired-"):
                decision.update(decision="REJECT",reason="Fixture only: unrelated work.")
                decision["sub"]["function"]["verdict"]="FAIL"
            else:
                decision["tier"]=FIRST if jd["jobId"]=="high" else LATER
            row=self.worker(ticket,"submit",decision=decision)
        return {"slot":ticket["slot"],"agent_id":actor,"receipt":row["receipt"]}

    def native_transport(self):
        self.work={}
        self.finished=[]
        calls=[]
        base=self.bridge.request
        def respond(driver,route,payload=None,timeout=None):
            if route=="/status":
                result=base(driver,route,payload,timeout)
                result["extension_version"]="2.0.43"
                return result
            sid,p,cmd=payload["session"],payload["args"],payload["action"]
            calls.append((sid,cmd,p.get("tabId")))
            segment=self.work.setdefault(sid,f"fixture-work-{len(self.work)}")
            if cmd=="finish_browser_work":
                self.assertEqual({"workId":segment},p)
                self.assertFalse(self.state.get("inflight"))
                self.assertFalse(self.state.get("subagent_wave"))
                ids=[k for k,t in self.bridge.tabs.items()
                     if self.bridge.owner.get(k)==sid and t["active"] is False and not self.bridge.marked.get(k)]
                for k in ids:
                    del self.bridge.tabs[k]
                self.bridge.closed.extend(ids)
                self.finished.append((sid,segment,frozenset(ids)))
                self.work[sid]=segment+"-next"
                return {"ok":True,"data":{"success":True,"closedTabIds":ids,"closed":len(ids),
                                            "failedTabs":[],"workId":self.work[sid]}}
            result=base(driver,route,payload,timeout)
            if cmd in {"list_tabs","navigate","attach_tab"} and result.get("ok"):
                result["data"]["workId"]=segment
            return result
        for stub in (patch.object(self.bridge,"request",side_effect=respond),
                     patch("socket.create_connection",side_effect=AssertionError("No sockets in campaign"))):
            stub.start()
            self.addCleanup(stub.stop)
        return calls

    def audit(self,jid, *, alternate_tier=False):
        request=self.step("audit-request","--job-id",jid)
        stamp=request["audit_id"]
        read=self.step("audit-read","--job-id",jid,"--audit-id",stamp,actor="campaign-auditor")
        self.assertIn(DUTIES,read["jd"]["jd_text"])
        self.assertNotIn("decision",read)
        path=self.root/"independent-verdict.json"
        write_json(path,dict(jobId=jid,audit_id=stamp,verdict="APPROVE",
                             tier=FIRST if (jid == "high") != alternate_tier else LATER,reason=DUTIES+" "+PAY))
        out=self.step("audit-submit","--job-id",jid,"--audit-id",stamp,
                      "--audit-file",str(path),actor="campaign-auditor")
        for origin in ("fixture-child-1","campaign-auditor"):
            witness=self.step("audit-witness","--job-id",jid,"--audit-id",stamp,
                        "--audit-origin",origin,"--audit-digest",out["audit_digest"])
            if origin!="campaign-auditor":
                self.assertEqual("audit_witness_mismatch",witness["code"])
            else:
                self.assertEqual("witnessed",witness["state"])
                self.assertEqual(out["audit_digest"],self.state["execution_audits"][jid]["witness"]["digest"])
        local=self.step("delivery-preflight","--job-id",jid)
        if alternate_tier:
            self.assertEqual("audit_mismatch",local["code"])
        else:
            self.assertEqual(("local_checks_passed",False),(local["status"],local["browser_checked"]))

    def next_job(self):
        for _ in range(12):
            s=self.state
            if s["phase"] in {"queue","decide"} and s.get("queue"):
                return s["queue"][s["next_index"]-1]["jobId"]
            wave=s.get("subagent_wave") or self.step("subagent-dispatch")
            tickets=wave.get("tickets")
            if not tickets:
                self.fail(("No verified next fake candidate",s["phase"],wave.get("next")))
            self.wave=wave.get("wave_id") or wave["id"]
            self.drain(tickets)
        self.fail("Did not schedule a fixture candidate")

    def test_native_differently_tiered_audit_closes_without_contact_and_recognizes_only_same_card(self):
        from parallel_lanes import recorded_recommendation
        self.native_transport()
        jid = "low"
        rec_fixture.RecommendationPool.start(self,[[jid],["retired-1"],["retired-2"]],goal=4)
        self.assertEqual(jid,self.next_job())
        self.audit(jid,alternate_tier=True)
        before=len(self.bridge.details)
        result=self.step("deliver-reviewed","--job-id",jid)
        self.assertEqual("independent_audit_hold",result["code_detail"])
        state=self.state
        candidate=state["cross_page"]["candidates"][jid]
        original=candidate["job"]
        self.assertEqual(("incomplete",LATER),(candidate["status"],candidate["decision"]["tier"]))
        self.assertEqual(("APPROVE",FIRST),(state["execution_audits"][jid]["verdict"],state["execution_audits"][jid]["tier"]))
        self.assertEqual("independent_audit_hold",recorded_recommendation(state,original))
        self.assertIsNone(recorded_recommendation(state,{**original,"salary":"New visible amount"}))
        self.assertEqual(before,len(self.bridge.details))
        self.assertFalse(self.bridge.contacts or state.get("inflight"))
        self.assertFalse(Ledger(self.root,readonly=True).unresolved_round_attempts(state["round_id"]))
        self.assertEqual(0,Ledger(self.root,readonly=True).confirmed_round_success(state["round_id"]))

    def witnessed_job_id(self, jid, href):
        self.native_transport()
        dom = self.bridge.dom
        def scoped_card(tid, op, args):
            result = dom(tid, op, args)
            if href and op == "cards":
                for card in result["jobs"]:
                    if card["jobId"] == jid:
                        card["href"] = href
            return result
        mock = patch.object(self.bridge, "dom", side_effect=scoped_card)
        mock.start()
        self.addCleanup(mock.stop)
        tickets = rec_fixture.RecommendationPool.start(self,[[jid],[jid],["retired-1"]],goal=4)
        self.drain(tickets)
        self.assertEqual(jid,self.next_job())
        self.assertEqual([jid],[j["jobId"] for j in self.state["queue"]])

    def test_native_job_id_suffix_routes_exactly_only_through_independent_audit(self):
        key = "fixtureOpaque-0_1~"
        self.witnessed_job_id(key,f"/job_detail/{key}.html")
        self.assertEqual(f"audit-request --job-id {key}",self.step("executor-next")["next"])
        self.assertEqual("audit_mismatch",self.step("audit-request","--job-id",key[:-1])["code"])
        for name in ("read","write-decision","decide"):
            self.assertEqual("execution_role_denied",self.step(name,"--index","1")["code"])
        self.assertEqual("audit_required",self.step("deliver-reviewed","--job-id",key)["code"])
        self.audit(key)  # Includes the real, read-only preflight without contact.
        self.assertEqual(f"deliver-reviewed --job-id {key}",self.step("executor-next")["next"])
        st = self.state
        ledger = Ledger(self.root)
        ledger.record(st["session_id"],{"jobId":key,"account_name":st["account_name"]},
                      "unknown","APPROVE",operation_id="fixture/original-old-attempt",
                      round_id=st["round_id"],tier=LATER)
        self.assertEqual({key},ledger.delivery_blocks(st,(key,key[:-1])))
        self.assertEqual("already_recorded",self.step("delivery-preflight","--job-id",key)["code"])
        self.assertFalse(self.bridge.contacts)

    def test_native_job_id_with_unsafe_terminal_marks_is_not_routed_or_audited(self):
        key = "fixtureOpaque~~"
        self.witnessed_job_id(key,f"/job_detail/{key}.html")
        self.assertIsNone(self.step("executor-next")["next"])
        saved = (self.root/"serial_progress.json").read_bytes()
        for name in ("audit-request","deliver-reviewed"):
            self.assertEqual("job_identity_unverified",self.step(name,"--job-id",key)["code"])
        self.assertEqual("execution_role_denied",self.step("read","--index","1")["code"])
        self.assertEqual(saved,(self.root/"serial_progress.json").read_bytes())
        self.assertFalse(self.bridge.contacts)

    def test_executor_guidance_and_immutable_audit_share_one_disposition(self):
        key="synthetic-audit"
        self.witnessed_job_id(key,None)
        first=self.step("audit-request","--job-id",key)
        stamp=first["audit_id"]
        path=self.root/"offline-verdict.json"
        write_json(path, dict(jobId=key,audit_id=stamp,tier=None,verdict="HOLD",reason="Offline JD ambiguity."))
        submit=("--job-id",key,"--audit-id",stamp,"--audit-file",str(path))
        result=self.step("audit-submit",*submit,actor="campaign-auditor")
        witness=("--job-id",key,"--audit-id",stamp,"--audit-origin","campaign-auditor",
                 "--audit-digest",result["audit_digest"])
        self.assertEqual("wait-native-audit-witness",self.step("executor-next")["next"])
        self.step("audit-witness",*witness)
        hint=self.step("executor-next")
        self.assertEqual("close_without_contact",hint["audit"]["disposition"])
        with patch("storage.Checkpoint.save",side_effect=AssertionError("Already committed exact evidence")):
            self.assertEqual(result,self.step("audit-submit",*submit,actor="campaign-auditor"))
            self.assertEqual("witnessed", self.step("audit-witness",*witness)["state"])
        self.assertEqual("incomplete",self.step("deliver-reviewed","--job-id",key)["status"])
        self.assertFalse(self.bridge.contacts)

    def test_executor_advice_never_offers_send_when_native_review_proof_is_missing(self):
        import storage
        key="synthetic-stale-audit"
        self.witnessed_job_id(key,None)
        cp=storage.Checkpoint(self.root)
        cp.state["jd_reviews"][key].pop("agent_id")
        cp.save(refresh_views=False)
        hint=self.step("executor-next")
        self.assertEqual(("wait_scope","audit_unavailable",None),
                         (hint["mode"],hint["reason"],hint["next"]))
        self.assertEqual("audit_unavailable",self.step("deliver-reviewed","--job-id",key)["code"])
        self.assertFalse(self.bridge.contacts)

    def test_three_lane_rotation_then_contact_crash_pause_positive_recovery_and_next_round(self):
        controls=self.native_transport()
        retired=rec_fixture.RecommendationPool.start(self,[["retired-1"],["retired-2"],["retired-3"]],
                replacements=[["high","unknown-a"],["unknown-b"],["unknown-c"]],stalled=[0,1,2],goal=4)
        old={t["tab_id"] for t in retired}
        self.assertEqual(3,len(old))
        self.assertTrue(all(self.selections[t]=={"example","training"} for t in old))
        waiting=self.drain(retired)
        self.assertEqual("recheck-source-slots",waiting["next"])
        turnover=self.step("recheck-source-slots")
        self.assertEqual(old,set(turnover["verified_closed_tab_ids"]))
        groups=self.step("subagent-dispatch")
        fresh={t["tab_id"] for t in groups["tickets"]}
        self.assertEqual(3,len(fresh))
        self.assertFalse(fresh & old)
        self.wave=groups["wave_id"]
        self.register(groups, [f"fixture-child-{i}" for i in range(1,4)])
        ready=self.drain(groups["tickets"])
        self.assertGreaterEqual(len(self.state["cross_page"]["candidates"]),3)
        self.assertTrue(self.state["queue"],(self.state["phase"],ready.get("next"),
                                           self.state["cross_page"].get("deferred_keywords")))
        original_round=self.state["round_id"]
        self.assertEqual("high",self.state["queue"][0]["jobId"])
        self.audit("high")
        low_receipts={"unknown-a","unknown-b","unknown-c"}
        self.bridge.unconfirmed.update(low_receipts)
        dom=self.bridge.dom
        sent_ack=[]
        def contact_probe(tid,op,args):
            selected=self.bridge.selected.get(tid)
            if selected=="high" and not sent_ack and "high" not in self.bridge.begun:
                advisory={"used":120,"remaining":30,"label":"好","url":self.bridge.tabs[tid]["url"]}
                if op=="dismiss":
                    self.assertEqual((True,advisory),(args.get("quotaAdvisoryOnly"),args.get("quotaAdvisory")))
                    sent_ack.append(tid)
                    return {"quota_acknowledged":True}
                if op=="begin":
                    return {"quota_advisory":advisory}
            result=dom(tid,op,args)
            if selected=="high" and op=="begin":
                result["receiptTarget"]={"jobId":"high","bossId":"fixture-peer-only"}
            if selected=="high" and op=="inspect_delivery" and "high" in self.bridge.begun:
                result.update(delivery_notice="已向BOSS发送消息",snippet="已向BOSS发送消息",
                              receipt_binding="begin_bound_greeting")
            return result

        with patch.object(self.bridge,"dom",side_effect=contact_probe):
            # Receipt exists in the durable intent, then the process dies before
            # it commits the original row. The next command starts a fresh Workflow.
            with patch.object(Workflow,"commit",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.step("deliver-reviewed","--job-id","high")
            intent=self.state["inflight"]
            self.assertIn("guarded_delivery_receipt",intent)
            ledger=Ledger(self.root)
            self.assertIsNone(ledger.get_operation(intent["operation_id"]))
            self.assertEqual(1,len(sent_ack))
            before=len(controls)
            for _ in range(2):
                recovered=self.step("reconcile","--job-id","high","--operation-id",intent["operation_id"])
                self.assertEqual(1,recovered["round_confirmed"])
            self.assertEqual(before,len(controls))
            for i in range(len(low_receipts)):
                jid=self.next_job()
                self.assertIn(jid,low_receipts)
                self.audit(jid)
                result=self.step("deliver-reviewed","--job-id",jid)
                if i==0:
                    self.assertEqual(("unknown","retain_and_continue"),
                                     (result["status"],result["receipt_follow_up"]))
                    guide=self.step("executor-next")
                    self.assertEqual("continue_round",guide["mode"])
                    self.assertNotIn(guide["next"],{"reconcile",None})
                    rows=ledger.unresolved_round_attempts(original_round)
                    self.assertEqual([jid],[r["jobId"] for r in rows])
                    self.assertTrue(ledger.delivery_blocks(self.state,(jid,)))
                    self.assertEqual(1,ledger.confirmed_round_success(original_round))

        self.assertCountEqual([k for _,k in self.bridge.contacts], ["high",*low_receipts])
        halted=self.state
        self.assertEqual(("halted","consecutive_unknown",3),
                         (halted["phase"],halted["stop_reason"],halted["unknown_streak"]))
        count=len(controls)
        held=self.step("resume")
        self.assertEqual("consecutive_unknown",held["code"])
        checkpoint=self.root/"serial_progress.json"
        unchanged=checkpoint.read_bytes()
        guide=self.step("executor-next")
        self.assertEqual(("receipt_only","consecutive_unknown",None,False),
                         (guide["mode"],guide["reason"],guide["next"],guide["browser_checked"]))
        self.assertCountEqual([x["jobId"] for x in guide["pending"]],low_receipts)
        self.assertNotIn("optional_page_recheck",guide)
        # The real lost-receipt shape contains no retained delivery observation.
        # Even if the user closes the old task pages, this is not a reconciliation.
        for tid in fresh:
            del self.bridge.tabs[tid]
        self.assertEqual(guide,self.step("executor-next"))
        self.assertEqual(unchanged,checkpoint.read_bytes())
        self.assertEqual(count,len(controls))
        # Expired authority and the original receipt hold are independent.
        # Looking at either neither changes the old data nor restores authority.
        expired_state=json.loads(unchanged)
        expired_state["execution_grant"]["expires_at"]=(now()-timedelta(seconds=1)).isoformat()
        write_json(checkpoint,expired_state)
        expired_bytes=checkpoint.read_bytes()
        for name in ("executor-next","resume"):
            self.assertEqual("execution_role_expired",self.step(name)["code"])
        view=self.step("status")
        self.assertEqual(("execution_role_expired",None,"consecutive_unknown",1),
                         (view["execution_authorization"],view["next"],view["stop_reason"],view["round_confirmed"]))
        self.assertEqual({"same_round_renewal_supported":False,"round_stop_reason":"consecutive_unknown",
                          "browser_checked":False},view["execution_authorization_hold"])
        fresh=self.root/"not-an-expiry-replacement-plan.json"
        write_json(fresh,read_json(self.root/"plan.json"))
        self.assertEqual("execution_role_denied",self.step("init","--round-plan",str(fresh),"--new-round","--additional","4")["code"])
        self.assertEqual(expired_bytes,checkpoint.read_bytes())
        self.assertEqual(count,len(controls))
        checkpoint.write_bytes(unchanged)  # Restore the fixture grant only.
        pending=ledger.unresolved_round_attempts(original_round)
        for i,row in enumerate(pending):
            # In this fixture the independent positive proof is furnished;
            # button-only evidence or a missing notice cannot reach this call.
            self.step("reconcile","--job-id",row["jobId"],"--operation-id",row["operation_id"],
                      "--outcome","success","--reason","Exact matching synthetic delivery from the original operation")
            if i==0:
                resume=self.step("executor-next")
                self.assertEqual(("recheck","receipt_streak_resolved","resume"),
                                 (resume["mode"],resume["reason"],resume["next"]))
        self.assertEqual("finish_round",self.step("executor-next")["mode"])
        self.step("finish")
        end=self.step("executor-next")
        self.assertEqual(("wait_scope",None),(end["mode"],end["next"]))
        self.assertEqual(4,ledger.confirmed_round_success(original_round))
        self.assertEqual("finished",self.state["phase"])

        destination=self.root/"second-round-plan.json"
        write_json(destination,read_json(self.root/"plan.json"))
        next_round=self.step("init","--round-plan",str(destination),"--new-round","--additional","4")
        self.assertNotIn("code",next_round,next_round)
        self.assertNotEqual(original_round,self.state["round_id"])
        self.assertEqual(0,ledger.confirmed_round_success(self.state["round_id"]))
        self.assertEqual(4,ledger.confirmed_round_success(original_round))
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertEqual([],[x for x in controls if x[2]==self.bridge.user_tab])
        self.assertEqual(4,len(self.bridge.contacts))


    def test_executor_checks_only_proven_closed_task_slot_without_waiting_for_dot(self):
        traffic=self.native_transport()
        retired=rec_fixture.RecommendationPool.start(self,
            [["retired-1"],["retired-2"],["retired-3"]],
            replacements=[["draft-1"],["draft-2"],["draft-3"]],stalled=[0,1,2],goal=4)
        old=[t["tab_id"] for t in retired]
        self.assertEqual("recheck-source-slots",self.drain(retired)["next"])
        # Keep other two list pages and an unrelated user page present.
        del self.bridge.tabs[old[0]]
        checkpoint=self.root/"serial_progress.json"
        saved=checkpoint.read_bytes()
        n=len(traffic)
        hint=self.step("executor-next")
        self.assertEqual(("continue_round","recheck-source-slots",False,False),
                         (hint["mode"],hint["next"],hint["browser_checked"],hint["delivery_attempted"]))
        self.assertEqual(set(old),set(hint["optional_page_recheck"]["tab_ids"]))
        self.assertEqual(saved,checkpoint.read_bytes())
        self.assertEqual(n,len(traffic))
        self.assertEqual("execution_role_denied",self.step("executor-next",actor="campaign-host")["code"])
        self.assertEqual("execution_role_denied",self.step("executor-next",actor="campaign-auditor")["code"])
        with exclusive(self.root,step="deliver-reviewed"):
            self.assertEqual("wait_lock",self.step("executor-next")["mode"])
        self.assertEqual(n,len(traffic))
        marker=self.root/"batch_delivery_stop.json"
        for code in ("daily_limit","risk_control","auth_fail","account_mismatch","comm_limit"):
            with self.subTest(code=code):
                write_json(marker,{"code":code,"detail":"unambiguous fixture restriction"})
                stopped=self.step("executor-next")
                self.assertEqual(("wait_platform",code,None),(stopped["mode"],stopped["reason"],stopped["next"]))
                self.assertNotIn("optional_page_recheck",stopped)
        # The existing whitelist recognises this exact old wording as
        # missing observation, not positive evidence of a login wall.
        write_json(marker,{"code":"auth_fail","detail":"职位页没有可核实的登录账号"})
        local=self.step("executor-next")
        self.assertEqual(("recheck","local_source_recheck_required","resume"),
                         (local["mode"],local["reason"],local["next"]))
        self.assertEqual(n,len(traffic))
        marker.unlink()
        recheck=self.step(hint["next"])
        self.assertEqual(old[:1],recheck["verified_closed_tab_ids"])
        self.assertEqual(set(),set(self.bridge.closed))
        self.assertEqual({"list_tabs","list_browser_tabs"},{x[1] for x in traffic[n:]})
        after=self.step("executor-next")
        self.assertEqual("subagent-dispatch",after["next"])
        tickets=self.step(after["next"])["tickets"]
        self.assertEqual(1,len(tickets))
        self.assertEqual(retired[0]["slot"],tickets[0]["slot"])
        self.assertNotIn(tickets[0]["tab_id"],old)
        self.assertTrue({*old[1:],self.bridge.user_tab}.issubset(self.bridge.tabs))
        self.assertFalse(self.bridge.contacts)
        self.assertFalse(any(x[2]==self.bridge.user_tab for x in traffic))
        # An elapsed day or revoked grant cannot re-open the old campaign by advice.
        state=self.state
        state["date"]=(now()-timedelta(days=1)).date().isoformat()
        write_json(checkpoint,state)
        expired=self.step("executor-next")
        self.assertEqual(("wait_scope","day_changed",None),(expired["mode"],expired["reason"],expired["next"]))
        state["execution_grant"]["revoked_at"]=now().isoformat()
        write_json(checkpoint,state)
        self.assertEqual("execution_role_revoked",self.step("executor-next")["code"])
        self.assertIn("executor-next",(serial_loop.SKILL_DIR/"SKILL.md").read_text(encoding="utf8"))
        self.assertIn("executor-next",(serial_loop.SKILL_DIR/"references"/"operations.md").read_text(encoding="utf8"))

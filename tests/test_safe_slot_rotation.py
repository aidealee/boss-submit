"""Reproduce a full set of exhausted feeds at the native coordinator's CLI; no network."""
import unittest
from unittest.mock import patch

from browser import Browser, BrowserError
import test_recommendation_pool as fixtures


class SlotRotation(unittest.TestCase):
    setUp = fixtures.RecommendationPool.setUp
    step = fixtures.RecommendationPool.step
    state = fixtures.RecommendationPool.state
    worker = fixtures.RecommendationPool.worker
    review = fixtures.RecommendationPool.review
    register = fixtures.RecommendationPool.register
    start = fixtures.RecommendationPool.start
    cycle = fixtures.RecommendationPool.cycle
    drain = fixtures.RecommendationPool.drain

    def test_live_replacement_precheck_avoids_a_known_unsupported_close(self):
        from types import SimpleNamespace
        import source_lifecycle
        p=dict(tab_id=8,created_in_round="round",session="browser",borrowed=False)
        state={"round_id":"round","bridge_session":"browser","round_plan":{"parallel_pages":1},"source_tabs":{"8":p}}
        flow=SimpleNamespace(s=state)
        with patch("source_lifecycle.cleanup",side_effect=AssertionError("redundant closer")):
            with self.assertRaises(BrowserError) as exc:
                source_lifecycle.before_open(flow,replacing=p,visible_ids={8},
                    owned_ids={8:{"borrowed":False}},single_close_blocked=True)
            self.assertEqual("page_limit_reached",exc.exception.code)
        self.assertNotIn("released", p)  # still a physical page until native recheck
        with patch("source_lifecycle.cleanup",return_value={"closed":[8]}) as closer:
            with patch("source_lifecycle._used_pages",return_value=0):
                source_lifecycle.before_open(flow,replacing=p,visible_ids={8},
                    owned_ids={8:{"borrowed":False}},single_close_blocked=False)
            closer.assert_called_once()

    def native_lifecycle(self):
        # Emulate only documented extension behavior. No page operation is allowed
        # during release. The fake finisher also protects a handoff created AFTER
        # the last inventory and leaves a same-URL borrowed page alone.
        base = self.bridge.request
        self.calls = []
        self.work = "fixture-work"
        self.allow_finish = True
        self.hide_receipt = False
        self.swap_work = False
        self.fail_list = False
        self.fg = self.late_keep = None
        self.only_inventory = False
        self.finishes = 0
        self.marks = 0
        self.allow_mark = False
        self.invalid_mark = False
        self.hide_handoff_receipt = False
        self.lose_kept_tab_mark_after_finish = False
        self.uncertain_chat_focus = self.change_chat_focus_after_mark = False
        def respond(d, route, payload=None, timeout=None):
            if route == "/status":
                return dict(base(d,route,payload,timeout), extension_version="2.0.43")
            cmd = payload["action"]
            self.calls.append(cmd)
            if self.only_inventory:
                self.assertIn(cmd, ("list_tabs","list_browser_tabs","finish_browser_work","mark_tab"))
            if cmd == "mark_tab":
                self.marks += 1
                self.assertTrue(self.allow_mark)
                tid = payload["args"]["tabId"]
                self.assertEqual({"tabId":self.old_chat,"keep":"handoff"},payload["args"])
                saved = self.state["parallel"]["slot_chat_handoff"]
                self.assertEqual((self.work,False),(saved["work"],saved["marked"]))
                if self.invalid_mark:
                    return {"ok":True,"data":{"success":True,"managed":False,"keep":"handoff","workId":self.work}}
                self.bridge.marked[tid] = "handoff"
                if self.change_chat_focus_after_mark:
                    self.bridge.tabs[tid]["active"] = False
                return {"ok":True,"data":{"success":True,"managed":True,"keep":"handoff","workId":self.work,"tabId":tid}}
            if cmd == "finish_browser_work":
                self.finishes += 1
                self.assertTrue(self.allow_finish)
                self.assertEqual(payload["args"], {"workId": self.work})
                self.assertFalse(self.state.get("subagent_wave"))
                saved = self.state["parallel"]["slot_cleanup"]
                self.assertEqual(saved["work"], self.work)
                closed = []
                if self.late_keep:
                    self.bridge.marked[self.late_keep] = "handoff"
                for tid in list(self.bridge.tabs):
                    if self.bridge.owner.get(tid) != payload["session"] or tid == self.fg or tid in self.bridge.marked:
                        continue
                    closed.append(tid)
                    del self.bridge.tabs[tid]
                self.work = f"fixture-work-after-{self.finishes}"
                if self.lose_kept_tab_mark_after_finish:
                    self.bridge.marked.pop(self.old_chat)
                if self.hide_receipt:
                    return {"ok":False,"error":{"code":"transport_error","message":"uncertain"}}
                return {"ok":True,"data":{"success":True,"closedTabIds":closed,"closed":len(closed),
                    "failedTabs":[],"releasedTabIds":[self.fg] if self.fg else [],
                     "handoffTabIds":([] if self.hide_handoff_receipt else
                         [tid for tid,kind in self.bridge.marked.items() if kind == "handoff"
                          and tid in self.bridge.tabs and self.bridge.owner.get(tid) == payload["session"]])}}
            out = base(d,route,payload,timeout)
            if cmd == "list_tabs":
                out["data"]["workId"] = "wrong-work" if self.swap_work else self.work
            if cmd == "list_browser_tabs" and self.fail_list:
                out["data"]["tabs"] = [{}]
            if cmd == "list_browser_tabs" and self.uncertain_chat_focus:
                for tab in out["data"]["tabs"]:
                    if tab.get("tabId") == self.old_chat:
                        tab["active"] = False
            if cmd == "navigate":
                out["data"]["workId"] = self.work
            return out
        for ctx in (patch.object(self.bridge, "request", side_effect=respond),
                    patch.object(Browser,"_native_witness",return_value=True)):
            ctx.start(); self.addCleanup(ctx.stop)
    def stuck(self, *, stall_successors=False):
        self.native_lifecycle()
        ts = self.start([["a"],["b"],["c"]], replacements=[["new-a"],["new-b"],["new-c"]],
                        stalled=list(range(6)) if stall_successors else [0,1,2], goal=10)
        done = self.drain(ts)
        self.assertEqual("parallel_wait", self.state["phase"])
        self.assertEqual("recheck-source-slots", done["next"])
        self.assertEqual(3, len(self.feed_tabs))
        self.assertFalse(self.bridge.contacts)
        self.only_inventory=True
        self.calls.clear()
        return list(self.feed_tabs)

    def age_one_parked_source(self, tab_id, *, wrong_work=False):
        from datetime import datetime, timedelta, timezone
        from storage import Checkpoint
        cp = Checkpoint(self.root)
        now = datetime.now(timezone.utc)
        cp.state["started_at"] = (now - timedelta(hours=2)).isoformat()
        lane = next(v for v in cp.state["parallel"]["lanes"].values()
                    if (v.get("target") or {}).get("tab_id") == tab_id)
        self.assertEqual(self.work, lane.get("guarded_park_work", lane.get("bound_work_id")))
        lane["guarded_park_time"] = (now - timedelta(minutes=40)).timestamp()
        if wrong_work:
            lane["guarded_park_work"] = "different-finished-work"
        cp.save(refresh_views=False)

    def test_aged_guard_same_work_all_quiet_allows_three_verified_successors(self):
        old = self.stuck()
        self.age_one_parked_source(old[0])
        self.assertEqual("parallel_wait",self.state["phase"])
        result = self.step("recheck-source-slots")
        self.assertEqual(sorted(old),result["verified_closed_tab_ids"])
        self.assertEqual(1,self.finishes)
        self.assertTrue(set(self.calls) <= {"list_tabs","list_browser_tabs","finish_browser_work"})
        self.assertTrue(all(self.state["source_tabs"][str(t)]["released"] for t in old))
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)
        self.only_inventory = False
        result = self.step("subagent-dispatch")
        self.assertEqual([1,2,3], sorted(t["slot"] for t in result["tickets"]))
        self.assertFalse(set(old) & {t["tab_id"] for t in result["tickets"]})
        self.assertFalse(self.bridge.contacts)

    def test_aged_guard_different_native_segment_never_closes_or_releases(self):
        old = self.stuck()
        self.age_one_parked_source(old[0], wrong_work=True)
        self.allow_finish = False
        result = self.step("recheck-source-slots")
        self.assertEqual([],result["verified_closed_tab_ids"])
        self.assertEqual("manual_page_release",result["control_point"])
        self.assertIsNone(result["next"])
        self.assertEqual("new_owned_tab_evidence",result["retry_when"])
        self.assertEqual(0,self.finishes)
        self.assertTrue(set(old) <= self.bridge.tabs.keys())

    def test_aged_guard_new_stop_request_takes_precedence_over_cleanup(self):
        old = self.stuck()
        self.age_one_parked_source(old[0])
        self.allow_finish = False
        from storage import write_json
        from scripts.serial_loop import parser
        from workflow import Workflow
        import parallel_coordinator as pc
        write_json(self.root / "batch_delivery_stop.json", {"reason": "Fixture stop"})
        flow = Workflow(self.root, parser().parse_args(["--step","recheck-source-slots","--work-dir",str(self.root)]))
        with self.assertRaises(BrowserError) as caught:
            pc.recheck_source_slots(flow)
        self.assertEqual("platform_state_changed",caught.exception.code)
        self.assertEqual(0,self.finishes)
        self.assertTrue(set(old) <= self.bridge.tabs.keys())
        self.assertFalse(self.state["parallel"].get("slot_cleanup"))

    def test_native_finish_and_real_vacancies_only(self):
        old = self.stuck()
        self.age_one_parked_source(old[0])
        self.fg, self.late_keep = old[1:]
        borrowed=self.bridge.user_tab
        self.bridge.tabs[borrowed]["url"]=self.bridge.tabs[old[0]]["url"]
        self.bridge.attached.setdefault(self.state["bridge_session"],set()).add(borrowed)
        result=self.step("recheck-source-slots")
        self.assertEqual(old[:1],result["verified_closed_tab_ids"])
        self.assertEqual(1,self.finishes)
        self.assertTrue({*old[1:],borrowed} <= self.bridge.tabs.keys())
        self.assertNotIn("close_tab",self.calls)
        self.assertEqual("handoff",self.bridge.marked[self.late_keep])
        self.assertEqual("subagent-dispatch",result["next"])
        self.only_inventory=False
        issued=self.step("subagent-dispatch")
        self.assertEqual(1,len(issued["tickets"]))
        self.assertEqual(3,len(set(self.bridge.tabs)-{borrowed}))
        self.assertFalse(self.bridge.contacts)

    def test_revisit_fills_one_slot_without_sending_or_losing_lower_tier_approval(self):
        self._revisit_refill()

    def test_revisit_rechecks_the_exact_pending_tab_without_opening_a_replacement(self):
        self._revisit_refill(pending=True)

    def test_revisit_keeps_a_missing_pending_tab_parked_and_both_other_lanes_run(self):
        self._revisit_refill(pending=True, detached=True)

    def test_deferral_without_a_broken_source_preserves_all_three_tabs(self):
        self._revisit_refill(healthy=True)

    def _revisit_refill(self, *, pending=False, detached=False, healthy=False):
        old = self.stuck()
        self.allow_finish = False
        if not healthy:
            del self.bridge.tabs[old[-1]]
            self.step("recheck-source-slots")
        from storage import Checkpoint
        import tiers
        c = Checkpoint(self.root)
        state = c.state
        plan = state["cross_page"]
        top, lower = plan["tiers"]
        for key, lane in state["parallel"]["lanes"].items():
            if (lane.get("target") or {}).get("tab_id") in (old if healthy else old[:2]):
                lane.update(status="active", code="")
        source = next(child for parent, child in plan["recommendation_successors"].items()
                      if (state["parallel"]["lanes"][parent].get("target") or {}).get("tab_id") == old[-1])
        lane = state["parallel"]["lanes"][source]
        lane.update(status="parked",code="account_unverified")
        same_tab = None
        if pending:
            same_tab = self.bridge.next_tab
            self.bridge.next_tab += 1
            url = self.bridge.plan["urls"]["recommend"]
            if not detached:
                self.bridge.tabs[same_tab] = dict(tabId=same_tab,url=url,active=False)
                self.bridge.owner[same_tab] = state["bridge_session"]
            lane.update(code="page_filter_unverified",
                        opening=dict(tab_id=same_tab,url=url,session=state["bridge_session"],round_id=state["round_id"]),
                        pending_filter=dict(tabId=same_tab,base_url=url,borrowed=False,created=True,
                                            applied_filters=state["round_plan"]["page_filters"]["recommend"],account_name=state["account_name"]))
        row = next(iter(plan["candidates"].values()))
        plan["candidates"] = {row["job"]["jobId"]:row}
        key = row["job"]["jobId"]
        row["tier"] = row["decision"]["tier"] = top
        plan.update(static_quota={"target":10,"protected_tiers":[top],
                                "protected_min":6,"tier_caps":{}},immediate_tiers=[top,lower])
        state.update(phase="queue",jd_batch_stage="stream",next_index=1,queue=[row["job"]],
                     jd_batch_reviews={key:row},processed=[],jd_delivery_order=[1])
        c.save(refresh_views=False)
        step = "defer-delivery" if healthy else "revisit-source"
        argv = (("--job-id",key,"--reason","authorized higher-tier discovery") if healthy else
                ("--keyword",source,"--reason","original vacant recommendation slot verified"))
        with self.assertRaises(ValueError):
            self.step(step,*argv)
        self.assertEqual("queue",self.state["phase"])
        row["tier"] = row["decision"]["tier"] = lower
        c.save(refresh_views=False)
        marker = list(self.calls)
        result = self.step(step,*argv)
        self.assertEqual(key,result["deferred_job_id"])
        self.assertEqual("subagent-dispatch",result["next"])
        self.assertEqual(marker,self.calls, "The deferral itself must not touch the browser")
        self.assertEqual(row,self.state["cross_page"]["candidates"][key])
        self.assertFalse(self.bridge.contacts)
        self.assertFalse(self.bridge.closed)
        self.assertEqual(0,self.finishes)
        self.only_inventory=False
        result=self.step("subagent-dispatch")
        self.assertEqual(2 if detached else 3,len(result["tickets"]), self.state["parallel"]["lanes"][source])
        self.assertEqual(0 if pending or healthy else 1,self.calls.count("navigate"))
        rebound = self.state["parallel"]["lanes"][source]
        if detached:
            self.assertEqual("parked",rebound["status"])
            self.assertEqual(same_tab,rebound["pending_filter"]["tabId"])
        elif pending:
            self.assertEqual(same_tab,rebound["target"]["tab_id"])
            self.assertNotIn("pending_filter",rebound)
        self.assertTrue(set(old if healthy else old[:2]).issubset(self.bridge.tabs))
        self.assertTrue(self.state["cross_page"]["refill_deferred"][key])
        if healthy:
            self.assertEqual("priority_hold",self.state["cross_page"]["refill_deferred"][key]["kind"])
            self.assertEqual(plan["static_quota"],self.state["cross_page"]["static_quota"])
            self.assertEqual([],self.bridge.closed)
        from types import SimpleNamespace
        from ledger import Ledger
        probe=SimpleNamespace(s=self.state,ledger=Ledger(self.root,readonly=True),
                              target_progress=lambda:{"remaining":10},round_wait=lambda:[])
        self.assertFalse(tiers.offer_stream(probe))
        self.assertFalse(self.bridge.contacts)

    def deferred_independent_audit(self, *, legacy=False, retained_chat=False):
        from datetime import timedelta
        from scripts.serial_loop import parser, validate_options
        from storage import Checkpoint, exclusive, now, write_json
        from workflow import Workflow

        old = self.stuck()
        cp = Checkpoint(self.root)
        state, plan = cp.state, cp.state["cross_page"]
        top, lower = plan["tiers"]
        row = next(row for row in plan["candidates"].values() if row["source_tab_id"] == old[1])
        job = row["job"]
        key = job["jobId"]
        row["tier"] = row["decision"]["tier"] = lower
        plan.update(static_quota={"target":10, "protected_tiers":[top], "protected_min":6,"tier_caps":{}},
                    immediate_tiers=[top,lower])
        state["round_plan"]["execution_owner"] = "operational_executor"
        state["execution_grant"] = dict(scope="coordinate_and_contact", authorization_ref="offline fixture",
            authority_model="workflow_only", expires_at=(now()+timedelta(hours=1)).isoformat(),
            daemon_url="http://127.0.0.1:9223", round_id=state["round_id"], session_id=state["session_id"],
            executor={"agent_id":"fixture-executor"}, auditor={"agent_id":"fixture-auditor"},
            host={"agent_id":"fixture-host"})
        state.update(phase="queue",jd_batch_stage="stream",next_index=1,queue=[job],
                     jd_batch_reviews={key:row},processed=[],jd_delivery_order=[1])
        lane = next(lane for lane in state["parallel"]["lanes"].values()
                    if (lane.get("target") or {}).get("tab_id") == old[1])
        lane.update(status="active",code="")
        cp.save(refresh_views=False)

        def step(name,*args,role="fixture-executor"):
            opts=parser().parse_args(["--step",name,"--actor-id",role,*args])
            validate_options(opts)
            with exclusive(self.root,step=name):
                return Workflow(self.root,opts).run()

        request=step("audit-request","--job-id",key)
        verdict=self.root/"independent-fixture-deferred.json"
        write_json(verdict,{"jobId":key,"audit_id":request["audit_id"],"verdict":"APPROVE",
                              "tier":lower,"reason":"Independent fixture reviewed duties."})
        step("audit-submit","--job-id",key,"--audit-id",request["audit_id"],
             "--audit-file",str(verdict),role="fixture-auditor")
        self.assertEqual(key, step("defer-delivery","--job-id",key,
                                  "--reason","Fixture leave this candidate aside")["deferred_job_id"])
        self.assertFalse(self.calls, "Auditing and deferral require no browser")
        cp=Checkpoint(self.root)
        state=cp.state
        plan=state["cross_page"]
        hold=plan["refill_deferred"][key]
        self.assertTrue(hold["audit_receipt"])
        self.assertNotIn("witness",state["execution_audits"][key])
        if legacy:
            del hold["audit_receipt"]  # This exact native action preceded the upgrade.
        lane=state["parallel"]["lanes"][row["keyword"]]
        lane.update(status="parked",code="coverage_unverified")
        state["phase"]="parallel_wait"
        if retained_chat:
            tid=old.pop(0)
            original=state["source_tabs"].pop(str(tid))
            keyword=original["keyword"] or ""
            replaced=plan["recommendation_successors"].pop(keyword)
            for source in (keyword,replaced):
                state["parallel"]["lanes"].pop(source)
            plan["recommendation_source_count"]-=1
            self.old_chat=tid
            self.bridge.owner[tid]="different verified old bridge session"
            self.bridge.tabs[tid].update(active=True,url="https://www.zhipin.com/web/geek/chat")
            self.bridge.marked[tid]="handoff"
            state["archived_receipt_hold"]={"tab_id":tid,"job_id":"original-unknown",
                    "operation_id":"archived-original-op","bridge_session":self.bridge.owner[tid]}
        cp.save(refresh_views=False)
        return old,key,step

    def test_legacy_exact_defer_with_completed_unwitnessed_audit_rotates_only_own_lists(self):
        old,key,step=self.deferred_independent_audit(legacy=True,retained_chat=True)
        saved=step("status")["parallel"]["source_slot_recheck"]["retired_tab_ids"]
        self.assertEqual(sorted(old),saved)
        audit=self.state["execution_audits"][key]
        hold=self.state["cross_page"]["refill_deferred"][key]
        chat=dict(self.bridge.tabs[self.old_chat])
        out=step("recheck-source-slots")
        self.assertEqual(sorted(old),out["verified_closed_tab_ids"])
        self.assertEqual((0,1),(self.marks,self.finishes))
        self.assertEqual(chat,self.bridge.tabs[self.old_chat])
        self.assertEqual("handoff",self.bridge.marked[self.old_chat])
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertEqual(audit,self.state["execution_audits"][key])
        self.assertEqual(hold,self.state["cross_page"]["refill_deferred"][key])
        self.assertFalse(self.bridge.contacts)
        self.only_inventory=False
        new=step("subagent-dispatch")
        self.assertEqual(2,len(new["tickets"]))
        self.assertNotIn(self.old_chat,{t["tab_id"] for t in new["tickets"]})

    def test_deferred_receipt_prevents_only_false_dependency_not_audit_or_send_proof(self):
        from execution_roles import ExecutionDenied
        from storage import Checkpoint
        old,key,step=self.deferred_independent_audit()
        out=step("recheck-source-slots")
        self.assertEqual(sorted(old),out["verified_closed_tab_ids"])
        cp=Checkpoint(self.root)
        s=cp.state
        job=s["cross_page"]["candidates"][key]["job"]
        s.update(phase="queue",jd_batch_stage="stream",next_index=1,queue=[job])
        cp.save(refresh_views=False)
        with self.assertRaisesRegex(ExecutionDenied,"独审原生消息"):
            step("delivery-preflight","--job-id",key)
        self.assertFalse(self.bridge.contacts)

    def test_partial_defer_proof_and_new_pending_work_never_unprotect_source(self):
        from copy import deepcopy
        from types import SimpleNamespace
        import parallel_coordinator as coord
        from ledger import Ledger
        from storage import write_json
        old,key,_=self.deferred_independent_audit()
        original=self.state
        audit_tab=old[1]
        def proof(s):
            return coord._rotation_audit_tabs(s,flow=SimpleNamespace(s=s,root=self.root,ledger=Ledger(self.root,readonly=True)))
        self.assertEqual(set(),proof(original))
        for label in ("pending audit","wrong digest","missing source","wrong source","wrong role",
                      "changed JD","requeued","pending reader","retry","inflight","unread",
                      "missing defer receipt","different defer","source-only defer","protected tier"):
            with self.subTest(label=label):
                s=deepcopy(original)
                case=s["execution_audits"][key]
                pool=s["parallel"]
                plan=s["cross_page"]
                hold=plan["refill_deferred"][key]
                row=plan["candidates"][key]
                grant=s["execution_grant"]
                if label=="pending audit": case.pop("verdict")
                elif label=="wrong digest": case["digest"]="mismatch"
                elif label=="missing source": s["source_tabs"].pop(str(audit_tab))
                elif label=="wrong source": row["source_url"]+="/changed"
                elif label=="wrong role": grant["auditor"]["agent_id"]="wrong-auditor"
                elif label=="changed JD": row["jd"]["jd_text"]+=" new"
                elif label=="requeued": s["queue"]=[row["job"]]
                elif label=="pending reader": pool["pending_reviews"]={key:{}}
                elif label=="retry": plan["retry"]={"job":row["job"]}
                elif label=="inflight": s["inflight"]={"jobId":key}
                elif label=="unread": plan["unread"]={key:row["job"]}
                elif label=="missing defer receipt": hold["audit_receipt"]=None
                elif label=="different defer": hold["audit_receipt"]["request"]="unrelated"
                elif label=="source-only defer": hold["kind"]="source_refill"
                elif label=="protected tier": plan["static_quota"]["protected_tiers"]=[row["tier"]]
                self.assertEqual({audit_tab},proof(s))
        write_json(self.root/"batch_delivery_stop.json",{"code":"risk_control","detail":"fixture real platform pause"})
        self.assertEqual({audit_tab},proof(original))
        (self.root/"batch_delivery_stop.json").unlink()
        Ledger(self.root).record(original["session_id"],{"jobId":key},"unknown","APPROVE",
            operation_id="other-actual-attempt",account_name=original["account_name"],round_id=original["round_id"])
        self.assertEqual({audit_tab},proof(original))
        self.assertFalse(self.bridge.contacts or self.finishes)

    def duplicate_audit_fixture(self):
        from copy import deepcopy
        from datetime import timedelta
        from pathlib import Path
        from types import SimpleNamespace
        from uuid import uuid4
        import subagent_worker as workers
        from scripts.serial_loop import parser, validate_options
        from storage import Checkpoint, exclusive, now, write_json
        from test_round_workflow import RoundWorkflow
        from workflow import Workflow

        old = self.stuck()
        cp = Checkpoint(self.root)
        s, plan = cp.state, cp.state["cross_page"]
        sample = deepcopy(next(iter(plan["candidates"].values())))
        top, lower = plan["tiers"]
        plan.update(candidates={},static_quota={"target":10,"protected_tiers":[top],
                    "protected_min":6,"tier_caps":{}},immediate_tiers=[top,lower])
        s["round_plan"]["execution_owner"] = "operational_executor"
        s["execution_grant"] = dict(scope="coordinate_and_contact",authorization_ref="offline fixture",
            authority_model="workflow_only",expires_at=(now()+timedelta(minutes=30)).isoformat(),
            daemon_url="http://127.0.0.1:9223",round_id=s["round_id"],session_id=s["session_id"],
            executor={"agent_id":"fixture-executor"},auditor={"agent_id":"fixture-auditor"},
            host={"agent_id":"fixture-host"})
        cp.save(refresh_views=False)
        key = "same-exact-role-fixture"

        def step(name,*args,role="fixture-executor"):
            opts=parser().parse_args(["--step",name,"--actor-id",role,*args])
            validate_options(opts)
            with exclusive(self.root,step=name):
                return Workflow(self.root,opts).run()

        def produce(tab):
            cp = Checkpoint(self.root)
            s = cp.state
            lane = next(lane for lane in s["parallel"]["lanes"].values() if (lane.get("target") or {}).get("tab_id")==tab)
            lane.update(status="active",code="")
            source=lane["target"]
            job=dict(sample["job"],jobId=key,source_tab_id=tab,source_url=source["url"])
            jd=dict(sample["jd"],jobId=key,source_tab_id=tab,source_url=source["url"],account_name=s["account_name"],
                    ready=True, jd_section_found=True, jd_clipped=False, has_more=False, contact_state="open",
                    boss_name="Same fixture recruiter")
            wave=uuid4().hex
            slot=lane["agent_slot"]
            reader=s["parallel"]["registered_agents"][str(slot)]
            flow=SimpleNamespace(root=self.root,cp=cp,s=s,args=SimpleNamespace(daemon_url=s["execution_grant"]["daemon_url"]))
            ticket=workers.create_ticket(flow,wave=wave,slot=slot,lane=lane,agent_id=reader)
            s.update(phase="parallel_discovery",subagent_wave={"id":wave,"tickets":[ticket]})
            cp.save(refresh_views=False)
            event=dict(kind="jd",job=job,jd=jd,unidentified=[])
            with patch("subagent_worker.advance_lane",return_value=event):
                self.assertEqual("review",self.worker(ticket,"read")["status"])
            decision=RoundWorkflow.approval(key)
            decision["tier"]=lower
            result=self.worker(ticket,"submit",decision=decision)
            inbox=step("subagent-inbox","--wave-id",wave)
            self.assertEqual(result["receipt"],inbox["join_manifest"]["agents"][0]["receipt"])
            manifest=self.root/"duplicate-fixture-manifest.json"
            write_json(manifest,inbox["join_manifest"])
            self.assertEqual("audit-request --job-id "+key,step("subagent-join","--agents-file",str(manifest))["next"])
            return Path(ticket["ticket"]).parent

        first=produce(old[0])
        request=step("audit-request","--job-id",key)["audit_id"]
        path=self.root/"fixture-independent-original.json"
        write_json(path,{"jobId":key,"audit_id":request,"verdict":"APPROVE","tier":top,
                         "reason":"Fixture original independent assessment disagrees with the original tier."})
        response=step("audit-submit","--job-id",key,"--audit-id",request,"--audit-file",str(path),role="fixture-auditor")
        step("audit-witness","--job-id",key,"--audit-id",request,
             "--audit-origin","fixture-auditor","--audit-digest",response["audit_digest"])
        self.assertEqual("independent_audit_hold",step("deliver-reviewed","--job-id",key)["code_detail"])
        second=produce(old[1])
        duplicate=step("audit-request","--job-id",key)["audit_id"]
        self.assertNotEqual(duplicate,request)
        step("defer-delivery","--job-id",key,"--reason","Fixture only: this same observation is not sent again")
        cp=Checkpoint(self.root)
        s=cp.state
        s["phase"]="parallel_wait"
        for lane in s["parallel"]["lanes"].values():
            if (lane.get("target") or {}).get("tab_id") in old:
                lane.update(status="parked",code="coverage_unverified")
        cp.save(refresh_views=False)
        self.calls.clear()
        return old,key,step,first,second

    def test_exact_duplicate_native_deferral_does_not_pin_its_tab_or_send(self):
        from copy import deepcopy
        old,key,step,first,second=self.duplicate_audit_fixture()
        state=self.state
        original=deepcopy(state["execution_audits"][key])
        hold=deepcopy(state["cross_page"]["refill_deferred"][key])
        self.assertIsNone(hold["audit_receipt"])
        self.assertEqual(sorted(old),step("status")["parallel"]["source_slot_recheck"]["retired_tab_ids"])
        before=[(p/"result.json").read_bytes() for p in (first,second)]
        out=step("recheck-source-slots")
        self.assertEqual(sorted(old),out["verified_closed_tab_ids"])
        self.assertEqual((0,1),(self.marks,self.finishes))
        self.assertEqual(before,[(p/"result.json").read_bytes() for p in (first,second)])
        self.assertEqual(original,self.state["execution_audits"][key])
        self.assertEqual(hold,self.state["cross_page"]["refill_deferred"][key])
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)
        self.only_inventory=False
        new=step("subagent-dispatch")
        self.assertEqual(3,len(new["tickets"]))
        self.assertTrue(set(old).isdisjoint(t["tab_id"] for t in new["tickets"]))

    def test_no_original_terminal_new_jd_live_lock_or_unknown_keeps_duplicate_dependency(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from storage import exclusive, write_json
        from ledger import Ledger
        import execution_roles as roles
        import parallel_coordinator as coord

        old,key,step,first,second=self.duplicate_audit_fixture()
        s=self.state
        ledger=Ledger(self.root,readonly=True)
        proof=lambda state:coord._rotation_audit_tabs(state,flow=SimpleNamespace(s=state,root=self.root,ledger=ledger))
        self.assertEqual(set(),proof(s))
        for mode in ("inflight","conflict","changed JD","different job","unsettled verdict","worker scope"):
            with self.subTest(mode=mode):
                state=deepcopy(s)
                row=state["cross_page"]["candidates"][key]
                rev=state["jd_reviews"][key]
                audit=state["execution_audits"][key]
                if mode=="inflight":
                    state["inflight"]={"jobId":key}
                if mode=="conflict":
                    state["cross_page"]["conflicts"][key]=[row]
                if mode=="changed JD":
                    row["jd"]["jd_text"]+=" a substantive difference"
                    audit["fingerprint"]=roles._candidate_fingerprint(state,key,row,rev["agent_id"],rev["wave_id"])
                if mode=="different job":
                    row["job"]["jobId"]="some-other-job"
                if mode=="unsettled verdict":
                    audit["verdict"]="HOLD"
                if mode=="worker scope":
                    state["subagent_pool_revision"]=902
                self.assertEqual({old[1]},proof(state))
        log=self.root/"run.jsonl"
        raw=log.read_bytes()
        log.write_bytes(b"".join(line for line in raw.splitlines(keepends=True)
                                 if not (b"independent_audit_hold" in line and key.encode() in line)))
        self.assertEqual({old[1]},proof(s))
        log.write_bytes(raw)
        with exclusive(first,step="original-fixture-read"):
            self.assertEqual({old[1]},proof(s))
        mark=self.root/"batch_delivery_stop.json"
        write_json(mark,{"code":"risk_control","detail":"Fixture platform stop remains"})
        self.assertEqual({old[1]},proof(s))
        mark.unlink()
        Ledger(self.root).record(s["session_id"],{"jobId":key},"unknown","APPROVE",operation_id="original-fixture-unknown",
                                round_id=s["round_id"],account_name=s["account_name"])
        self.assertEqual({old[1]},proof(s))
        self.assertFalse(self.bridge.contacts or self.finishes)

    def test_corrupt_missing_or_ambiguous_legacy_defer_journal_does_not_release(self):
        from types import SimpleNamespace
        import parallel_coordinator as coord
        from ledger import Ledger
        old,key,_=self.deferred_independent_audit(legacy=True)
        s=self.state
        flow=SimpleNamespace(s=s,root=self.root,ledger=Ledger(self.root,readonly=True))
        f=self.root/"run.jsonl"
        raw=f.read_text(encoding="utf-8")
        event=next(line for line in raw.splitlines() if key in line and "delivery_deferred_for_discovery" in line)
        self.assertEqual(set(),coord._rotation_audit_tabs(s,flow=flow))
        for content in ("",raw+event+"\n",raw.replace(event,event[:-3])):
            f.write_text(content,encoding="utf-8")
            self.assertEqual({old[1]},coord._rotation_audit_tabs(s,flow=flow))
        self.assertFalse(self.bridge.contacts or self.finishes)

    def test_durable_pending_send_does_not_keep_every_retired_tab_open(self):
        old = self.stuck()
        self.fg = old[1]
        self.late_keep = old[2]
        from ledger import Ledger
        state = self.state
        ledger = Ledger(self.root)
        ledger.record(state["session_id"], {"jobId":"pending-receipt"}, "unknown", "APPROVE",
                      operation_id="pending-send-op", round_id=state["round_id"])
        result = self.step("recheck-source-slots")
        self.assertEqual(old[:1], result["verified_closed_tab_ids"])
        self.assertEqual(["pending-send-op"], self.state["parallel"]["slot_cleanup"]["pending_operations"])
        self.assertEqual(1, self.finishes)
        self.assertIn(old[1], self.bridge.tabs)
        self.assertIn(old[2], self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)
        self.assertEqual(["pending-send-op"], [row["operation_id"] for row in
                         ledger.unresolved_round_attempts(state["round_id"])])
        self.assertEqual(0, ledger.confirmed_round_success(state["round_id"]))

    def test_partial_rotation_reconciles_only_the_absent_slot_during_a_healthy_live_reader(self):
        old = self.stuck()
        self.allow_finish = False
        from storage import Checkpoint
        c = Checkpoint(self.root)
        s = c.state
        lanes = s["parallel"]["lanes"]
        healthy = next(k for k,v in lanes.items() if (v.get("target") or {}).get("tab_id") == old[0])
        dormant = {v["target"]["tab_id"]:k for k,v in lanes.items()
                   if (v.get("target") or {}).get("tab_id") in old[1:]}
        lanes[healthy].update(status="active",code="")
        s["phase"] = "parallel_discovery"
        c.save(refresh_views=False)
        self.only_inventory = False
        active = self.step("subagent-dispatch")
        self.assertEqual([old[0]],[t["tab_id"] for t in active["tickets"]])
        live = self.state["subagent_wave"]
        self.assertTrue(live["tickets"])
        self.only_inventory = True
        self.calls.clear()
        held = self.step("recheck-source-slots")
        self.assertEqual("manual_page_release",held["control_point"])
        self.assertEqual("subagent-pump",held["next"])
        self.assertEqual("new_owned_tab_evidence",held["retry_when"])
        self.assertEqual(set(old[1:]),set(held["task_tab_ids"]))
        self.assertEqual(live,self.state["subagent_wave"])
        # One user-closed page qualifies without ending or renewing the
        # healthy reader's lease. Its still-open sibling does not qualify.
        self.only_inventory = False
        del self.bridge.tabs[old[1]]
        self.only_inventory = True
        result = self.step("recheck-source-slots")
        self.assertEqual([old[1]],result["verified_closed_tab_ids"])
        self.assertEqual(live,self.state["subagent_wave"])
        self.assertTrue({old[0],old[2],self.bridge.user_tab}.issubset(self.bridge.tabs))
        self.assertTrue(set(self.calls) <= {"list_tabs","list_browser_tabs"})
        self.assertEqual(0,self.finishes)
        self.assertFalse(self.bridge.closed)
        self.assertFalse(self.bridge.contacts)
        import parallel_coordinator as coord
        successors = self.state["cross_page"]["recommendation_successors"]
        self.assertEqual([successors[dormant[old[1]]]],coord._capacity_waiters(self.state))
        self.assertNotIn(successors[dormant[old[2]]],coord._capacity_waiters(self.state))
        expected = self.state["parallel"]["lanes"][dormant[old[1]]]["agent_slot"]
        self.only_inventory = False
        pumped = self.step("subagent-pump","--wave-id",live["id"],"--wait-seconds","0")
        self.assertEqual([expected],pumped["renewed_slots"])
        kept, new = {t["tab_id"]:t for t in pumped["tickets"]}[old[0]], next(
            t for t in pumped["tickets"] if t["slot"] == expected)
        self.assertEqual(live["tickets"][0],kept)
        self.assertEqual(successors[dormant[old[1]]],new["keyword"])
        self.assertEqual(1,self.calls.count("navigate"))
        self.assertTrue({old[0],old[2],self.bridge.user_tab}.issubset(self.bridge.tabs))

    def test_partial_rotation_never_releases_a_parked_tab_with_pending_audit_or_slot_lease(self):
        old = self.stuck()
        from storage import Checkpoint
        import parallel_coordinator as coord
        s = Checkpoint(self.root).state
        wide = s["cross_page"]["candidates"]
        source = next(row for row in wide.values() if row["source_tab_id"] == old[1])
        s["execution_audits"] = {source["job"]["jobId"]:{"request":"still-under-audit"}}
        lane = next(v for v in s["parallel"]["lanes"].values() if (v.get("target") or {}).get("tab_id") == old[0])
        s["phase"]="parallel_discovery"
        s["subagent_wave"]={"tickets":[{"tab_id":9999,"slot":lane["agent_slot"],"keyword":"other-known-work"}]}
        self.assertEqual({old[2]},set(coord._rotation_parents(s)))
        s["subagent_wave"]["draining"]="platform_stop"
        self.assertEqual({},coord._rotation_parents(s))

    def test_manual_one_closed_skips_native_finish_and_reopens_only_that_lane(self):
        old=self.stuck(); missing=old[2];del self.bridge.tabs[missing]
        self.allow_finish=False
        recovery=self.step("recheck-source-slots")
        self.assertEqual([missing], recovery["verified_closed_tab_ids"])
        self.only_inventory=False
        issued=self.step("subagent-dispatch")
        self.assertEqual(1,len(issued["tickets"]))
        self.assertEqual(0,self.finishes)
        self.assertFalse(self.bridge.contacts)

    def receipt_blocked(self, *, stall_successors=False):
        """Three paused sources; one is now safely held by an unresolved original contact."""
        from ledger import Ledger
        from storage import Checkpoint
        old = self.stuck(stall_successors=stall_successors)
        cp = Checkpoint(self.root)
        s = cp.state
        scope = s["cross_page"]
        keyword = next(k for k,v in scope["recommendation_successors"].items() if v == "@recommend/6")
        lane = s["parallel"]["lanes"][keyword]
        self.old_chat = tid = lane["target"]["tab_id"]
        old = [tid, *(t for t in old if t != tid)]
        self.allow_mark = True
        self.bridge.tabs[tid]["url"] = "https://www.zhipin.com/web/geek/chat"
        src = s["source_tabs"][str(tid)]
        self.assertEqual(src,lane["target"])
        self.assertIn(str(lane["agent_slot"]),s["parallel"]["last_agent_tickets"])
        lane.update(status="parked",code="wrong_landing",reason="Fixture original moved to chat")
        removed = scope["recommendation_successors"].pop(keyword)
        del s["parallel"]["lanes"][removed]
        scope["recommendation_source_count"] -= 1
        key, op = "receipt-not-yet-proven", "original-contact-op"
        candidate = {"job":{"jobId":key}, "operation_id":op, "status":"unconfirmed","tier":"priority",
                     "source_tab_id":tid,"source_url":src["url"],"keyword":keyword,
                     "account_name":s["account_name"],"bridge_session":s["bridge_session"]}
        s["cross_page"]["candidates"][key] = candidate
        cp.save(refresh_views=False)
        Ledger(self.root).record(s["session_id"],{"jobId":key},"unknown","APPROVE",
            detail="当前专用标签页已离开职位列表：/web/geek/chat",outcome_code="wrong_landing",
            operation_id=op,round_id=s["round_id"],account_name=s["account_name"],source_tab_id=tid)
        return old, op

    def test_one_original_chat_is_kept_exactly_and_only_the_other_two_freed(self):
        from ledger import Ledger
        old, op = self.receipt_blocked()
        result = self.step("recheck-source-slots")
        self.assertEqual(sorted(old[1:]),result["verified_closed_tab_ids"])
        self.assertEqual(1,self.marks)
        self.assertEqual(1,self.finishes)
        self.assertTrue({self.old_chat,self.bridge.user_tab} <= self.bridge.tabs.keys())
        self.assertEqual("handoff",self.bridge.marked[self.old_chat])
        self.assertNotIn("evaluate",self.calls)
        self.assertNotIn("close_tab",self.calls)
        self.assertEqual([op],[r["operation_id"] for r in
                                Ledger(self.root).unresolved_round_attempts(self.state["round_id"])])
        self.assertIsNone(Ledger(self.root).get_operation(op+"/review"))
        self.assertFalse(self.bridge.contacts)
        assigned = {lane["agent_slot"] for lane in self.state["parallel"]["lanes"].values()
                    if (lane.get("target") or {}).get("tab_id") in old[1:]}
        self.assertEqual(2,len(assigned))
        self.only_inventory = False
        result = self.step("subagent-dispatch")
        self.assertEqual(assigned,{t["slot"] for t in result["tickets"]})
        self.assertIn(self.old_chat,self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)

    def test_exact_chat_can_remain_foreground_without_activating_or_closing_it(self):
        from ledger import Ledger
        old, op = self.receipt_blocked()
        self.fg = self.old_chat
        self.bridge.tabs[self.old_chat]["active"] = True
        checked = self.step("recheck-source-slots")
        self.assertEqual(sorted(old[1:]), checked["verified_closed_tab_ids"])
        self.assertEqual((1,1), (self.marks,self.finishes))
        self.assertTrue(self.bridge.tabs[self.old_chat]["active"])
        self.assertIn(self.bridge.user_tab, self.bridge.tabs)
        self.assertEqual("handoff",self.bridge.marked[self.old_chat])
        self.assertEqual([op],[r["operation_id"] for r in
                              Ledger(self.root).unresolved_round_attempts(self.state["round_id"])])
        self.assertFalse(self.bridge.contacts)

    def test_inconsistent_foreground_or_protected_other_list_prevents_native_finish(self):
        old, _ = self.receipt_blocked()
        self.fg = self.old_chat
        self.bridge.tabs[self.old_chat]["active"] = True
        self.uncertain_chat_focus = True
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.uncertain_chat_focus = False
        self.bridge.tabs[old[1]]["active"] = True
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.bridge.tabs[old[1]]["active"] = False
        self.bridge.marked[old[2]] = "deliverable"
        self.assertEqual([], self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual((0,0), (self.marks,self.finishes))
        self.assertTrue(set(old) <= self.bridge.tabs.keys())

    def test_foreground_change_after_acknowledged_mark_stops_without_replay(self):
        old, _ = self.receipt_blocked()
        self.fg = self.old_chat
        self.bridge.tabs[self.old_chat]["active"] = True
        self.change_chat_focus_after_mark = True
        self.assertEqual("platform_state_changed", self.step("recheck-source-slots")["code"])
        self.assertTrue(self.state["parallel"]["slot_chat_handoff"]["marked"])
        self.assertIsNone(self.state["parallel"].get("slot_cleanup"))
        self.assertEqual("bridge_error", self.step("recheck-source-slots")["code"])
        self.assertEqual((1,0), (self.marks,self.finishes))
        self.assertTrue(set(old) <= self.bridge.tabs.keys())

    def later_segment_with_carried_chat(self):
        old, op = self.receipt_blocked(stall_successors=True)
        self.fg = self.old_chat
        self.bridge.tabs[self.old_chat]["active"] = True
        self.assertEqual(sorted(old[1:]), self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.only_inventory = False
        issued = self.step("subagent-dispatch")
        tabs = {ticket["tab_id"] for ticket in issued["tickets"]}
        self.assertEqual(2, len(tabs))
        self.wave = issued["wave_id"]
        self.register(issued, [f"fixture-child-{i}" for i in range(1, len(issued["tickets"]) + 1)])
        done = self.drain(issued["tickets"])
        self.assertEqual("recheck-source-slots", done["next"])
        self.assertEqual("parallel_wait", self.state["phase"])
        self.assertEqual(self.state["work_id"], self.state["parallel"]["slot_cleanup"]["post_work"])
        self.assertTrue(tabs <= self.bridge.tabs.keys())
        self.only_inventory = True
        self.calls.clear()
        return tabs, op

    def test_carried_foreground_chat_keeps_original_mark_and_only_new_segment_closes(self):
        from ledger import Ledger
        tabs, op = self.later_segment_with_carried_chat()
        origin = self.state["parallel"]["slot_chat_handoff"]
        self.hide_handoff_receipt = True  # the new native finish need not mention a prior segment's mark
        answer = self.step("recheck-source-slots")
        self.assertEqual(sorted(tabs), answer["verified_closed_tab_ids"])
        self.assertEqual((1,2), (self.marks,self.finishes))
        self.assertNotIn("mark_tab",self.calls)
        self.assertEqual(origin,self.state["parallel"]["slot_chat_handoff"])
        cleanup = self.state["parallel"]["slot_cleanup"]
        self.assertTrue(cleanup["acknowledged"] and cleanup["carried_handoff"])
        self.assertNotEqual(origin["work"], cleanup["work"])
        self.assertEqual(origin, dict(cleanup["protected_handoff"], marked=True))
        self.assertIn(self.bridge.user_tab,self.bridge.tabs)
        self.assertTrue(self.bridge.tabs[self.old_chat]["active"])
        self.assertEqual("handoff", self.bridge.marked[self.old_chat])
        self.assertEqual([op],[row["operation_id"] for row in
                               Ledger(self.root).unresolved_round_attempts(self.state["round_id"])])
        self.assertFalse(self.bridge.contacts)

    def test_carry_requires_immediate_predecessor_and_two_live_keep_observations(self):
        from storage import Checkpoint
        tabs, _ = self.later_segment_with_carried_chat()
        prior = self.state["parallel"]["slot_cleanup"]["post_work"]
        cp = Checkpoint(self.root)
        cp.state["parallel"]["slot_cleanup"]["post_work"] = "some-unrelated-work"
        cp.save(refresh_views=False)
        self.assertFalse(self.step("recheck-source-slots").get("verified_closed_tab_ids"))
        cp = Checkpoint(self.root)
        cp.state["parallel"]["slot_cleanup"]["post_work"] = prior
        cp.save(refresh_views=False)
        self.bridge.marked.pop(self.old_chat)
        self.assertFalse(self.step("recheck-source-slots").get("verified_closed_tab_ids"))
        self.assertEqual((1,1), (self.marks,self.finishes))
        self.assertTrue(tabs <= self.bridge.tabs.keys())

    def test_lost_native_keep_after_carried_finish_never_refills_or_repeats(self):
        tabs, _ = self.later_segment_with_carried_chat()
        self.hide_handoff_receipt = True
        self.lose_kept_tab_mark_after_finish = True
        self.assertEqual("bridge_error", self.step("recheck-source-slots")["code"])
        self.assertTrue(tabs.isdisjoint(self.bridge.tabs))
        self.assertIn(self.old_chat,self.bridge.tabs)
        self.assertFalse(any(self.state["source_tabs"][str(t)].get("released") for t in tabs))
        self.assertEqual("bridge_error", self.step("recheck-source-slots")["code"])
        self.assertEqual((1,2), (self.marks,self.finishes))
        self.assertFalse(self.bridge.contacts)

    def test_unattested_mark_never_starts_finish_or_repeats_mark(self):
        old, _ = self.receipt_blocked()
        self.invalid_mark = True
        for _ in range(2):
            result = self.step("recheck-source-slots")
            self.assertEqual("bridge_error",result["code"])
        self.assertEqual((1,0),(self.marks,self.finishes))
        self.assertTrue(set(old) <= self.bridge.tabs.keys())

    def test_second_unknown_or_real_challenge_prevents_any_mark_or_finish(self):
        from ledger import Ledger
        old, _ = self.receipt_blocked()
        s = self.state
        Ledger(self.root).record(s["session_id"],{"jobId":"another-unknown"},"unknown","APPROVE",
                      operation_id="second-receipt",round_id=s["round_id"],account_name=s["account_name"])
        held = self.step("recheck-source-slots")
        self.assertEqual([],held["verified_closed_tab_ids"])
        self.bridge.tabs[old[1]]["url"] = "https://www.zhipin.com/verify/"
        self.assertEqual("risk_control",self.step("recheck-source-slots")["code"])
        self.assertEqual((0,0),(self.marks,self.finishes))
        self.assertTrue(set(old) <= self.bridge.tabs.keys())

    def test_crash_or_absent_handoff_proof_keeps_journal_and_never_replays_finish(self):
        old, _ = self.receipt_blocked()
        self.hide_handoff_receipt = True
        result = self.step("recheck-source-slots")
        self.assertEqual("bridge_error",result["code"])
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertIn(self.old_chat,self.bridge.tabs)
        self.assertFalse(self.state["parallel"]["slot_cleanup"].get("acknowledged"))
        self.assertFalse(any(self.state["source_tabs"][str(t)].get("released") for t in old))
        self.assertIn(self.step("recheck-source-slots")["code"],{"stale_page","bridge_error"})
        self.assertEqual((1,1),(self.marks,self.finishes))
        self.assertFalse(self.bridge.contacts)

    def test_old_or_missing_guard_evidence_requires_handoff_then_recovers(self):
        old=self.stuck();self.allow_finish=False
        from storage import Checkpoint
        cp=Checkpoint(self.root)
        for lane in cp.state["parallel"]["lanes"].values():
            lane.pop("guarded_park_time",None)
        cp.save(refresh_views=False)
        self.assertEqual("manual_page_release",self.step("recheck-source-slots")["control_point"])
        del self.bridge.tabs[old[1]]
        self.assertEqual([old[1]],self.step("recheck-source-slots")["verified_closed_tab_ids"])
        self.assertEqual(0,self.finishes)

    def test_unknown_managed_page_prevents_finish_and_survives(self):
        self.stuck(); self.allow_finish=False
        self.bridge.tabs[999]=dict(tabId=999,active=False,url="https://example.test/unrelated")
        self.bridge.owner[999]=self.state["bridge_session"]
        result=self.step("recheck-source-slots")
        self.assertEqual("manual_page_release",result["control_point"])
        self.assertEqual([],result["verified_closed_tab_ids"])
        self.assertIn(999,self.bridge.tabs)
        self.assertNotIn(999,result["task_tab_ids"])
        self.assertEqual(0,self.finishes)

    def test_work_change_and_incomplete_metadata_never_free_a_slot(self):
        old=self.stuck();del self.bridge.tabs[old[0]];self.allow_finish=False
        import parallel_coordinator as pc
        from scripts.serial_loop import parser
        from workflow import Workflow
        flow=Workflow(self.root,parser().parse_args(["--step","recheck-source-slots","--work-dir",str(self.root)]))
        for attr in ("swap_work","fail_list"):
            setattr(self,attr,True)
            with self.assertRaises(BrowserError):
                pc.recheck_source_slots(flow)
            setattr(self,attr,False)
            self.assertFalse(self.state["source_tabs"][str(old[0])].get("released"))
        self.assertEqual(0,self.finishes)

    def test_visible_challenge_stops_without_touching_the_tab(self):
        old=self.stuck();self.allow_finish=False
        self.age_one_parked_source(old[0])
        self.bridge.tabs[old[0]]["url"]="https://www.zhipin.com/verify/"
        result=self.step("recheck-source-slots")
        self.assertEqual("risk_control",result["code"])
        self.assertEqual(old[0],result["incident_tab"])
        self.assertEqual(0,self.finishes)
        self.assertEqual([],self.bridge.closed)
        self.assertTrue(set(self.calls) <= {"list_tabs","list_browser_tabs"})

    def test_ambiguous_finish_keeps_journal_and_never_replays(self):
        old=self.stuck();self.hide_receipt=True
        from scripts.serial_loop import parser
        from workflow import Workflow
        import parallel_coordinator as pc
        from browser import BrowserError
        def recheck():
            f=Workflow(self.root,parser().parse_args(["--step","recheck-source-slots","--work-dir",str(self.root)]))
            return pc.recheck_source_slots(f)
        with self.assertRaises(BrowserError): recheck()
        with self.assertRaises(BrowserError): recheck()
        self.assertEqual(1,self.finishes)
        self.assertFalse(self.state["parallel"]["slot_cleanup"].get("acknowledged"))
        self.assertFalse(any(self.state["source_tabs"][str(t)].get("released") for t in old))

"""Test static quotas and verified handoff with only an offline WebBridge."""
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from browser import Browser
import execution_roles
from ledger import Ledger
from round_plan import validate_round_plan
from scripts.serial_loop import parser, validate_options
from storage import Checkpoint, StopRequested, exclusive, now, read_json, write_json
from test_parallel_discovery import OfflineBridge
import tiers
from workflow import Workflow


LABELS = ["P1", "P1.5", "P2", "P3", "P4"]
OLD = "a" * 32
NEW = "b" * 32
ACCOUNT = "fixture-user"


def rule(carry=True):
    return {"target":30, "protected_tiers":LABELS[:2], "protected_min":17, "tier_caps":{"P4":4},
            **({"carry_from_round":OLD} if carry else {})}


def plan(carry=True):
    return dict(execution_owner="operational_executor", subagent_count=3,
                cross_page_priority=dict(tiers=LABELS, keywords=["alpha","beta","gamma"],
                                         include_recommendation=False, immediate_tiers=LABELS, static_quota=rule(carry)))


class StaticRoundQuota(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ledger = Ledger(self.root)
        self.flow = SimpleNamespace(ledger=self.ledger, args=SimpleNamespace(additional=28),
            requested_plan=validate_round_plan(plan()), s=dict(round_id=OLD, round_target=30, phase="finished",
                                                              account_name=ACCOUNT, ended_explicitly=True))
        self.send("prior-high", "P1", old=True)
        self.send("prior-low", "P2", old=True)

    def send(self, key, tier, outcome="success", *, old=False, account=ACCOUNT):
        rid, session = (OLD, "original") if old else (NEW, "fresh")
        return self.ledger.record(session, {"jobId":key}, outcome, "APPROVE", operation_id=key,
             tier=tier, account_name=account, round_id=rid, receipt={"evidence_kind":"delivery_notice"} if outcome=="success" else None)

    def new_flow(self):
        carry = tiers.validate_static_opening(self.flow)
        self.flow.s = dict(round_id=NEW, round_target=28, account_name=ACCOUNT, static_quota_carried=carry,
                           cross_page=tiers.from_scope(self.flow.requested_plan["cross_page_priority"]))
        return self.flow

    def test_static_reservation_is_not_a_percentage_of_current_sends(self):
        f = self.new_flow()
        self.assertTrue(tiers.quota_allows(f, "P4"))
        for i in range(4):
            self.send("p4"+str(i), "P4")
        self.assertFalse(tiers.quota_allows(f, "P4"))
        self.assertTrue(tiers.quota_allows(f, "P3"))
        for i in range(7):
            self.send("p3"+str(i), "P3")
        pending=self.send("unknown-p2", "P2", "unknown")
        self.assertFalse(tiers.quota_allows(f, "P3"))
        self.assertTrue(tiers.quota_allows(f, "P1") and tiers.quota_allows(f, "P1.5"))
        self.assertEqual(1, tiers.quota_snapshot(f)["protected_confirmed"])
        self.ledger.review_attempt(pending["operation_id"], "failed", "Fixture known failure")
        self.assertTrue(tiers.quota_allows(f, "P2"))
        self.send("last-low", "P2")
        for i in range(15):
            self.send("high"+str(i), "P1.5")
        self.assertTrue(tiers.quota_allows(f, "P1"))
        self.assertFalse(tiers.quota_allows(f, "P3"))
        self.send("last-high", "P1")
        self.assertEqual((30, 17, 2), tuple(tiers.quota_snapshot(f)[k] for k in
                         ("confirmed", "protected_confirmed", "carried_confirmed")))
        self.assertFalse(any(tiers.quota_allows(f,t) for t in LABELS))
        self.assertEqual(2, self.ledger.confirmed_round_success(OLD))
        self.assertEqual(28, self.ledger.confirmed_round_success(NEW))

    def test_inflight_and_ambiguous_pending_count_conservatively(self):
        f = self.new_flow()
        for i in range(3):
            self.send("p4"+str(i), "P4")
        self.send("pending-without-tier", None, "unknown")
        self.assertFalse(tiers.quota_allows(f, "P4"))
        self.assertEqual(1, tiers.quota_snapshot(f)["pending"])
        self.ledger.review_attempt("pending-without-tier", "failed", "Fixture no delivery")
        f.s.update(inflight={"jobId":"pending-low"}, decision={"tier":"P4"})
        self.assertFalse(tiers.quota_allows(f, "P4"))
        self.assertTrue(tiers.quota_allows(f, "P4", tiers.static_quota_snapshot(
            f, f.s["cross_page"]["static_quota"], exclude_inflight=True)))

    def test_p4_at_head_does_not_block_next_eligible_ready_or_later_offer(self):
        f = self.new_flow()
        for i in range(4):
            self.send("confirmed"+str(i), "P4")
        scope = f.s["cross_page"]
        def ready(key, tier):
            scope["candidates"][key] = dict(status="ready", tier=tier, priority=0,
                                             decision={"tier":tier}, job={"jobId":key})
        ready("at-cap", "P4")
        f.s.update(parallel={"fixture":True}, phase="parallel_discovery")
        f.target_progress = lambda: {"remaining":24}
        f.round_wait = lambda: []
        self.assertFalse(tiers.offer_stream(f))
        self.assertEqual(["at-cap"], scope["static_quota_deferred"])
        ready("next-valid", "P3")
        self.assertTrue(tiers.offer_stream(f))
        self.assertEqual("next-valid", f.s["queue"][0]["jobId"])
        self.assertEqual("ready", scope["candidates"]["at-cap"]["status"])

    def test_quota_is_checked_again_at_original_send_edge(self):
        f = self.new_flow()
        for i in range(4):
            self.send("confirmed"+str(i), "P4")
        f.args.job_id="at-cap"
        f.root=self.root
        f.s.update(inflight={"jobId":"at-cap"}, decision={"tier":"P4"})
        with patch.object(execution_roles,"clearance",return_value=None) as guard:
            with self.assertRaises(StopRequested) as blocked:
                execution_roles.before_mutation(f)
            self.assertEqual("quota_deferred", blocked.exception.code)
            guard.assert_called_once_with(f,contact=True)
            f.s["decision"]["tier"]="P3"
            execution_roles.before_mutation(f)
            write_json(self.root/"batch_delivery_stop.json", {"code":"risk_control","detail":"fixture"})
            with self.assertRaisesRegex(Exception,"fixture"):
                execution_roles.before_mutation(f)

    def test_unsettled_or_mismatching_original_does_not_grant_credit(self):
        with self.assertRaises(ValueError):
            tiers.validate_static_opening(SimpleNamespace(**(vars(self.flow) | {"args":SimpleNamespace(additional=29)})))
        self.send("old-unknown", "P4", "unknown", old=True)
        with self.assertRaises(ValueError):
            tiers.validate_static_opening(self.flow)
        self.ledger.review_attempt("old-unknown","failed","Fixture no delivery")
        self.assertEqual(2, len(tiers.validate_static_opening(self.flow)))
        self.send("wrong-account","P1",old=True,account="other")
        self.flow.args.additional=27
        with self.assertRaises(ValueError):
            tiers.validate_static_opening(self.flow)

    def test_invalid_configuration_rejected_and_no_legacy_fallback(self):
        for changed in ({"protected_min":True}, {"tier_caps":{"P4":-1}}, {"carry_from_round":"prior"},
                        {"protected_tiers":["not-a-tier"]}):
            data=plan()
            data["cross_page_priority"]["static_quota"].update(changed)
            with self.subTest(changed=changed),self.assertRaises(ValueError):
                validate_round_plan(data)
        data=plan()
        data["cross_page_priority"]["confirmed_share"]={"tiers":["P1"],"gt_percent":55}
        with self.assertRaises(ValueError):
            validate_round_plan(data)
        data=plan()
        del data["execution_owner"]
        with self.assertRaises(ValueError):
            validate_round_plan(data)


class StaticOldPageHandoff(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root=Path(scratch.name)
        write_json(self.root/"user_profile.json",{"location_mode":"any"})
        self.profile=self.root/"plan-for-fixture.json"
        write_json(self.profile,plan())
        self.grant=self.root/"fixture-grant.json"
        write_json(self.grant,{"authority_model":"workflow_only","scope":"coordinate_and_contact",
            "authorization_ref":"SYNTHETIC TRANSPORT FIXTURE ONLY",
            "expires_at":(now()+timedelta(minutes=30)).isoformat(),"daemon_url":"http://127.0.0.1:1",
            "executor":{"agent_id":"single"},"host":{"agent_id":"host"},"auditor":{"agent_id":"separate"}})
        self.site=OfflineBridge()
        self.site.pages={"alpha":["x"],"beta":["y"],"gamma":["z"],"delta":["out"]}
        self.ledger=Ledger(self.root)
        self.old_tabs = {112,113,114}
        self.new_opens=[]
        self.site.next_tab=120
        for guard in (patch.dict(os.environ,{"BOSS_SUBMIT_PROFILE":""}),
                      patch.object(Browser,"_native_witness",return_value=True),
                      patch("browser.load_local_plan",return_value=(self.site.plan,"fixtureDOM")),
                      patch.object(Browser,"_request",lambda driver,*a,**kw:self.request(driver,*a,**kw)),
                      patch("urllib.request.OpenerDirector.open",side_effect=AssertionError("No network")),
                      patch("socket.create_connection",side_effect=AssertionError("No sockets"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.seed()

    def request(self, driver, route, payload=None, timeout=None):
        if route=="/command" and payload["action"]=="navigate":
            args=payload["args"]
            if args.get("newTab"):
                self.new_opens.append(len(self.old_tabs.intersection(self.site.tabs)))
        return self.site.request(driver,route,payload,timeout)

    def seed(self):
        cp=Checkpoint(self.root)
        s=cp.state
        s.update(round_id=OLD, round_target=30, date=now().date().isoformat(), session_id="prior",
            phase="finished", ended_explicitly=True, account_name=ACCOUNT, bridge_session="boss-submit-old",
            stop_reason="risk_control", stop_detail="Synthetic historic flag", stop_manual=True, tab_id=114,
            results=[], browser_kind="chrome", source_tabs={},
            parallel={"safety_source":"gamma","lanes":{"gamma":{"incident_tab":114}},
                      "safety_incidents":[{"keyword":"gamma","tab_id":114,"code":"risk_control",
                                           "detail":"Synthetic historic flag"}]})
        for tid,key in zip(sorted(self.old_tabs),("alpha","beta","gamma")):
            url="https://www.zhipin.com/web/geek/job?query="+key
            self.site.tabs[tid]=dict(tabId=tid,url=url,active=False)
            self.site.owner[tid]="boss-submit-old"
            s["source_tabs"][str(tid)]=dict(tab_id=tid,session="boss-submit-old",url=url,
                                          keyword=key,created_in_round=OLD,borrowed=False)
        cp.save(refresh_views=False)
        for key,tier in (("old-high","P1"),("old-low","P2")):
            self.ledger.record("prior",{"jobId":key},"success","APPROVE",receipt={"evidence_kind":"delivery_notice"},
                               operation_id=key,round_id=OLD,tier=tier,account_name=ACCOUNT)

    def start(self, additional=28):
        step="init"
        args=parser().parse_args(["--step",step,"--actor-id","single","--new-round",
            "--execution-grant-file",str(self.grant),"--round-plan",str(self.profile),"--additional",str(additional)])
        validate_options(args)
        with exclusive(self.root,step=step):
            return Workflow(self.root,args).run()

    def test_standard_new_round_closes_three_then_allocates_and_carries_real_receipts(self):
        result=self.start()
        self.assertEqual(self.old_tabs,set(self.site.closed))
        self.assertEqual([0],self.new_opens)
        self.assertIn(self.site.user_tab,self.site.tabs)
        self.assertFalse(self.site.contacts)
        s=Checkpoint(self.root).state
        self.assertNotEqual(OLD,s["round_id"])
        self.assertEqual(28,s["round_target"])
        self.assertEqual(2,len(s["static_quota_carried"]))
        self.assertEqual(2,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.confirmed_round_success(s["round_id"]))
        self.assertNotIn("code", result)

    def test_real_notice_in_any_old_tab_prevents_even_closing_its_clean_peers(self):
        dom=self.site.dom
        def with_notice(tid,op,args):
            if tid==112 and op=="inspect":
                return {"error":"risk_control","detail":"Visible fixture challenge"}
            return dom(tid,op,args)
        self.site.dom=with_notice
        self.assertEqual("risk_control", self.start()["code"])
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)
        self.assertEqual(OLD, Checkpoint(self.root).state["round_id"])

    def test_pending_and_owned_disagreement_preserve_every_tab(self):
        self.ledger.record("prior",{"jobId":"unknown-old"},"unknown","APPROVE",operation_id="unknown-old",
                           round_id=OLD,tier="P4",account_name=ACCOUNT)
        with self.assertRaises(ValueError):
            self.start()
        self.assertFalse(self.site.closed or self.new_opens)
        self.ledger.review_attempt("unknown-old","failed","No fixture send")
        self.site.owner.pop(112)
        self.assertEqual("page_limit_reached",self.start()["code"])
        self.assertFalse(self.site.closed or self.new_opens)
        self.site.owner[112]="boss-submit-old"
        self.site.marked[112]="user"
        self.assertEqual("page_limit_reached",self.start()["code"])
        self.assertFalse(self.site.closed or self.new_opens)



class StaticCompletedRound(unittest.TestCase):
    setUp = StaticOldPageHandoff.setUp
    start = StaticOldPageHandoff.start
    work = "old-protected-work"
    post = "plugin-confirmed-new-work"

    def seed(self):
        StaticOldPageHandoff.seed(self)
        write_json(self.profile,plan(carry=False))
        self.native_calls = []
        self.keep = set()
        self.uncertain = False
        self.native_work = self.work
        from workflow import fresh_state
        state = Checkpoint(self.root)
        s = {**fresh_state({"daily_target":None}, "fixture", {}), **state.state}
        state.state = s
        s.update(phase="finished", ended_explicitly=False, target_met=True, stop_reason="target_reached",
                 stop_manual=False, work_id=self.work)
        s["parallel"] = {"pending_reviews":{}, "lanes":{}}
        s["cross_page"] = tiers.from_scope({"recommendation_only":True, "keywords":[], "tiers":LABELS})
        for tid in sorted(self.old_tabs):
            r = s["source_tabs"][str(tid)]
            s["parallel"]["lanes"][r["keyword"]] = {"status":"active", "keyword":r["keyword"],
                "target":dict(r), "account_name":ACCOUNT, "bound_work_id":self.work,
                "pending":[{"jobId":f"remaining-{tid}","title":"Unopened fixture card"}]}
        state.save(refresh_views=False)
        for i in range(28):
            key = "real-old-"+str(i)
            self.ledger.record("prior",{"jobId":key},"success","APPROVE",receipt={"evidence_kind":"delivery_notice"},
                               operation_id=key,round_id=OLD,tier="P1",account_name=ACCOUNT)
        self.assertEqual(30,self.ledger.confirmed_round_success(OLD))

    def request(self, driver, route, payload=None, timeout=None):
        if route == "/status":
            return dict(self.site.request(driver,route,payload,timeout), extension_version="2.0.43")
        old = payload["session"] == "boss-submit-old"
        cmd = payload["action"]
        if old:
            self.native_calls.append(cmd)
            self.assertIn(cmd,{"list_tabs","list_browser_tabs","finish_browser_work"})
        if old and cmd == "finish_browser_work":
            self.assertEqual({"workId":self.work},payload["args"])
            cp = Checkpoint(self.root).state
            self.assertEqual("finished",cp["phase"])
            self.assertTrue(cp["ended_explicitly"])
            self.assertEqual(self.old_tabs, set(cp["parallel"]["slot_cleanup"]["ids"]))
            self.assertEqual(1,len(list((self.root/"ended_rounds").glob("*.json"))))
            # Native protection applies at dispatch, including marks added after
            # inventories. A retained task page still occupies predecessor capacity.
            closed = sorted(self.old_tabs - self.keep)
            for tid in closed:
                self.site.tabs.pop(tid,None)
            self.site.closed.extend(closed)
            self.native_work = self.post
            if self.uncertain:
                return {"ok":False,"error":{"code":"transport_error","message":"synthetic lost receipt"}}
            return {"ok":True,"data":{"success":True,"closedTabIds":closed,"closed":len(closed),
                "workId":self.post,"releasedTabIds":list(self.keep),"failedTabs":[]}}
        out = StaticOldPageHandoff.request(self,driver,route,payload,timeout)
        if old and cmd == "list_tabs":
            out["data"]["workId"] = self.native_work
        return out

    def legacy_delivery_overwrites_only_borrowed(self, tabs, *, tamper=None, explicitly_borrowed=None):
        import subagent_worker as workers
        cp = Checkpoint(self.root)
        s = cp.state
        s["round_plan"] = plan(carry=False)
        flow = SimpleNamespace(root=self.root, s=s, cp=cp, args=SimpleNamespace(daemon_url=None))
        anchors = s["parallel"].setdefault("last_agent_tickets", {})
        for tid in tabs:
            source = s["source_tabs"][str(tid)]
            lane = s["parallel"]["lanes"][source["keyword"]]
            slot = lane["agent_slot"] = tid - 111
            owner = "read-only-fixture-" + str(slot)
            ticket = workers.create_ticket(flow,wave="c"*32,slot=slot,lane=lane,agent_id=owner)
            receipt = "fixture-reader-receipt-" + str(slot)
            out = workers._envelope(ticket,owner,lane,{"kind":"window"},kind="complete",receipt=receipt)
            write_json(Path(ticket["ticket"]).with_name("result.json"),out)
            if tid == tamper:
                ticket["assignment_sha256"] = "wrong-digest"
            anchors[str(slot)] = {"handle":ticket,"agent_id":owner,"receipt":receipt}
            if tid == explicitly_borrowed:
                source["borrowed"] = True
            else:
                del source["borrowed"]
        cp.save(refresh_views=False)

    def test_two_older_delivery_records_recover_only_missing_borrowed_field_from_real_assignment_shape(self):
        from source_lifecycle import _restore_missing_owned_evidence
        self.legacy_delivery_overwrites_only_borrowed((112,114))
        s = Checkpoint(self.root).state
        before = self.root.joinpath("serial_progress.json").read_bytes()
        restored = _restore_missing_owned_evidence(SimpleNamespace(root=self.root,s=s))
        self.assertEqual({112,114},set(restored))
        self.assertTrue(all(dict(s["source_tabs"][str(k)],borrowed=False)==v for k,v in restored.items()))
        self.assertEqual(before,self.root.joinpath("serial_progress.json").read_bytes())
        self.assertNotIn("code",self.start(30))
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertEqual(self.old_tabs,set(self.site.closed))
        self.assertEqual([0],self.new_opens)

    def test_missing_proof_or_explicit_borrowed_is_never_treated_as_owned(self):
        self.legacy_delivery_overwrites_only_borrowed((112,113,114),tamper=112,explicitly_borrowed=114)
        from source_lifecycle import _restore_missing_owned_evidence
        s = Checkpoint(self.root).state
        self.assertEqual({113},set(_restore_missing_owned_evidence(SimpleNamespace(root=self.root,s=s))))
        self.assertEqual("page_limit_reached",self.start(30)["code"])
        self.assertNotIn("finish_browser_work",self.native_calls)
        self.assertFalse(self.site.closed or self.new_opens)
        snap = Checkpoint(self.root).state
        self.assertNotIn("borrowed",snap["source_tabs"]["113"])
        self.assertIs(snap["source_tabs"]["114"]["borrowed"],True)

    def test_previously_attested_owner_must_also_be_in_current_browser_inventory(self):
        self.legacy_delivery_overwrites_only_borrowed((112,114))
        self.site.owner.pop(112)
        self.assertEqual("page_limit_reached",self.start(30)["code"])
        self.assertNotIn("finish_browser_work",self.native_calls)
        self.assertFalse(self.site.closed or self.new_opens)

    def test_binding_delivery_persists_explicit_and_previously_attested_borrowed_state(self):
        s = {"bridge_session":"fixture-browser", "round_id":OLD, "source_tabs":{}}
        context = SimpleNamespace(s=s,driver=SimpleNamespace(created_tab_id=112))
        context.adopt_allocation = lambda tid: None
        context.set_tab = lambda info: Workflow.set_tab(context,info)
        context.page_filters = lambda keyword: []
        context.binding_query = lambda keyword: None
        url = "https://www.zhipin.com/web/geek/jobs"
        info = {"tabId":112,"target_url":url,"borrowed":False}
        Workflow.bind_planned_page(context,info,"@recommend/2")
        self.assertIs(s["source_tabs"]["112"]["borrowed"],False)
        del info["borrowed"]
        Workflow.bind_planned_page(context,info,"@recommend/2")
        self.assertIs(s["source_tabs"]["112"]["borrowed"],False)
        self.assertEqual(OLD,s["source_tabs"]["112"]["created_in_round"])
        Workflow.bind_planned_page(context,dict(info,borrowed=True),"@recommend/2")
        self.assertIs(s["source_tabs"]["112"]["borrowed"],True)
        self.assertNotIn("created_in_round",s["source_tabs"]["112"])
        Workflow.bind_planned_page(context,dict(info,tabId=123),"@recommend/3")
        self.assertNotIn("borrowed",s["source_tabs"]["123"])

    def test_real_30_keeps_old_cursor_retires_whole_segment_and_starts_next_30(self):
        result = self.start(30)
        self.assertNotIn("code",result)
        self.assertEqual(self.old_tabs,set(self.site.closed))
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertEqual([0],self.new_opens)
        self.assertIn(self.site.user_tab,self.site.tabs)
        self.assertFalse(self.site.contacts)
        from storage import read_json
        saved = read_json(next((self.root/"ended_rounds").glob("*.json")))
        self.assertEqual(OLD,saved["round_id"])
        self.assertEqual({"remaining-112","remaining-113","remaining-114"},
                         {c["jobId"] for lane in saved["parallel"]["lanes"].values() for c in lane["pending"]})
        current = Checkpoint(self.root).state
        self.assertNotEqual(OLD,current["round_id"])
        self.assertEqual(30,current["round_target"])
        self.assertEqual(0,self.ledger.confirmed_round_success(current["round_id"]))
        self.assertEqual(30,self.ledger.confirmed_round_success(OLD))

    def test_native_protection_and_ambiguous_finish_are_not_replayed_or_opened_around(self):
        self.keep.add(113)
        r = self.start(30)
        self.assertEqual("page_limit_reached",r["code"])
        self.assertIn(113,self.site.tabs)
        self.assertEqual(self.old_tabs - {113},set(self.site.closed))
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertEqual("page_limit_reached",self.start(30)["code"])
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertFalse(self.new_opens or self.site.contacts)
        self.assertEqual(OLD,Checkpoint(self.root).state["round_id"])

    def test_transport_without_close_receipt_blocks_new_round_and_second_finish(self):
        self.uncertain = True
        self.assertEqual("bridge_error",self.start(30)["code"])
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertEqual("stale_page",self.start(30)["code"])
        self.assertEqual(1,self.native_calls.count("finish_browser_work"))
        self.assertFalse(self.new_opens or self.site.contacts)
        self.assertEqual(OLD,Checkpoint(self.root).state["round_id"])

    def test_unknown_ownership_or_real_daily_limit_never_retires_predecessor(self):
        self.site.owner.pop(112)
        result = self.start(30)
        self.assertEqual("page_limit_reached",result["code"])
        self.assertFalse(self.site.closed or self.new_opens)
        self.site.owner[112] = "boss-submit-old"
        write_json(self.root/"batch_delivery_stop.json",{"code":"daily_limit","at":now().isoformat(),
                                                        "detail":"Known limit","incident_tab":113})
        r = self.start(30)
        self.assertEqual("daily_limit",r["code"])
        self.assertEqual("次日 init",r["next"])
        self.assertEqual(113,r["incident_tab"])
        self.assertFalse(self.site.closed or self.new_opens)
        self.assertNotIn("finish_browser_work",self.native_calls)

    def test_unknown_send_or_independent_audit_never_archives_or_retires(self):
        self.ledger.record("prior",{"jobId":"unknown-old"},"unknown","APPROVE",operation_id="unknown-old",
                           round_id=OLD,tier="P4",account_name=ACCOUNT)
        self.assertEqual("awaiting_receipts",self.start(30)["code"])
        self.ledger.review_attempt("unknown-old","failed","No fixture send")
        cp = Checkpoint(self.root)
        cp.state["execution_audits"] = {"check-me":{"request":"open fixture audit"}}
        cp.save(refresh_views=False)
        self.assertEqual("review_unsettled",self.start(30)["code"])
        self.assertFalse(self.native_calls or self.site.closed or self.new_opens)
        self.assertFalse((self.root/"ended_rounds").exists())

    def test_saved_completion_without_30_real_receipts_never_retires(self):
        cp = Checkpoint(self.root)
        cp.state["round_target"] = 31
        cp.save(refresh_views=False)
        self.assertEqual("completion_unverified",self.start(30)["code"])
        self.assertFalse(self.native_calls or self.site.closed or self.new_opens)


class StaticPartialRiskClose(unittest.TestCase):
    setUp = StaticOldPageHandoff.setUp
    start = StaticOldPageHandoff.start
    incident_tab = 103
    old_work = "fixed-round-original-work"
    new_work = "confirmed-native-finish"
    original = "synthetic-risk-unknown"

    def seed(self):
        from workflow import digest, fresh_state
        StaticOldPageHandoff.seed(self)
        self.calls = []
        self.native_work = self.old_work
        self.lose_finish = False
        self.witness_result = None
        self.site.pages[""] = ["fixture-next"]
        config = plan(carry=False)
        config["parallel_pages"] = 3
        config["page_filters"] = {"recommend":[{"group":"type","value":"training","query_key":"exampleType"}]}
        cfg = config["cross_page_priority"]
        cfg.update(keywords=[],include_recommendation=True,recommendation_only=True)
        cfg["static_quota"] = dict(cfg["static_quota"],target=40,protected_min=23,tier_caps={"P4":6})
        write_json(self.profile,config)
        approved = validate_round_plan(config)
        with patch.object(execution_roles,"preflight",return_value=None):
            profile = Workflow(self.root,parser().parse_args(["--step","status"])).load_config()
        cp = Checkpoint(self.root)
        s = {**fresh_state(profile,digest(profile),{}),**cp.state}
        cp.state = s
        s.update(phase="parallel_discovery",ended_explicitly=False,target_met=False,
                 round_target=40, stop_reason="",stop_detail="",stop_manual=False,
                 work_id=self.old_work,round_plan=approved,profile_hash=digest(profile),
                 parallel={"pending_reviews":{},"lanes":{}},
                 cross_page=tiers.from_scope(approved["cross_page_priority"]))
        for tid,key in zip(sorted(self.old_tabs),("","@recommend/2","@recommend/3")):
            src = s["source_tabs"][str(tid)]
            src.update(url="https://www.zhipin.com/web/geek/jobs",keyword=key,applied_filters=[])
            self.site.tabs[tid].update(url=src["url"],active=False)
            s["parallel"]["lanes"][key] = dict(target=dict(src),keyword=key,account_name=ACCOUNT,
                                                bound_work_id=self.old_work,status="active",pending=[])
        self.ledger.record("prior",{"jobId":"untouched-original"},"unknown","APPROVE",operation_id=self.original,
                           round_id=OLD,tier="P1.5",account_name=ACCOUNT,source_tab_id=self.incident_tab,
                           source_url="https://www.zhipin.com/web/geek/jobs",outcome_code="risk_control",
                           attempted_at=(now()-timedelta(minutes=5)).isoformat())
        for i in range(37):
            key=f"initial-{i}"
            self.ledger.record("prior",{"jobId":key},"success","APPROVE",operation_id=key,
                       round_id=OLD,account_name=ACCOUNT,tier="P1" if i<21 else "P2",
                       receipt={"status":"success","evidence_kind":"delivery_notice"}, source_tab_id=112,
                       attempted_at=(now()-timedelta(minutes=1)).isoformat())
        execution_roles.bind(s,execution_roles.grant_file(self.grant,mode=execution_roles.OPERATIONAL))
        cp.save(refresh_views=False)
        with patch.object(execution_roles,"preflight",return_value=None):
            runtime = Workflow(self.root,parser().parse_args(["--step","end-round"])); effective=runtime.load_config()
        cp.state.update(profile_hash=digest(effective), effective_profile=effective)
        cp.save(refresh_views=False)

    def archive_partial(self, *, actor="single", rid=OLD):
        step="end-round"
        args=parser().parse_args(["--step",step,"--actor-id",actor,"--archive-saturated-risk","--old-round-id",rid])
        validate_options(args)
        with exclusive(self.root,step=step):
            return Workflow(self.root,args).run()

    def request(self, driver, route, payload=None, timeout=None):
        if route=="/status":
            return dict(self.site.request(driver,route,payload,timeout),extension_version="2.0.43")
        cmd, args = payload["action"], payload["args"]
        self.assertNotEqual(self.incident_tab,args.get("tabId"), "Never touch original unknown page")
        old = payload["session"] == "boss-submit-old"
        self.calls.append((old,cmd))
        if old and cmd=="finish_browser_work":
            self.assertEqual({"workId":self.old_work},args)
            saved = Checkpoint(self.root).state
            self.assertEqual("partial_unmet",saved["partial_risk_close"]["outcome"])
            self.assertFalse(saved["target_met"])
            self.assertEqual([self.original],saved["parallel"]["slot_cleanup"]["pending_operations"])
            if self.lose_finish:
                return {"ok":False,"error":{"code":"transport_error","message":"simulated lost close acknowledgement"}}
            closed = sorted(self.old_tabs)
            for i in closed:
                del self.site.tabs[i]
            self.site.closed.extend(closed)
            self.native_work = self.new_work
            return {"ok":True,"data":{"success":True,"closedTabIds":closed,"closed":len(closed),
                                        "workId":self.native_work,"failedTabs":[]}}
        out = StaticOldPageHandoff.request(self,driver,route,payload,timeout)
        if old and cmd=="list_tabs" and out.get("ok"):
            out["data"]["workId"] = self.native_work
        return out

    def test_partial_keeps_unknown_and_old_shortfall_and_starts_independent_round(self):
        from round_lifecycle import partial_day_budget
        raw = self.ledger.get_operation(self.original)
        with self.assertRaises(execution_roles.ExecutionDenied):
            self.start(40)
        self.assertTrue(self.archive_partial()["previous_round"])
        self.assertFalse(self.site.closed or self.new_opens)
        result = self.start(40)
        self.assertNotIn("code",result)
        self.assertEqual(dict(outcome="partial_unmet",confirmed=39,target=40,unknown=1,
                              protected_confirmed=22,protected_min=23),result["previous_round"])
        self.assertEqual(self.old_tabs, set(self.site.closed))
        self.assertEqual([0],self.new_opens)
        self.assertIn(self.site.user_tab,self.site.tabs)
        self.assertFalse(self.site.contacts)
        s = Checkpoint(self.root).state
        self.assertNotEqual(OLD,s["round_id"])
        self.assertEqual(40,s["round_target"])
        self.assertEqual({},s["static_quota_carried"])
        self.assertEqual({},s.get("archived_receipt_hold") or {})
        self.assertEqual(39,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.confirmed_round_success(s["round_id"]))
        self.assertEqual(raw,self.ledger.get_operation(self.original))
        self.assertEqual({"untouched-original"},self.ledger.delivery_blocks(s,("untouched-original","different")))
        archive, = (self.root/"ended_rounds").glob("*.json")
        self.assertFalse(read_json(archive)["target_met"])
        self.assertEqual(OLD,read_json(archive)["round_id"])
        f=SimpleNamespace(s=s,ledger=self.ledger,plan={"limits":{"fatal":41}})
        self.assertIsNone(partial_day_budget(f))
        f.plan["limits"]["fatal"] = 40
        self.assertEqual("receipt_budget_reserved",partial_day_budget(f)["code"])
        self.assertIsNone(partial_day_budget(f)["next"])

    def test_visible_original_page_does_not_archive_or_retire(self):
        self.site.tabs[self.incident_tab] = dict(tabId=self.incident_tab,
                     url="https://www.zhipin.com/web/geek/jobs",active=False)
        self.site.owner[self.incident_tab] = "other-work"
        self.assertEqual("page_limit_reached",self.archive_partial()["code"])
        self.assertEqual(OLD,Checkpoint(self.root).state["round_id"])
        self.assertFalse((self.root/"ended_rounds").exists())
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)

    def test_current_risk_guard_and_unverified_account_are_not_an_old_receipt(self):
        dom = self.site.dom
        for issue in ("risk_control","account_mismatch"):
            def fault(tid,op,args):
                if tid in self.old_tabs and op=="inspect":
                    if issue=="risk_control":
                        return {"error":"risk_control","detail":"Fixture actual platform barrier"}
                    return dict(dom(tid,op,args),user="different-account")
                return dom(tid,op,args)
            self.site.dom = fault
            self.assertEqual(issue,self.archive_partial()["code"])
            self.assertFalse((self.root/"ended_rounds").exists())
            self.assertFalse(self.site.closed or self.new_opens)

    def test_live_pending_work_or_real_limit_is_not_partial_close(self):
        p = self.root/"batch_delivery_stop.json"
        write_json(p,{"code":"daily_limit","at":now().isoformat(),"detail":"Fixture actual cap"})
        self.assertEqual("awaiting_receipts",self.archive_partial()["code"])
        p.unlink()
        cp = Checkpoint(self.root)
        cp.state["execution_audits"] = {"not-finished":{"request":"fixture-request"}}
        cp.save(refresh_views=False)
        self.assertEqual("awaiting_receipts",self.archive_partial()["code"])
        self.assertFalse((self.root/"ended_rounds").exists())
        self.assertFalse(self.site.closed or self.new_opens)

    def test_wrong_round_day_and_old_actor_cannot_be_overridden(self):
        with self.assertRaises(execution_roles.ExecutionDenied):
            self.archive_partial(actor="separate")
        self.assertEqual("prior_round_mismatch",self.archive_partial(rid=NEW)["code"])
        cp=Checkpoint(self.root)
        cp.state["date"]=(now()-timedelta(days=1)).date().isoformat()
        cp.save(refresh_views=False)
        self.assertEqual("awaiting_receipts",self.archive_partial()["code"])
        self.assertFalse(self.calls or self.site.closed or self.new_opens)
        self.assertFalse((self.root/"ended_rounds").exists())

    def test_new_config_cannot_modify_protected_minimum_or_fill_the_old_slot(self):
        self.assertIn("previous_round",self.archive_partial())
        selected=read_json(self.profile)
        fixed=selected["cross_page_priority"]["static_quota"]
        fixed["protected_min"]=22
        write_json(self.profile,selected)
        self.assertEqual("awaiting_receipts",self.start(40)["code"])
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)
        fixed["protected_min"]=23
        fixed["carry_from_round"]=OLD
        write_json(self.profile,selected)
        self.assertEqual("awaiting_receipts",self.start(1)["code"])
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)

    def test_different_bridge_or_executor_cannot_claim_partial_predecessor(self):
        self.assertIn("previous_round",self.archive_partial())
        grant = read_json(self.grant)
        grant["daemon_url"] = "http://127.0.0.1:2"
        write_json(self.grant,grant)
        self.assertEqual("prior_scope_unverified",self.start(40)["code"])
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)
        grant["daemon_url"] = "http://127.0.0.1:1"
        grant["executor"] = {"agent_id":"different"}
        write_json(self.grant,grant)
        args=parser().parse_args(["--step","init","--actor-id","different","--new-round",
            "--execution-grant-file",str(self.grant),"--round-plan",str(self.profile),"--additional","40"])
        with exclusive(self.root,step="init"):
            self.assertEqual("prior_scope_unverified",Workflow(self.root,args).run()["code"])
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)

    def test_later_round_keeps_the_exact_prior_unknown_and_its_budget(self):
        self.assertIn("previous_round",self.archive_partial())
        self.assertNotIn("code",self.start(40))
        from workflow import Workflow
        cp=Checkpoint(self.root); s=cp.state
        before=dict(s["prior_partial_risk_close"])
        # Simulated 40 real positives terminate the next *independent* round.
        for i in range(40):
            key=f"r3-fixture-{i}"
            self.ledger.record(s["session_id"],{"jobId":key},"success","APPROVE",operation_id=key,
                        round_id=s["round_id"],account_name=ACCOUNT,tier="P1" if i<23 else "P2",
                        receipt={"status":"success","evidence_kind":"delivery_notice"})
        s.update(phase="finished",target_met=True,ended_explicitly=True,stop_reason="target_reached")
        # Reuse local lifecycle for the following verified target via empty prior
        # transport; the test below exercises their shared Workflow.init state copy.
        cp.save(refresh_views=False)
        plan30=read_json(self.profile)
        config=plan30["cross_page_priority"]["static_quota"]
        config.update(target=30,protected_min=17,tier_caps={"P4":4})
        write_json(self.profile,plan30)
        a=parser().parse_args(["--step","init","--actor-id","single","--new-round",
            "--execution-grant-file",str(self.grant),"--round-plan",str(self.profile),"--additional","30"])
        with patch("source_lifecycle.close_verified_predecessor"), patch.object(Workflow,"open_first_source",return_value={}):
            with exclusive(self.root,step="init"):
                Workflow(self.root,a).run()
        final=Checkpoint(self.root).state
        self.assertEqual(30,final["round_target"])
        self.assertEqual(17,final["cross_page"]["static_quota"]["protected_min"])
        self.assertEqual(before,final["prior_partial_risk_close"])
        self.assertEqual("unknown",self.ledger.get_operation(self.original)["status"])
        self.assertFalse(self.site.contacts)

    def test_unknown_native_close_receipt_is_not_repeated_or_counted(self):
        self.lose_finish=True
        self.assertIn("previous_round",self.archive_partial())
        self.assertEqual("bridge_error",self.start(40)["code"])
        self.assertEqual("bridge_error",self.start(40)["code"])
        self.assertEqual(1,self.calls.count((True,"finish_browser_work")))
        self.assertFalse(self.site.closed or self.new_opens or self.site.contacts)
        self.assertEqual("unknown",self.ledger.get_operation(self.original)["status"])
        self.assertFalse(Checkpoint(self.root).state["target_met"])


class StaticReceiptRollover(unittest.TestCase):
    setUp = StaticOldPageHandoff.setUp
    start = StaticOldPageHandoff.start
    prior_work = "before-original-handoff"
    work = "current-old-work"
    after = "after-old-close"

    def seed(self):
        from hashlib import sha256
        from workflow import digest, fresh_state
        StaticOldPageHandoff.seed(self)
        custom = plan(carry=False)
        custom["parallel_pages"] = 3
        custom["page_filters"] = {"recommend":[{"group":"type","value":"training","query_key":"exampleType"}]}
        scope = custom["cross_page_priority"]
        scope.update(keywords=[],include_recommendation=True,recommendation_only=True)
        write_json(self.profile,custom)
        normalized = validate_round_plan(custom)
        cp = Checkpoint(self.root)
        profile = {"location_mode":"any"}
        args = parser().parse_args(["--step","status"])
        if hasattr(args,"require_rehearsal"):
            args.require_rehearsal = False
        # Match the fixture's real effective profile, as init would.
        with patch.object(execution_roles,"preflight",return_value=None):
            current = Workflow(self.root,args)
            profile = current.load_config()
        s = {**fresh_state(profile,digest(profile),{}),**cp.state}
        cp.state = s
        self.chat = 112
        self.operation = "pinned-original-op"
        self.native_work = self.work
        self.native_finishes = 0
        self.fail_before_receipt = self.fail_after_receipt = False
        self.calls = []
        s.update(phase="finished",ended_explicitly=True,stop_reason="",stop_detail="",stop_manual=False,
                 work_id=self.work,round_plan=normalized,profile_hash=digest(profile),
                 effective_profile=profile,parallel={"pending_reviews":{},"lanes":{}},
                 cross_page=tiers.from_scope(normalized["cross_page_priority"]))
        original = dict(tab_id=self.chat,url="https://www.zhipin.com/web/geek/chat",operation_id=self.operation,
                        session=s["bridge_session"],work=self.prior_work,round_id=OLD,foreground=True)
        s["parallel"]["slot_chat_handoff"] = dict(original,marked=True)
        s["parallel"]["slot_cleanup"] = dict(work=self.prior_work,session=s["bridge_session"],ids=[109,110],
             closed=[109,110],protected_handoff=original,acknowledged=True,post_work=self.work,
             pending_operations=[self.operation])
        self.site.marked[self.chat] = "handoff"
        for tid,key in zip(sorted(self.old_tabs),("","@recommend/2","@recommend/3")):
            r = s["source_tabs"][str(tid)]
            r.update(url="https://www.zhipin.com/web/geek/jobs",keyword=key,applied_filters=[])
            self.site.tabs[tid].update(url=original["url"] if tid==self.chat else r["url"],active=tid==self.chat)
            s["parallel"]["lanes"][key]=dict(target=dict(r),account_name=ACCOUNT,bound_work_id=self.work,
                   keyword=key,status="active",pending=[{"jobId":f"unread-{tid}"}])
        for i in range(27):
            job = f"old-confirmed-{i}"
            self.ledger.record("prior",{"jobId":job},"success","APPROVE",operation_id=job,
                      receipt={"evidence_kind":"delivery_notice"},round_id=OLD,tier="P1" if i<16 else "P2",
                      account_name=ACCOUNT)
        self.ledger.record("prior",{"jobId":"protected-job"},"unknown","APPROVE",operation_id=self.operation,
                 round_id=OLD,tier="P2",account_name=ACCOUNT,source_tab_id=self.chat,outcome_code="wrong_landing",
                 detail="当前专用标签页已离开职位列表：/web/geek/chat")
        cp.save(refresh_views=False)
        self.original_archive = self.root/"ended_rounds"/(sha256(b"prior").hexdigest()+".json")
        write_json(self.original_archive,s)
        self.site.pages[""] = ["new-source-card"]

    def request(self, driver, route, payload=None, timeout=None):
        if route=="/status":
            return dict(self.site.request(driver,route,payload,timeout),extension_version="2.0.43")
        command = payload["action"]
        params = payload["args"]
        self.assertNotEqual(self.chat,params.get("tabId"), "Prior chat must not be selected, read, navigated or closed")
        self.assertNotEqual("mark_tab",command)
        self.calls.append(command)
        scope = payload["session"] == "boss-submit-old"
        if scope and command == "finish_browser_work":
            self.native_finishes += 1
            self.assertEqual({"workId":self.work},params)
            current = Checkpoint(self.root).state
            self.assertEqual("finished",current["phase"])
            self.assertFalse(current["target_met"])
            pending = current["receipt_rollover"]
            self.assertEqual((self.operation,29),(pending["operation_id"],pending["confirmed_at_seal"]))
            for tid in self.old_tabs-{self.chat}:
                self.site.tabs.pop(tid)
                self.site.closed.append(tid)
            self.native_work = self.after
            if self.fail_before_receipt:
                return {"ok":False,"error":{"code":"transport_error","message":"Fixture unknown result"}}
            return {"ok":True,"data":{"success":True,"closed":2,"closedTabIds":[113,114],
                    "handoffTabIds":[],"remainingTabIds":[112],"failedTabs":[]}}
        result = StaticOldPageHandoff.request(self,driver,route,payload,timeout)
        if scope and command == "list_tabs":
            result["data"]["workId"] = self.native_work
            if self.fail_after_receipt and self.native_work == self.after:
                self.fail_after_receipt = False
                result["data"]["tabs"] = [{}]
        return result

    def run_step(self,step,*args,role="single"):
        parsed=parser().parse_args(["--step",step,"--actor-id",role,*args])
        validate_options(parsed)
        with exclusive(self.root,step=step):
            return Workflow(self.root,parsed).run()

    def test_sealed_slot_keeps_old_archive_and_two_live_sources_no_duplicate_and_late_credit(self):
        old = self.original_archive.read_bytes()
        self.assertNotIn("code",self.start(30))
        self.assertEqual([1],self.new_opens)
        self.assertEqual({113,114},set(self.site.closed))
        self.assertEqual(1,self.native_finishes)
        fresh = Checkpoint(self.root).state
        self.assertNotEqual(OLD,fresh["round_id"])
        self.assertEqual(30,fresh["round_target"])
        self.assertEqual(29,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.confirmed_round_success(fresh["round_id"]))
        self.assertEqual(old,self.original_archive.read_bytes())
        self.assertEqual(1,len(list((self.root/"archived_receipts").glob("*.json"))))
        self.assertEqual({"protected-job"}, self.ledger.delivery_blocks(fresh,["protected-job","another"]))
        self.assertFalse(self.site.contacts)
        self.assertNotIn("code",self.run_step("confirm"))
        work=self.run_step("subagent-dispatch")
        self.assertEqual(2,len(work["tickets"]))
        self.assertEqual([1,1],self.new_opens)
        self.assertEqual("handoff",self.site.marked[self.chat])
        self.assertEqual(29,self.ledger.confirmed_round_success(OLD))
        named=["--job-id","protected-job","--operation-id",self.operation]
        self.assertEqual("pending",self.run_step("reconcile",*named)["status"])
        self.assertEqual(OLD,self.run_step("reconcile",*named,"--outcome","success","--reason","Fixture verified receipt")["archived_round_id"])
        self.assertTrue(self.run_step("reconcile",*named)["already_reconciled"])
        self.assertEqual(30,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(0,self.ledger.confirmed_round_success(fresh["round_id"]))
        self.assertEqual({"protected-job"},self.ledger.delivery_blocks(fresh,["protected-job"]))

    def issued_held_wave(self):
        self.assertNotIn("code",self.start(30))
        self.assertNotIn("code",self.run_step("confirm"))
        offered = self.run_step("subagent-dispatch")
        self.assertEqual((3,2),(offered["subagent_count"],offered["active_source_slots"]))
        self.assertEqual([1,2],[t["slot"] for t in offered["tickets"]])
        return offered

    def register_held_wave(self,offered,ids=("real-fixture-reader-1","real-fixture-reader-2"),wave=None):
        manifest = self.root/"host-bound-readers.json"
        write_json(manifest,{"wave_id":wave or offered["wave_id"],"parent_id":"host",
                            "agents":[{"slot":i,"agent_id":n} for i,n in enumerate(ids,1)]})
        return self.run_step("subagent-register","--agents-file",str(manifest))

    def test_resume_first_wave_register_two_then_its_native_readers_claim_both_original_tickets(self):
        from subagent_worker import mailbox,run_worker
        wave=self.issued_held_wave()
        original={t["ticket"]:Path(t["ticket"]).read_bytes() for t in wave["tickets"]}
        self.assertEqual(wave["tickets"],self.run_step("subagent-dispatch")["tickets"])
        for t in wave["tickets"]:
            self.assertEqual("wait",mailbox(t["ticket"],t["lease"],"identity")["status"])
        roster=self.register_held_wave(wave)
        self.assertEqual(wave["wave_id"],roster["wave_id"])
        self.assertEqual(roster,self.register_held_wave(wave))
        for t in wave["tickets"]:
            claim=mailbox(t["ticket"],t["lease"],"identity")
            identity=roster["registered_agents"][str(t["slot"])]
            self.assertEqual(("assigned",identity,t["ticket"]),
                             (claim["status"],claim["agent_id"],claim["ticket"]))
            seen=run_worker(t["ticket"],t["lease"],"read",agent_id=identity)
            self.assertIn(seen["status"],{"review","complete"})
            if seen["status"]=="review":
                self.assertEqual(t["tab_id"],seen["job"]["source_tab_id"])
        self.assertEqual(original,{t["ticket"]:Path(t["ticket"]).read_bytes() for t in wave["tickets"]})
        self.assertEqual([1,1],self.new_opens)
        self.assertEqual("handoff",self.site.marked[self.chat])
        self.assertFalse(self.site.contacts)

    def test_two_registered_lanes_reach_independent_audit_and_one_mocked_delivery(self):
        from execution_roles import ExecutionDenied
        from subagent_coordinator import occupied_jobs
        from subagent_worker import run_worker
        from test_round_workflow import DUTIES,PAY,RoundWorkflow
        wave=self.issued_held_wave()
        roster=self.register_held_wave(wave)["registered_agents"]
        s=Checkpoint(self.root).state
        # With both live lists leased and the old receipt page physically held,
        # a closed source cannot get a fourth tab for its delivery check.
        s["source_tabs"]["999"]={"released":True}
        self.assertIn("old-closed",occupied_jobs(s,[{"job":{"jobId":"old-closed"},"source_tab_id":999}]))
        for _ in range(8):
            s=Checkpoint(self.root).state
            active=s.get("subagent_wave")
            if not active:
                offered=self.run_step("subagent-dispatch")
                active={"id":offered["wave_id"],"tickets":offered["tickets"]}
            self.assertTrue(active["tickets"])
            for ticket in active["tickets"]:
                identity=roster[str(ticket["slot"])]
                read=run_worker(ticket["ticket"],ticket["lease"],"read",agent_id=identity)
                if read["status"]=="review":
                    offer=RoundWorkflow.approval(read["job"]["jobId"])
                    offer["tier"]="P1"
                    read=run_worker(ticket["ticket"],ticket["lease"],"submit",agent_id=identity,decision=offer)
                self.assertEqual("complete",read["status"])
            pumped=self.run_step("subagent-pump","--wave-id",active["id"])
            if (pumped.get("next") or "").startswith("audit-request --job-id "):
                break
        else:
            self.fail("Reduced first wave did not reach its independent audit")
        job=pumped["next"].split()[-1]
        self.assertEqual("new-source-card",job)
        self.assertFalse(self.site.contacts)
        with self.assertRaises(ExecutionDenied):
            self.run_step("delivery-preflight","--job-id",job)
        pending=self.run_step("audit-request","--job-id",job)
        audit_id=pending["audit_id"]
        read=self.run_step("audit-read","--job-id",job,"--audit-id",audit_id,role="separate")
        self.assertIn(DUTIES,read["jd"]["jd_text"])
        path=self.root/"independent-fixture-audit.json"
        write_json(path,{"jobId":job,"audit_id":audit_id,"verdict":"APPROVE","tier":"P1","reason":DUTIES+" "+PAY})
        audited=self.run_step("audit-submit","--job-id",job,"--audit-id",audit_id,"--audit-file",str(path),role="separate")
        self.run_step("audit-witness","--job-id",job,"--audit-id",audit_id,
                      "--audit-digest",audited["audit_digest"],"--audit-origin","separate")
        preflight=self.run_step("delivery-preflight","--job-id",job)
        self.assertEqual("local_checks_passed",preflight["status"])
        self.assertFalse(preflight["delivery_attempted"] or preflight["browser_checked"])
        outcome=self.run_step("deliver-reviewed","--job-id",job)
        self.assertEqual("success",outcome["status"])
        live=Checkpoint(self.root).state
        self.assertEqual(1,self.ledger.confirmed_round_success(live["round_id"]))
        self.assertEqual(29,self.ledger.confirmed_round_success(OLD))
        self.assertEqual([job],[k for _,k in self.site.contacts])  # OfflineBridge receipt, no network.
        self.assertEqual("handoff",self.site.marked[self.chat])
        self.assertEqual([1,1],self.new_opens)

    def test_isolated_ok_at_120_does_not_send_or_clear_consecutive_unknown(self):
        self.issued_held_wave()
        cp=Checkpoint(self.root)
        s=cp.state
        tid=s["tab_id"]
        source=dict(s["source_tabs"][str(tid)])
        s.update(phase="halted",stop_reason="consecutive_unknown",unknown_streak=3,subagent_wave=None)
        cp.save(refresh_views=False)
        for i in range(3):
            key=f"fixture-unknown-{i}"
            self.ledger.record(s["session_id"],{"jobId":key},"unknown","APPROVE",
                               operation_id=key,round_id=s["round_id"],account_name=ACCOUNT)
        before=Checkpoint(self.root).path.read_bytes()
        popup={"used":120,"remaining":30,"url":source["url"],"label":"好"}
        self.assertEqual(0,self.ledger.confirmed_round_success(s["round_id"]))
        known_usage=self.ledger.today_success()
        argv=("--tab-id",str(tid),"--advisory-button","好")
        with patch.object(Browser,"_owned_tab",return_value={"borrowed":False}), patch.object(
                Browser,"_observe",side_effect=[{"quota_advisory":popup},{"quota_acknowledged":True},{"user":ACCOUNT}]) as calls:
            result=self.run_step("acknowledge-quota",*argv)
        self.assertTrue(result["quota_acknowledged"])
        self.assertEqual(["inspect","dismiss","inspect"],[row.args[0] for row in calls.call_args_list])
        self.assertEqual(popup,calls.call_args_list[1].args[1]["quotaAdvisory"])
        self.assertEqual("consecutive_unknown",Checkpoint(self.root).state["stop_reason"])
        self.assertEqual(before,Checkpoint(self.root).path.read_bytes())
        self.assertFalse(self.site.contacts)
        usage=self.run_step("status")["beijing_day_usage"]
        self.assertEqual((120,30,known_usage),(usage["last_verified_platform_notice"]["used"],
                                    usage["last_verified_platform_notice"]["remaining_at_observation"],
                                    usage["locally_confirmed"]))
        self.assertEqual(3,len(self.ledger.unresolved_round_attempts(s["round_id"])))
        with patch.object(Browser,"_owned_tab",return_value={"borrowed":False}), patch.object(
                Browser,"_observe",return_value={"user":ACCOUNT}) as absent:
            self.assertEqual("no_visible_soft_advisory",self.run_step("acknowledge-quota",*argv)["reason"])
            absent.assert_called_once()
        with patch.object(Browser,"_owned_tab",return_value={"borrowed":False}), patch.object(
                Browser,"_observe",return_value={"quota_advisory":dict(popup,label="知道了")}) as different:
            self.assertEqual("button_label_does_not_match",self.run_step("acknowledge-quota",*argv)["reason"])
            different.assert_called_once()
        from browser import BrowserError
        with patch.object(Browser,"_owned_tab",return_value={"borrowed":False}), patch.object(
                Browser,"_observe",side_effect=BrowserError("daily_limit","fixture platform 150")) as hard:
            self.assertEqual("daily_limit",self.run_step("acknowledge-quota",*argv)["code"])
            hard.assert_called_once()
        self.assertEqual("daily_limit",read_json(self.root/"batch_delivery_stop.json")["code"])
        self.assertEqual(before,Checkpoint(self.root).path.read_bytes())
        self.assertFalse(self.site.contacts)

    def archived_page_fixture(self):
        wave=self.issued_held_wave()
        self.register_held_wave(wave)
        cp=Checkpoint(self.root)
        s=cp.state
        self.current_session=s["bridge_session"]
        self.current_work="fixture-current-recommendation-segment"
        s["work_id"]=self.current_work
        for lane in s["parallel"]["lanes"].values():
            if lane.get("target"):
                lane["bound_work_id"]=self.current_work
        cp.save(refresh_views=False)
        before=self.request
        self.requests=[]
        self.hidden_or_reused=None

        def bridge(driver,route,payload=None,timeout=None):
            if route=="/status":
                return before(driver,route,payload,timeout)
            command=payload["action"]
            self.requests.append((payload["session"],command,dict(payload["args"])))
            self.assertNotIn(command,{"attach_tab","mark_tab","close_tab","finish_browser_work","close_session"})
            self.assertNotEqual(self.chat,payload["args"].get("tabId"))
            result=before(driver,route,payload,timeout)
            if result["ok"] and payload["session"]==self.current_session and command in {"list_tabs","navigate"}:
                result["data"]["workId"]=self.current_work
            if command=="list_browser_tabs" and self.hidden_or_reused == "foreign":
                result["data"]["tabs"].append({"tabId":self.chat,"active":False,"url":"https://example.invalid/new-owner"})
            if command=="list_tabs" and self.hidden_or_reused == "wrong segment" and payload["session"]==self.current_session:
                result["data"]["workId"]="other-window"
            return result
        guard=patch.object(self,"request",side_effect=bridge)
        guard.start()
        self.addCleanup(guard.stop)
        manifest=self.root/"new-real-third-identity.json"
        write_json(manifest,{"wave_id":wave["wave_id"],"parent_id":"host",
                            "agents":[{"slot":3,"agent_id":"real-fixture-reader-3"}]})
        return wave,manifest

    def test_close_evidence_can_add_only_a_real_third_slot_while_both_existing_tickets_stay_live(self):
        from copy import deepcopy
        from source_lifecycle import archived_page_released,checkpoint_page_count
        from subagent_coordinator import _reader_count, occupied_jobs
        from subagent_worker import run_worker
        wave,manifest=self.archived_page_fixture()
        prior=Checkpoint(self.root).state
        original=deepcopy(prior["subagent_wave"]["tickets"])
        old=deepcopy(prior["archived_receipt_hold"])
        index=next((self.root/"archived_receipts").glob("*.json"))
        index_bytes=index.read_bytes()
        original_archive=self.original_archive.read_bytes()
        original_tickets={t["ticket"]:Path(t["ticket"]).read_bytes() for t in original}
        occupied_fixture=deepcopy(prior)
        occupied_fixture["source_tabs"]["999"]={"released":True}
        candidate=[{"source_tab_id":999,"job":{"jobId":"old-closed"}}]
        self.assertIn("old-closed",occupied_jobs(occupied_fixture,candidate))
        self.assertEqual((2,3),(_reader_count(prior),checkpoint_page_count(prior)))
        read=run_worker(original[0]["ticket"],original[0]["lease"],"read",agent_id="real-fixture-reader-1")
        self.assertIn(read["status"],{"review","complete"})
        self.requests.clear()
        # Independent fixture operator applied a real close outside the Skill.
        del self.site.tabs[self.chat]
        result=self.run_step("recheck-receipt-slot","--tab-id",str(self.chat))
        self.assertEqual((True,"pending","subagent-pump"),(result["archived_receipt_page_absent"],
                                                        result["receipt_status"],result["next"]))
        checked=Checkpoint(self.root).state
        self.assertTrue(archived_page_released(checked))
        self.assertEqual((3,2),(_reader_count(checked),checkpoint_page_count(checked)))
        self.assertEqual(old,checked["archived_receipt_hold"])
        self.assertEqual(original,checked["subagent_wave"]["tickets"])
        self.assertEqual(8,len(self.requests))
        self.assertTrue(all(command in {"list_tabs","list_browser_tabs"} for _,command,_ in self.requests))
        occupied_fixture["archived_receipt_page_release"]=checked["archived_receipt_page_release"]
        self.assertNotIn("old-closed",occupied_jobs(occupied_fixture,candidate))
        with self.assertRaisesRegex(ValueError,"分身句柄|宿主"):
            write_json(manifest,{"wave_id":wave["wave_id"],"parent_id":"host",
                                 "agents":[{"slot":3,"agent_id":"real-fixture-reader-1"}]})
            self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        write_json(manifest,{"wave_id":wave["wave_id"],"parent_id":"host",
                             "agents":[{"slot":3,"agent_id":"real-fixture-reader-3"}]})
        self.requests.clear()
        self.hidden_or_reused="foreign"
        # An ID appearing again after successful pruning is still not a vacant
        # observed slot. It may be another browser window or a reused tab ID.
        blocked=self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        self.assertEqual(("receipt_page_unverified",False),(blocked["code"],blocked["expanded"]))
        self.assertEqual(original,Checkpoint(self.root).state["subagent_wave"]["tickets"])
        self.assertFalse(any(cmd=="navigate" for _,cmd,_ in self.requests))
        self.hidden_or_reused=None
        self.requests.clear()
        import subagent_worker as worker
        with patch.object(worker,"create_ticket",side_effect=StopRequested("Fixture after committed page binding")):
            with self.assertRaises(StopRequested):
                self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        paused=Checkpoint(self.root).state
        self.assertEqual(original,paused["subagent_wave"]["tickets"])
        self.assertNotIn("3",paused["parallel"]["registered_agents"])
        self.assertEqual(3,checkpoint_page_count(paused))
        self.assertEqual(1,sum(cmd=="navigate" for _,cmd,_ in self.requests))
        grown=self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        self.assertTrue(grown["expanded"],grown)
        self.assertEqual(wave["wave_id"],grown["wave_id"])
        self.assertEqual(original,grown["tickets"][:2])
        self.assertEqual(original_tickets,{t["ticket"]:Path(t["ticket"]).read_bytes() for t in original})
        third=grown["added_ticket"]
        self.assertEqual((3,"real-fixture-reader-3"),(third["slot"],third["agent_id"]))
        self.assertNotIn(third["tab_id"],{self.chat,*(t["tab_id"] for t in original)})
        nav=[args for _,cmd,args in self.requests if cmd=="navigate"]
        self.assertEqual(1,len(nav))
        self.assertTrue(nav[0]["newTab"])
        self.assertTrue(all(t["tab_id"] in self.site.tabs for t in original))
        read=run_worker(third["ticket"],third["lease"],"read",agent_id="real-fixture-reader-3")
        self.assertIn(read["status"],{"review","complete"})
        with self.assertRaisesRegex(ValueError,"第三个"):
            self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        self.assertEqual(index_bytes,index.read_bytes())
        self.assertEqual(original_archive,self.original_archive.read_bytes())
        self.assertEqual(self.operation,self.ledger.unresolved_round_attempts(OLD)[0]["operation_id"])
        s=Checkpoint(self.root).state
        self.assertEqual({"protected-job"},self.ledger.delivery_blocks(s,["protected-job"]))
        self.assertFalse(self.site.contacts)
        self.assertEqual(0,self.ledger.confirmed_round_success(s["round_id"]))

    def test_old_tab_visible_reused_or_wrong_work_does_not_release_or_allocate(self):
        from source_lifecycle import archived_page_released, checkpoint_page_count
        wave,manifest=self.archived_page_fixture()
        with self.assertRaises(ValueError):
            self.run_step("recheck-receipt-slot","--tab-id","999")
        def check(code):
            problem=self.run_step("recheck-receipt-slot","--tab-id",str(self.chat))
            self.assertEqual(code,problem["code"])
            s=Checkpoint(self.root).state
            self.assertFalse(archived_page_released(s))
            self.assertEqual(3,checkpoint_page_count(s))
            self.assertEqual(wave["tickets"],s["subagent_wave"]["tickets"])
        check("receipt_page_unverified")
        del self.site.tabs[self.chat]
        self.hidden_or_reused="foreign"
        check("receipt_page_unverified")
        self.hidden_or_reused="wrong segment"
        check("stale_page")
        with self.assertRaises(ValueError):
            self.run_step("subagent-expand-receipt-slot","--agents-file",str(manifest))
        self.assertFalse(self.site.contacts or any(cmd=="navigate" for _,cmd,_ in self.requests))

    def test_terminal_pause_or_missing_archive_is_never_capacity_evidence(self):
        from source_lifecycle import archived_page_released
        _,manifest=self.archived_page_fixture()
        del self.site.tabs[self.chat]
        index=next((self.root/"archived_receipts").glob("*.json"))
        backing=index.read_bytes()
        index.unlink()
        with self.assertRaisesRegex(ValueError,"账号不符"):
            self.run_step("recheck-receipt-slot","--tab-id",str(self.chat))
        self.assertFalse(self.requests)
        index.write_bytes(backing)
        stop=self.root/"batch_delivery_stop.json"
        write_json(stop,{"code":"daily_limit","at":now().isoformat(),"detail":"Fixture real site stop"})
        self.assertEqual("daily_limit",self.run_step("recheck-receipt-slot","--tab-id",str(self.chat))["code"])
        self.assertFalse(archived_page_released(Checkpoint(self.root).state))
        self.assertFalse(self.requests or self.site.contacts)

    def test_another_completed_round_keeps_the_original_receipt_through_a_third_registration(self):
        """An R4-like fixed completion carries the same external chat into R5."""
        first=self.issued_held_wave()
        prior=Checkpoint(self.root).state
        hold=dict(prior["archived_receipt_hold"])
        old_index=next((self.root/"archived_receipts").glob("*.json"))
        index_bytes=old_index.read_bytes()
        old_chat=dict(self.site.tabs[self.chat])
        old_count=self.ledger.confirmed_round_success(OLD)
        closed_by_round={t["tab_id"] for t in first["tickets"]}
        current_session=prior["bridge_session"]
        second_work="second-round-native-work"
        post_work="verified-second-round-finish"
        finishes=[]
        # Drive terminal cleanup through the native finisher. The old chat is
        # visible, but it belongs solely to the first round's different session.
        request=self.request
        def bridge(driver,route,payload=None,timeout=None):
            if route=="/status" or payload["session"] != current_session:
                return request(driver,route,payload,timeout)
            method=payload["action"]
            self.assertNotIn(method,{"mark_tab","close_tab"})
            self.assertNotEqual(self.chat,payload["args"].get("tabId"))
            if method=="finish_browser_work":
                self.assertEqual({"workId":second_work},payload["args"])
                self.assertFalse(finishes)
                finishes.append(second_work)
                for tab in closed_by_round: del self.site.tabs[tab]
                return {"ok":True,"data":{"success":True,"closed":2,"closedTabIds":sorted(closed_by_round),
                        "remainingTabIds":[],"handoffTabIds":[],"failedTabs":[]}}
            result=request(driver,route,payload,timeout)
            if method=="list_tabs":
                result["data"]["workId"]=post_work if finishes else second_work
            return result

        with patch.object(self,"request",side_effect=bridge):
            cp=Checkpoint(self.root)
            # Terminal fixture with ledger receipts, no work left in flight.
            cp.state.update(phase="halted",target_met=True,stop_reason="target_reached",
                            subagent_wave=None,ended_explicitly=False,work_id=second_work)
            for location in cp.state["parallel"]["lanes"].values():
                if location.get("target"):
                    location["bound_work_id"]=second_work
            cp.save(refresh_views=False)
            for i in range(30):
                key=f"second-confirmed-{i}"
                self.ledger.record(prior["session_id"],{"jobId":key},"success","APPROVE",operation_id=key,
                   receipt={"evidence_kind":"delivery_notice"},round_id=prior["round_id"],
                   tier="P1" if i<17 else "P2",account_name=ACCOUNT)
            self.assertEqual("finished",self.run_step("end-round")["phase"])
            self.assertNotIn("code",self.start(30))
            new=Checkpoint(self.root).state
            self.assertNotEqual(prior["round_id"],new["round_id"])
            self.assertEqual(hold,new["archived_receipt_hold"])
            self.assertEqual([second_work],finishes)
            self.assertTrue(closed_by_round.isdisjoint(self.site.tabs))
            self.assertEqual(old_chat,self.site.tabs[self.chat])
            self.assertEqual("handoff",self.site.marked[self.chat])
            self.assertNotIn("code",self.run_step("confirm"))
            next_wave=self.run_step("subagent-dispatch")
            self.assertEqual([1,2],[t["slot"] for t in next_wave["tickets"]])
            self.assertEqual(next_wave["wave_id"],self.register_held_wave(next_wave)["wave_id"])

        self.assertEqual(index_bytes,old_index.read_bytes())
        self.assertEqual(old_count,self.ledger.confirmed_round_success(OLD))
        self.assertEqual(30,self.ledger.confirmed_round_success(prior["round_id"]))
        self.assertEqual(0,self.ledger.confirmed_round_success(new["round_id"]))
        self.assertEqual(self.operation,self.ledger.unresolved_round_attempts(OLD)[0]["operation_id"])
        self.assertFalse(self.site.contacts)

    def test_first_two_cannot_register_without_verified_hold_or_scope_or_actual_identities(self):
        wave=self.issued_held_wave()
        for ids,wid in [(("one",),None),(("one","two","fake-three"),None),
                        (("one","one"),None),(("one","single"),None),(("one","two"),"another-wave")]:
            with self.assertRaisesRegex(ValueError,"工单|句柄|身份|身份和|分身|wave_id"):
                self.register_held_wave(wave,ids,wid)
        cp=Checkpoint(self.root); archived=cp.state.pop("archived_receipt_hold")
        cp.save(refresh_views=False)
        with self.assertRaisesRegex(ValueError,"首次"):
            self.register_held_wave(wave)
        cp=Checkpoint(self.root); cp.state["archived_receipt_hold"]=archived
        cp.save(refresh_views=False)
        index=next((self.root/"archived_receipts").glob("*.json"))
        raw=index.read_bytes();index.unlink()
        with self.assertRaisesRegex(ValueError,"未登记"):
            self.register_held_wave(wave)
        index.write_bytes(raw)
        self.assertNotIn("registered_agents",Checkpoint(self.root).state["parallel"])
        self.register_held_wave(wave)
        self.assertFalse(self.site.contacts)

    def test_first_two_registration_refuses_changed_signed_assignment_without_replacing_it(self):
        from storage import read_json
        wave=self.issued_held_wave()
        t=wave["tickets"][0]
        p=Path(t["ticket"]); original=p.read_bytes()
        altered=read_json(p); altered["account"]="different-fixture-account"
        write_json(p,altered)
        with self.assertRaisesRegex(ValueError,"工单内容已改变"):
            self.register_held_wave(wave)
        self.assertNotIn("registered_agents",Checkpoint(self.root).state["parallel"])
        self.assertEqual(wave["tickets"],Checkpoint(self.root).state["subagent_wave"]["tickets"])
        p.write_bytes(original)
        self.register_held_wave(wave)
        self.assertFalse(self.site.contacts)

    def test_genuine_platform_stop_precedes_and_unsettled_receipt_missing_native_mark_does_not_close(self):
        write_json(self.root/"batch_delivery_stop.json",{"code":"daily_limit","at":now().isoformat(),"detail":"Fixture true limit"})
        self.assertEqual("daily_limit",self.start(30)["code"])
        (self.root/"batch_delivery_stop.json").unlink()
        self.site.marked.pop(self.chat)
        self.assertEqual("awaiting_receipts",self.start(30)["code"])
        write_json(self.root/"batch_delivery_stop.json",{"code":"daily_limit","at":now().isoformat(),
                                                          "detail":"Fixture limit after archive","incident_tab":114})
        stopped = self.start(30)
        self.assertEqual(("daily_limit",114),(stopped["code"],stopped["incident_tab"]))
        self.assertFalse(self.native_finishes or self.new_opens or self.site.contacts)

    def test_account_or_popup_on_one_old_list_prevents_any_close(self):
        original = self.site.dom
        def guarded(tid,op,args):
            if tid==114 and op=="inspect" and args.get("identityOnly"):
                return {"error":"risk_control","detail":"Actual fixture account verification"}
            return original(tid,op,args)
        self.site.dom=guarded
        self.assertEqual("risk_control",self.start(30)["code"])
        self.assertFalse(self.native_finishes or self.new_opens or self.site.contacts)

    def test_after_ack_transport_failure_resumes_without_a_second_finish(self):
        self.fail_after_receipt = True
        self.assertEqual("bridge_error",self.start(30)["code"])
        self.assertEqual(1,self.native_finishes)
        self.assertFalse(self.new_opens)
        self.assertNotIn("code",self.start(30))
        self.assertEqual(1,self.native_finishes)
        self.assertEqual([1],self.new_opens)
        self.assertFalse(self.site.contacts)

    def test_unknown_finish_is_never_replayed_or_counted(self):
        self.fail_before_receipt = True
        for _ in range(2):
            self.assertEqual("bridge_error",self.start(30)["code"])
        self.assertEqual(1,self.native_finishes)
        self.assertFalse(self.new_opens or self.site.contacts)
        self.assertEqual(29,self.ledger.confirmed_round_success(OLD))

    def test_old_unresolved_slot_counts_against_day_budget_without_a_fake_platform_stop(self):
        import round_lifecycle
        self.assertNotIn("code",self.start(30))
        fresh = Checkpoint(self.root).state
        runtime = SimpleNamespace(s=fresh,plan={"limits":{"fatal":30}},ledger=self.ledger)
        self.assertEqual("receipt_budget_reserved",round_lifecycle.archived_budget_hold(runtime)["code"])
        self.ledger.review_attempt(self.operation,"failed","Fixture verified no send")
        self.assertIsNone(round_lifecycle.archived_budget_hold(runtime))
        self.assertEqual({"protected-job"},self.ledger.delivery_blocks(fresh,["protected-job"]))
        self.assertFalse((self.root/"batch_delivery_stop.json").exists())


if __name__=="__main__":
    unittest.main()

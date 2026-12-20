"""Offline checks for page-local receipts and upgrades from inbox-checking releases."""
from contextlib import ExitStack
from datetime import datetime, timedelta
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_immediate_delivery as immediate
import test_round_workflow as serial
from browser import Browser, BrowserError
from ledger import Ledger
from source_lifecycle import retire_legacy_inbox
from storage import CHINA, Checkpoint, read_json
from workflow import Workflow


class PageReceipts(unittest.TestCase):
    def setUp(self):
        self.fx = immediate.ImmediateDelivery()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.ledger = Ledger(self.fx.root)
        # The original 2.4.5 sender required identity on the JD before it opened
        # the inbox. Supply it so an accidental reintroduction fails this test.
        original = serial.OfflineDriver.read_complete
        reader = patch.object(serial.OfflineDriver, "read_complete",
                              lambda driver, job: dict(original(driver, job), boss_name="Recruiter"))
        reader.start()
        self.addCleanup(reader.stop)
        inbox = patch.object(serial.OfflineDriver, "inspect_chat_receipt", create=True,
                             side_effect=AssertionError("unexpected receipt page visit"))
        inbox.start()
        self.addCleanup(inbox.stop)

    def begin(self, *keys):
        self.fx.begin(list(keys), goal=len(keys)+1)

    def send(self, key):
        self.fx.assess(key, category=immediate.CATEGORY)
        return self.fx.finish_immediate(key)

    def plain_reconcile(self, *options):
        with patch.object(Workflow, "browser", side_effect=AssertionError("reconcile used the browser")):
            return self.fx.step("reconcile", *options)

    def test_confirmed_receipt_is_booked_before_popup_cleanup_stop(self):
        self.begin("acknowledged", "next")
        deliver = serial.OfflineDriver.deliver
        def popup_gate(driver, job, jd):
            receipt = deliver(driver, job, jd)
            return dict(receipt, popup_cleanup_error={"code": "risk_control", "detail": "fixture challenge"})
        with patch.object(serial.OfflineDriver, "deliver", popup_gate):
            result = self.send("acknowledged")
        self.assertEqual(("risk_control", 1), (result["code"], result["round_confirmed"]))
        self.assertEqual(0, self.fx.state["unknown_streak"])
        self.assertEqual("success", self.fx.state["results"][-1]["status"])
        self.assertFalse(self.ledger.pending_round_contacts(self.fx.state["round_id"]))
        self.assertTrue(self.ledger.seen("acknowledged"))
        self.assertEqual(["acknowledged"], [key for key, _ in self.fx.contacts()])

    def test_weak_page_evidence_stays_pending_while_next_job_can_send(self):
        self.fx.site.weak_receipts.add("pending")
        self.begin("pending", "next")
        self.assertEqual("unknown", self.send("pending")["status"])
        op = self.fx.state["results"][-1]["operation_id"]
        self.assertTrue(self.ledger.seen("pending"))
        pending = self.plain_reconcile()
        self.assertFalse(pending["needs_user"])
        named = self.plain_reconcile("--job-id", "pending", "--operation-id", op)
        self.assertFalse(named["needs_user"])
        self.assertEqual("pending", named["status"])
        self.assertEqual([op], [r["operation_id"] for r in pending["pending"]])
        self.fx.step("resume")
        result = self.send("next")
        self.assertEqual(1, result["round_confirmed"])
        self.assertEqual(0, self.fx.state["unknown_streak"])
        self.assertEqual(["pending","next"], [key for key,_ in self.fx.contacts()])
        self.assertIsNone(self.ledger.get_operation(op+"/review"))

    def test_manual_reconciliation_releases_the_hold_without_page_operations(self):
        keys = ["first", "middle", "last"]
        self.fx.site.weak_receipts.update(keys)
        self.begin(*keys)
        for key in keys:
            self.send(key)
        self.assertEqual("consecutive_unknown", self.fx.state["stop_reason"])
        ops = {r["jobId"]:r["operation_id"] for r in self.plain_reconcile()["pending"]}
        for key in keys[:2]:
            self.plain_reconcile("--job-id", key, "--operation-id", ops[key],
                                 "--outcome", "success", "--reason", "User verified this send")
        self.assertEqual(1, self.fx.state["unknown_streak"])
        result = self.plain_reconcile("--job-id","first","--operation-id",ops["first"])
        self.assertTrue(result["already_reconciled"])
        self.assertEqual(2, result["round_confirmed"])
        self.assertEqual("resume", result["next"])

    def test_existing_message_receipt_recovers_to_original_report_once(self):
        self.fx.site.weak_receipts.add("prior")
        self.begin("prior", "later")
        self.send("prior")
        cp = self.fx.state
        op = cp["results"][-1]["operation_id"]
        evidence = dict(status="confirmed", evidence_kind="chat_outgoing", jobId="prior", operation_id=op,
                        account_name=cp["account_name"], message_id="old-receipt", message_status="delivered",
                        attribution="first_contact_card", card_message_id="card", clock_lead_ms=750, sent_at_ms=1234)
        # An earlier build committed the evidence but crashed before saving its projections.
        self.ledger.review_attempt(op, "success", "Prior version verified this message", receipt=evidence)
        for _ in range(2):
            result = self.plain_reconcile("--job-id", "prior", "--operation-id", op)
            self.assertTrue(result["already_reconciled"])
            self.assertEqual(1, result["round_confirmed"])
            self.assertEqual("confirmed", self.fx.state["cross_page"]["candidates"]["prior"]["status"])
            self.assertEqual(1, sum(r["delivered"] for r in self.fx.state["page"]["keyword_runs"]))
            exported = read_json(self.fx.root / "delivery_unified.json")
            self.assertEqual(1, exported["round_progress"]["confirmed"])
            self.assertEqual([], exported["round_progress"]["pending"])
            self.assertEqual("chat_outgoing", exported["delivered"][0]["receipt"]["evidence_kind"])
        self.assertEqual([("prior", self.fx.state["tab_id"])], self.fx.contacts())

    def ready_with_owned_source(self, key):
        # This generic serial fixture does not normally emit native ownership.
        # Seed the explicit task-owned binding issued by the parallel sender.
        self.fx.assess(key, category=immediate.CATEGORY)
        self.fx.step("read")
        cp=Checkpoint(self.fx.root)
        cp.state["source_tabs"][str(cp.state["tab_id"])].update(borrowed=False,created_in_round=cp.state["round_id"])
        cp.state["work_id"]="fixture-native-work"
        cp.save(refresh_views=False)

    def test_committed_uncertainty_keeps_bounded_structured_observation_without_counting(self):
        self.begin("pending","next")
        def observe(driver,job,jd):
            driver.record_delivery_event("begin_acknowledged", {"recipient_bound":False})
            for _ in range(17):
                driver.record_delivery_event("after_begin",{"surface":"portaled_greeting",
                   "signal":"unhandled_portaled_confirmation","dialogs":1,"popup_text":"private greeting"})
            return {"status":"unknown","detail":"Fixture result without delivery"}
        self.ready_with_owned_source("pending")
        with patch.object(serial.OfflineDriver,"deliver",observe):
            self.assertEqual("unknown",self.fx.step("decide")["status"])
        key=self.fx.state["results"][-1]["operation_id"]
        receipt=self.ledger.get_operation(key)["receipt"]
        self.assertEqual(["begin_acknowledged","after_begin"],[r["stage"] for r in receipt["delivery_observations"]])
        self.assertNotIn("private greeting",repr(receipt))
        self.assertEqual(0,self.ledger.confirmed_round_success(self.fx.state["round_id"]))

    def test_durable_same_attempt_bound_receipt_survives_interrupt_and_reconciles_once(self):
        self.begin("pending","next")
        source=serial.OfflineDriver.deliver
        def interrupted(driver,job,jd):
            source(driver,job,jd)
            driver.record_delivery_event("begin_acknowledged", {"recipient_bound":True})
            proof="已向BOSS发送消息"
            driver.record_delivery_event("bound_delivery_observed",{},
                  receipt={"status":"success","evidence_kind":"delivery_notice","detail":proof,"evidence":proof})
            raise KeyboardInterrupt
        self.ready_with_owned_source("pending")
        with patch.object(serial.OfflineDriver,"deliver",interrupted), self.assertRaises(KeyboardInterrupt):
            self.fx.step("decide")
        cp=Checkpoint(self.fx.root)
        op=cp.state["inflight"]["operation_id"]
        self.assertIsNone(self.ledger.get_operation(op))
        self.assertEqual(0,self.ledger.confirmed_round_success(cp.state["round_id"]))
        previous=cp.state["inflight"]["guarded_delivery_receipt"]["source_tab_id"]
        cp.state["inflight"]["guarded_delivery_receipt"]["source_tab_id"]=previous+1
        cp.save(refresh_views=False)
        self.assertIn("未核实",self.plain_reconcile("--job-id","pending","--operation-id",op)["detail"])
        self.assertIsNone(self.ledger.get_operation(op))
        cp.state["inflight"]["guarded_delivery_receipt"]["source_tab_id"]=previous
        cp.save(refresh_views=False)
        got=self.plain_reconcile("--job-id","pending","--operation-id",op)
        self.assertEqual(1,got["round_confirmed"])
        self.assertTrue(self.ledger.get_operation(op)["receipt"]["recovered_original_observation"])
        self.assertEqual(1,self.plain_reconcile("--job-id","pending","--operation-id",op)["round_confirmed"])
        self.assertEqual(["pending"],[key for key,_ in self.fx.contacts()])

    def native_delivery_fixture(self, *, modes):
        """The real Browser delivery/callback path, with only native observations stubbed."""
        def read(driver, job, jd):
            tab=Browser(tab_id=driver.tab_id,session=self.fx.state["bridge_session"],expected_url=driver.expected_url)
            tab.expected_user=driver.expected_user
            tab.record_delivery_event=driver.record_delivery_event
            state_before=self.fx.state
            tab.work_id=state_before["work_id"]
            mode=modes[job["jobId"]]
            tab.timing=dict(tab.timing,delivery_wait_seconds=1 if mode in {"failed","ambiguous"} else 0,
                            delivery_poll_seconds=0)
            panel=dict(verified=True,button="立刻沟通",contact_state="open",dialog=False,draft=False,
                       stay=False,remaining=None,used=None)
            state={"begun":False,"explicit":False}
            def action(name,arg=None):
                if name=="detail":
                    return dict(jd)
                if name=="begin":
                    state["begun"]=True
                    self.fx.site.events.append(("contact",job["jobId"],driver.tab_id))
                    return {"clicked":True,"receiptTarget":{"jobId":job["jobId"],"bossId":"fixture"}}
                if name=="inspect_delivery":
                    if not state["begun"]:
                        return panel
                    if mode=="legacy_interrupted":
                        return {**panel,"dialog":True,"stay":True,"delivery_notice":"已向BOSS发送消息",
                                "snippet":"站点通知：已向BOSS发送消息。","receipt_binding":"begin_bound_same_panel_notice"}
                    if mode in {"healthy","borrowed","changed_work","captcha","account_changed","true_limit"}:
                        failures={"captcha":"risk_control","account_changed":"account_mismatch","true_limit":"daily_limit"}
                        if mode in failures:
                            from browser import BrowserError
                            raise BrowserError(failures[mode],"Synthetic active platform or identity restriction")
                        return {**panel,"quiet_bound_delivery_page":True}
                    if mode=="begin_only":
                        return panel
                    if not state["explicit"]:
                        return {**panel,"dialog":True,"draft":True}
                    if mode=="failed":
                        return {**panel,"failure":"发送失败"}
                    if mode=="ambiguous":
                        return {**panel,"ambiguous_receipt":True}
                    return panel
                if name=="send":
                    state["explicit"]=True
                    return {"clicked":True,"explicit_send":True,"bound_submit_action":mode!="unbound"}
                if name=="stay":
                    raise KeyboardInterrupt
                raise AssertionError(name)
            native={"workId":"different-work" if mode=="changed_work" else tab.work_id,
                    "tabs":[dict(tabId=tab.tab_id,url=tab.expected_url,borrowed=(mode=="borrowed"),keep=None)]}
            with (patch.object(tab,"_verified_page",return_value={}), patch.object(tab,"_op",side_effect=action),
                  patch.object(tab,"_command",return_value=native)):
                return tab.deliver(job,jd)
        return patch.object(serial.OfflineDriver,"deliver",read)

    def test_legacy_same_panel_notice_survives_interrupt_before_cleanup(self):
        self.begin("pending","next")
        self.ready_with_owned_source("pending")
        with self.native_delivery_fixture(modes={"pending":"legacy_interrupted"}), self.assertRaises(KeyboardInterrupt):
            self.fx.step("decide")
        intent=self.fx.state["inflight"]
        op=intent["operation_id"]
        self.assertIsNone(self.ledger.get_operation(op))
        self.assertEqual("已向BOSS发送消息",intent["guarded_delivery_receipt"]["proof"])
        self.assertEqual(1,self.plain_reconcile("--job-id","pending","--operation-id",op)["round_confirmed"])
        self.assertEqual(["pending"],[key for key,_ in self.fx.contacts()])
        self.assertTrue(self.ledger.get_operation(op)["receipt"]["recovered_original_observation"])

    def test_exact_explicit_actions_are_reported_separately_and_three_unknowns_still_stop(self):
        modes={"first":"explicit","second":"begin_only","third":"explicit"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for key in modes:
                self.ready_with_owned_source(key)
                self.fx.step("decide")
        s=self.fx.state
        self.assertEqual(("consecutive_unknown",3),(s["stop_reason"],s["unknown_streak"]))
        stats=self.ledger.stats(s["session_id"],round_id=s["round_id"],include_audit=False)
        self.assertEqual((0,2),(stats["round_confirmed"],stats["round_submit_actions_without_receipt"]))
        self.assertEqual(3,len(self.ledger.unresolved_round_attempts(s["round_id"])))
        self.assertEqual(list(modes),[key for key,_ in self.fx.contacts()])
        for row in self.ledger.unresolved_round_attempts(s["round_id"]):
            self.assertEqual(row["jobId"]!="second","verified_submit_action" in row["receipt"])

    def test_explicit_click_without_binding_failure_or_ambiguity_is_not_credited(self):
        modes={"first":"unbound","second":"failed","third":"ambiguous"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for key in modes:
                self.ready_with_owned_source(key)
                self.fx.step("decide")
        s=self.fx.state
        stats=self.ledger.stats(s["session_id"],round_id=s["round_id"],include_audit=False)
        self.assertEqual((0,0),(stats["round_confirmed"],stats["round_submit_actions_without_receipt"]))
        for row in self.ledger.unresolved_round_attempts(s["round_id"]):
            self.assertFalse(row["receipt"].get("verified_submit_action"))
        self.assertEqual(2,len(self.ledger.unresolved_round_attempts(s["round_id"])))
        self.assertEqual(1,stats["session"]["failed"])

    def test_three_native_quiet_timeouts_keep_earlier_results_pending_and_reach_fourth(self):
        modes={"first":"healthy","second":"healthy","third":"healthy","fourth":"healthy"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for i,key in enumerate(modes,1):
                self.ready_with_owned_source(key)
                result=self.fx.step("decide")
                s=self.fx.state
                self.assertEqual(("unknown",i),(result["status"],s["unknown_streak"]))
                self.assertNotEqual("halted",s["phase"])
                self.assertEqual("retain_and_continue",result["receipt_follow_up"])
                self.assertEqual(0,result["round_confirmed"])
        pending=self.ledger.unresolved_round_attempts(s["round_id"])
        self.assertEqual(list(modes),[key for key,_ in self.fx.contacts()])
        self.assertEqual(4,len(pending))
        self.assertTrue(all(r["receipt"]["verified_timeout_scope"]["jobId"]==r["jobId"] for r in pending))
        for key in modes:
            self.assertTrue(self.ledger.delivery_blocks(s,(key,)))
        args=(s["session_id"],s["round_id"])
        self.assertEqual((4,4),self.ledger.receipt_streak(*args,account=s["account_name"],bridge_session=s["bridge_session"]))
        self.assertEqual((4,0),self.ledger.receipt_streak(*args,account=s["account_name"],bridge_session="other session"))
        # Every unresolved send still reserves part of capacity at the real daily
        # ceiling; unlike a platform stop this is labeled a conservative budget.
        from round_lifecycle import delivery_day_budget
        f=SimpleNamespace(s=s,ledger=self.ledger,plan={"limits":{"fatal":5}})
        self.assertIsNone(delivery_day_budget(f))
        f.plan["limits"]["fatal"]=4
        self.assertEqual("receipt_budget_reserved",delivery_day_budget(f)["code"])

    def test_three_with_unowned_or_changed_session_observations_still_pause(self):
        modes={"first":"borrowed","second":"changed_work","third":"healthy","fourth":"healthy"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for key in ("first","second","third"):
                self.ready_with_owned_source(key)
                result=self.fx.step("decide")
        self.assertEqual("consecutive_unknown",result["code"])
        self.assertEqual(3,self.fx.state["unknown_streak"])
        self.assertEqual(["first","second","third"],[key for key,_ in self.fx.contacts()])

    def test_real_limit_still_stops_after_two_normal_missing_receipts(self):
        modes={"first":"healthy","second":"healthy","third":"true_limit","fourth":"healthy"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for key in ("first","second","third"):
                self.ready_with_owned_source(key)
                result=self.fx.step("decide")
        self.assertEqual("daily_limit",result["code"])
        self.assertEqual("daily_limit",self.fx.state["serial_safety_incident"]["code"])
        self.assertEqual(["first","second","third"],[key for key,_ in self.fx.contacts()])

    def test_real_platform_verification_is_not_confused_with_missing_receipts(self):
        modes={"first":"healthy","second":"healthy","third":"captcha","fourth":"healthy"}
        self.begin(*modes)
        with self.native_delivery_fixture(modes=modes):
            for key in ("first","second","third"):
                self.ready_with_owned_source(key)
                result=self.fx.step("decide")
        self.assertEqual("risk_control",result["code"])
        self.assertEqual("risk_control",self.fx.state["serial_safety_incident"]["code"])
        self.assertEqual(["first","second","third"],[key for key,_ in self.fx.contacts()])

    def test_beijing_midnight_preserves_old_rows_and_first_new_delivery_is_one(self):
        old=datetime.fromisoformat("2026-12-20T15:59:59+00:00").astimezone(CHINA)
        new=old+timedelta(seconds=1)
        clock=[old]
        with ExitStack() as mocks:
            for base in ("storage.now","workflow.now","ledger.local_now","execution_roles.now","round_lifecycle.now"):
                mocks.enter_context(patch(base,side_effect=lambda: clock[0]))
            old_rows={}
            for i in range(150):
                key=f"fixture-old-{i}"
                old_rows[key]=self.ledger.record("old",{"jobId":key},"success","APPROVE",operation_id=key,
                                                round_id="yesterday",receipt={"evidence_kind":"delivery_notice"})
            pending=self.ledger.record("old",{"jobId":"old-unknown"},"unknown","APPROVE",operation_id="old-unknown",
                                       round_id="yesterday")
            self.assertEqual(150,self.ledger.today_success())
            clock[0]=new
            self.assertEqual(0,self.ledger.today_success())
            self.fx.begin(["first-new"],goal=1)
            self.assertEqual(0,self.fx.step("status")["beijing_day_usage"]["locally_confirmed"])
            delivered=self.send("first-new")
            self.assertEqual(1,delivered["round_confirmed"])
            current=self.fx.step("status")["beijing_day_usage"]
            self.assertEqual(("2026-12-21",1,150),(current["date"],current["locally_confirmed"],current["local_cap"]))
            self.fx.step("finish")
            # This fixture exercises the ledger boundary; the separate owned
            # lifecycle fixture tests the exact Kimi close and both inventories.
            with patch("source_lifecycle.close_verified_predecessor"):
                self.fx.begin(["same-day-next"],goal=1)
            self.assertEqual(1,self.fx.step("status")["beijing_day_usage"]["locally_confirmed"])
            self.ledger.record("manual",{"jobId":"later-known-manual"},"success","APPROVE",operation_id="verified-manual",
                               receipt={"manual":True})
            self.assertEqual(2,self.fx.step("status")["beijing_day_usage"]["locally_confirmed"])
            self.assertEqual(pending,self.ledger.get_operation("old-unknown"))
            self.assertEqual(old_rows,{k:self.ledger.get_operation(k) for k in old_rows})
            self.assertEqual(["first-new"],[key for key,_ in self.fx.contacts()])

    def test_native_click_guard_checks_beijing_day_at_dispatch_not_at_command_start(self):
        boundary=datetime.fromisoformat("2026-12-21T16:00:00+00:00").astimezone(CHINA)
        old=boundary-timedelta(seconds=1)
        flow=SimpleNamespace(s={"date":old.date().isoformat()})
        with patch("workflow.now",return_value=old):
            Workflow.before_contact_boundary(flow)
        with patch("workflow.now",return_value=boundary), self.assertRaises(BrowserError) as caught:
            Workflow.before_contact_boundary(flow)
        self.assertEqual("day_changed",caught.exception.code)

    def test_older_finished_send_resumes_without_click_or_inbox(self):
        self.fx.site.weak_receipts.add("prior")
        self.begin("prior","next")
        self.fx.assess("prior", category=immediate.CATEGORY)
        with patch.object(Workflow,"commit",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fx.finish_immediate("prior")
        cp = Checkpoint(self.fx.root)
        intent = cp.state["inflight"]
        intent["chat_finished_at"] = intent["started_at"]
        cp.save()
        result = self.fx.step("resume")
        self.assertEqual("unknown", result["status"])
        self.assertEqual(0, result["round_confirmed"])
        self.assertTrue(self.ledger.seen("prior"))
        self.assertEqual(["prior"], [key for key,_ in self.fx.contacts()])


class LegacyInboxRetirement(unittest.TestCase):
    def setUp(self):
        self.driver = Browser(tab_id=4, session="boss-submit-fixture")
        self.driver.expected_user = "account"
        self.flow = SimpleNamespace(s=dict(round_id="round", bridge_session=self.driver.session, account_name="account",
            chat_receipt_visit=dict(round="round", session=self.driver.session, attempt={"account_name":"account"},
                                    tab_id=6)), browser=lambda:self.driver, cp=Mock())
        self.tab = dict(tabId=6, borrowed=False, url="https://www.zhipin.com/web/geek/chat")
        self.visible = {6:self.tab}
        self.closed = []
        self.driver._command = self.command
        self.driver._op = Mock(return_value={"url":self.tab["url"],"user":"account"})

    def command(self, verb, args=None):
        if verb in {"list_tabs","list_browser_tabs"}:
            return {"tabs":list(self.visible.values())}
        if verb == "attach_tab":
            return self.visible[args["tabId"]]
        if verb == "close_tab":
            self.closed.append(self.visible.pop(args["tabId"])["tabId"])
            return {"closed":True}
        self.fail(verb)

    def test_only_the_old_owned_inbox_is_closed_without_navigation(self):
        self.visible[8] = dict(self.tab, tabId=8, borrowed=True)
        retire_legacy_inbox(self.flow)
        self.assertEqual([6], self.closed)
        self.assertNotIn("chat_receipt_visit", self.flow.s)
        self.assertEqual(4,self.driver.tab_id)

    def test_platform_and_account_stops_preserve_the_old_tab(self):
        self.driver._op.return_value["user"]="other"
        with self.assertRaises(BrowserError) as error:
            retire_legacy_inbox(self.flow)
        self.assertEqual("account_mismatch",error.exception.code)
        self.assertIn("chat_receipt_visit",self.flow.s)
        self.assertEqual([], self.closed)
        self.tab["url"] = "https://www.zhipin.com/web/common/security-check"
        with self.assertRaises(BrowserError) as error:
            retire_legacy_inbox(self.flow)
        self.assertEqual("risk_control", error.exception.code)
        self.assertIn("chat_receipt_visit", self.flow.s)
        self.assertEqual([], self.closed)

    def test_retained_or_already_restored_tab_is_left_alone(self):
        self.tab["keep"]="handoff"
        retire_legacy_inbox(self.flow)
        self.assertEqual([],self.closed)
        self.driver._op.assert_not_called()

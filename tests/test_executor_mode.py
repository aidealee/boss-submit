"""Executable-role fixtures use a local transport mock, never real BOSS traffic."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from browser import BrowserError
from execution_roles import ExecutionDenied
import execution_roles
from ledger import Ledger
from scripts.serial_loop import parser, validate_options
from storage import Checkpoint, RunLocked, exclusive, now, read_json, write_json
import test_rolling_subagents as rolling
from test_round_workflow import FIRST, LATER
from workflow import Workflow


class ExecutorMode(unittest.TestCase):
    setUp = rolling.RollingSubagents.setUp
    worker = rolling.RollingSubagents.worker
    review = rolling.RollingSubagents.review
    pump = rolling.RollingSubagents.pump
    state = rolling.RollingSubagents.state
    auth = {name:{"agent_id":"dot-"+name, "token":c*64}
            for name,c in zip(("executor","auditor","host"), "abc")}

    def step(self, step, *args, role="executor", proof=None):
        ns = parser().parse_args(["--step",step,*args])
        validate_options(ns)
        if role is not None:
            ns.role_proof = self.auth[role] if proof is None else proof
        with exclusive(self.root, step=step):
            return Workflow(self.root, ns).run()

    def start(self, goal=3, *, opted=True, **policy):
        plan = {"subagent_count":2, "review_criteria":"Read the example duties.",
                "cross_page_priority":{"tiers":[FIRST,LATER], "keywords":list(self.bridge.pages),
                    "include_recommendation":False,"source_strategy":"adaptive","immediate_tiers":[FIRST,LATER],**policy}}
        grants = {"scope":"coordinate_and_contact","authorization_ref":"fixture:explicit-request",
                  "daemon_url":"http://127.0.0.1:10086",
                  "expires_at":(now()+timedelta(minutes=30)).isoformat()}
        for name,value in self.auth.items():
            grants[name] = {"agent_id":value["agent_id"], "sha256":hashlib.sha256(value["token"].encode()).hexdigest()}
        self.grants = self.root / "grants.json"
        self.spec = self.root / "executor-plan.json"
        write_json(self.grants,grants)
        options = []
        if opted:
            plan["execution_owner"] = "native_executor"
            options = ["--execution-grant-file",str(self.grants)]
        write_json(self.spec,plan)
        self.step("init","--round-plan",str(self.spec),"--additional",str(goal),*options,
                  role="executor" if opted else None)
        self.step("confirm",role="executor" if opted else None)
        group = self.step("subagent-dispatch",role="executor" if opted else None)
        self.wave = group["wave_id"]
        self.group = group
        return group["tickets"]

    def register(self, ids=("fixture-child-1","fixture-child-2"), *, role="executor"):
        data = {"wave_id":self.wave,"agents":[{"slot":i+1,"agent_id":key} for i,key in enumerate(ids)]}
        path = self.root / "workers.json"
        write_json(path,data)
        return self.step("subagent-register","--agents-file",str(path),role=role)

    def first(self, goal=3, **policy):
        fast, slow = self.start(goal,**policy)
        self.register()
        self.review(fast)
        self.assertEqual("audit-request --job-id low",self.pump()["next"])
        return fast,slow

    def audit(self, key="low", tier=LATER, verdict="APPROVE"):
        request=self.step("audit-request","--job-id",key)
        job = ("--job-id",key,"--audit-id",request["audit_id"])
        independent = self.step("audit-read",*job,role="auditor")
        self.assertEqual(key,independent["jd"]["jobId"])
        self.assertNotIn("decision",independent)
        decision = self.root / "audit-input.json"
        write_json(decision,dict(jobId=key,audit_id=request["audit_id"],tier=tier,verdict=verdict,
                                 reason="Fixture matched independent analysis of the full duties."))
        args = (*job,"--audit-file",str(decision))
        result=self.step("audit-submit",*args,role="auditor")
        self.assertEqual(verdict,result["state"])
        return args

    def test_independent_native_dispatch_contact_unknown_and_no_repeat(self):
        _,slow=self.first(goal=1)
        self.bridge.unconfirmed.add("low")
        with self.assertRaisesRegex(ExecutionDenied,"缺少.*独审"):
            self.step("deliver-reviewed","--job-id","low")
        self.assertFalse(self.bridge.contacts)
        args=self.audit()
        self.assertEqual("APPROVE",self.step("audit-submit",*args,role="auditor")["state"])
        result=self.step("deliver-reviewed","--job-id","low")
        self.assertEqual(("unknown","hold_for_original_proof","subagent-pump"),
                         (result["status"],result["receipt_follow_up"],result["next"]))
        ns=parser().parse_args(["--step","executor-next"])
        ns.role_proof=self.auth["executor"]
        hint=Workflow(self.root,ns).run()  # Public executor-next intentionally takes no writer lock.
        self.assertEqual(("receipt_only","remaining_slots_held",None,"subagent-pump",self.wave),
                         (hint["mode"],hint["reason"],hint["next"],hint["noncontact_next"],hint["wave_id"]))
        self.assertEqual(0,self.step("status",role=None)["round_confirmed"])
        self.assertEqual(["low"],[key for _,key in self.bridge.contacts])
        records=Ledger(self.root).pending_round_contacts(self.state["round_id"])
        self.assertEqual(["low"],[row["jobId"] for row in records])
        try:
            self.step("deliver-reviewed","--job-id","low")
        except (ValueError,BrowserError):
            pass
        self.assertEqual(["low"],[key for _,key in self.bridge.contacts])
        self.assertIn(slow,self.state.get("subagent_wave",{}).get("tickets",[]))

    def test_wrong_role_and_reader_lease_cannot_send_or_coordinate(self):
        fast,slow=self.start()
        for identity in ("dot-executor","dot-auditor","dot-host"):
            with self.assertRaises(ExecutionDenied):
                self.register((identity,"fixture-child-2"))
        self.register()
        self.review(fast)
        self.pump()
        for role in (None,"auditor","host"):
            with self.assertRaises(ExecutionDenied):
                self.step("deliver-reviewed","--job-id","low",role=role)
        with self.assertRaises(ExecutionDenied):
            self.step("deliver-reviewed","--job-id","low",proof={"agent_id":"dot-executor","token":"d"*64})
        with self.assertRaises(ExecutionDenied):
            self.step("deliver-reviewed","--job-id","low",proof={"agent_id":"dot-executor","token":slow["lease"].ljust(64,"a")})
        with self.assertRaises(ExecutionDenied):
            self.step("deliver-reviewed","--job-id","low","--daemon-url","http://127.0.0.1:10087")
        for step in ("decide","write-decision","read","parallel-discover"):
            with self.assertRaises(ExecutionDenied):
                self.step(step)
        args=self.audit()
        with self.assertRaises(ExecutionDenied):
            self.step("audit-submit",*args,role="executor")
        self.assertFalse(self.bridge.contacts)

    def test_existing_round_and_wrong_policy_cannot_be_migrated(self):
        self.start(opted=False)
        original=Checkpoint(self.root).path.read_bytes()
        plan=read_json(self.spec)
        plan["execution_owner"]="native_executor"
        write_json(self.spec,plan)
        for options in ([],["--new-round"]):
            with self.assertRaises(ExecutionDenied):
                self.step("init","--round-plan",str(self.spec),"--additional","3",
                          "--execution-grant-file",str(self.grants),*options)
        self.assertEqual(original,Checkpoint(self.root).path.read_bytes())
        self.assertFalse(self.bridge.contacts)
        self.assertIn("subagent_wave",self.state)

    def test_stale_audit_and_disagreement_prevent_contact(self):
        self.first()
        args=self.audit(tier=FIRST)  # Finder had chosen LATER.
        result=self.step("deliver-reviewed","--job-id","low")
        self.assertEqual("independent_audit_hold",result["code_detail"])
        self.assertFalse(self.bridge.contacts)
        with self.assertRaises((ValueError,BrowserError)):
            self.step("audit-submit",*args,role="auditor")

    def test_evidence_change_requires_new_independent_receipt(self):
        self.first()
        args = self.audit()
        state=Checkpoint(self.root)
        state.state["cross_page"]["candidates"]["low"]["jd"]["jd_text"]+=" New requirement."
        state.save(refresh_views=False)
        with self.assertRaisesRegex(ExecutionDenied,"缺少.*独审"):
            self.step("deliver-reviewed","--job-id","low")
        with self.assertRaises(ExecutionDenied):
            self.step("audit-submit",*args,role="auditor")
        self.assertFalse(self.bridge.contacts)

    def test_expiry_and_revoke_leave_reader_and_sender_unable_to_act(self):
        _,slow=self.first()
        self.audit()
        for mode in ("expiry","revoked"):
            cp=Checkpoint(self.root)
            if mode=="expiry":
                cp.state["execution_grant"]["expires_at"]=(now()-timedelta(seconds=1)).isoformat()
                cp.save(refresh_views=False)
            else:
                self.step("executor-revoke",role="host")
            with self.assertRaises(ExecutionDenied) as permission:
                self.step("deliver-reviewed","--job-id","low")
            self.assertEqual("execution_role_expired" if mode=="expiry" else "execution_role_revoked",permission.exception.code)
            with self.assertRaises(ExecutionDenied):
                self.worker(slow,"read")
            self.assertEqual(0,self.step("status",role=None)["round_confirmed"])
        self.assertFalse(self.bridge.contacts)

    def test_platform_stop_after_independent_receipt_is_not_bypassed(self):
        _,slow=self.first()
        self.audit()
        self.bridge.failures["high"]="risk_control"
        self.assertEqual("incident",self.worker(slow,"read")["status"])
        result=self.step("deliver-reviewed","--job-id","low")
        self.assertEqual("platform_stop",result.get("draining"))
        self.assertEqual("risk_control",self.pump("--drain")["code"])
        self.assertFalse(self.bridge.contacts)

    def test_concurrent_same_executor_only_one_send_and_lock_holds(self):
        self.first()
        self.audit()
        def try_send():
            try:
                return self.step("deliver-reviewed","--job-id","low").get("status")
            except (ValueError, BrowserError, RunLocked):
                return "held"
        with exclusive(self.root,step="held"):
            self.assertEqual("held",try_send())
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda _:try_send(),range(2)))
        self.assertIn("success",results)
        self.assertEqual(["low"],[key for _,key in self.bridge.contacts])
        self.assertEqual(1,self.step("status",role=None)["round_confirmed"])

    def test_delegated_scheduler_respects_quota_before_any_independent_send(self):
        fast,slow=self.start(goal=3,confirmed_share={"tiers":[FIRST],"gt_percent":50})
        self.register()
        self.review(fast)
        self.assertNotIn("deliver-reviewed",self.pump()["next"])
        self.assertFalse(self.bridge.contacts)
        self.review(slow)
        self.assertEqual("audit-request --job-id high",self.pump()["next"])
        self.audit("high",FIRST)
        self.assertEqual("success",self.step("deliver-reviewed","--job-id","high")["status"])
        self.assertEqual(["high"],[key for _,key in self.bridge.contacts])

    def test_expiry_immediately_before_browser_mutation_clears_no_receipt(self):
        self.first()
        self.audit()
        expiry=read_json(self.grants)["expires_at"]
        from datetime import datetime
        later=datetime.fromisoformat(expiry)+timedelta(seconds=1)
        operation=execution_roles.before_mutation
        def late(flow):
            with patch.object(execution_roles,"now",return_value=later):
                return operation(flow)
        from storage import StopRequested
        with patch.object(execution_roles,"before_mutation",side_effect=late), self.assertRaises(StopRequested):
            self.step("deliver-reviewed","--job-id","low")
        self.assertFalse(self.bridge.contacts)
        self.assertIsNone(self.state.get("inflight"))

    def test_installed_style_entry_checks_roles_from_private_stdin(self):
        self.first()
        grant=self.step("audit-request","--job-id","low")
        root=Path(__file__).resolve().parents[1]
        args=[sys.executable,"-B",str(root/"scripts/serial_loop.py"),"--work-dir",str(self.root),"--role-stdin",
              "--step","audit-read","--job-id","low","--audit-id",grant["audit_id"]]
        def call(role):
            proc=subprocess.run(args,input=json.dumps(self.auth[role]),encoding="utf-8",capture_output=True,check=False)
            return json.loads(proc.stdout)
        self.assertEqual("low",call("auditor")["data"]["jobId"])
        outputs=call("host")
        self.assertEqual("execution_role_denied",outputs["error"]["code"])
        self.assertNotIn(self.auth["host"]["token"],json.dumps(outputs))

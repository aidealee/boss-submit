"""Exact native same-round receipt reuse must only retire the repeated read lease."""
from copy import deepcopy
from pathlib import Path
from datetime import timedelta
import unittest
from unittest.mock import patch

from ledger import Ledger
from parallel_lanes import (ConfirmedReaderContact, PriorReaderEvidence, prepare_reader_work,
                            terminal_observation)
from scripts.serial_loop import parser, validate_options
from storage import Checkpoint, exclusive, now, read_json, write_json
import test_recorded_recommendation_echo as fixture
from workflow import Workflow


class ConfirmedReaderContactEcho(unittest.TestCase):
    setUp = fixture.RecordedRecommendationEcho.setUp
    step = fixture.RecordedRecommendationEcho.step
    state = fixture.RecordedRecommendationEcho.state
    start = fixture.RecordedRecommendationEcho.start
    register = fixture.RecordedRecommendationEcho.register
    review = fixture.RecordedRecommendationEcho.review
    worker = fixture.RecordedRecommendationEcho.worker
    cycle = fixture.RecordedRecommendationEcho.cycle
    seed_signed_heads = fixture.RecordedRecommendationEcho.seed_signed_heads

    def pump(self, *extra):
        args = parser().parse_args(["--step","subagent-pump","--work-dir",str(self.root),
                                    "--actor-id","executor-fixture","--wave-id",self.wave,*extra])
        validate_options(args)
        with exclusive(self.root, step=args.step):
            return Workflow(self.root,args).run()

    def ready(self):
        tickets, cards = self.seed_signed_heads()
        cp = Checkpoint(self.root)
        state = cp.state
        job = cards[0]
        state["jd_reviews"].pop(job["jobId"])
        state["cross_page"]["unread"].pop(job["jobId"])
        self.receipt(state, job, "confirmed-contact-fixture",
                     original_tab=cards[1]["source_tab_id"], original_url=cards[1]["source_url"])
        cp.save(refresh_views=False)
        return tickets, job, read_json(Path(tickets[0]["ticket"]))["lane"]

    def receipt(self, s, job, op, *, original_tab=None, original_url=None, status="success",
                decision="APPROVE", attempted_at=None, session=None, payload_job=None, **extra):
        persisted = deepcopy(job)
        persisted.update(source_tab_id=original_tab or job["source_tab_id"],source_url=original_url or job["source_url"])
        persisted.update(payload_job or {})
        row = dict(account_name=s["account_name"],round_id=s["round_id"],source_date=s["date"],
                   receipt={"evidence_kind":"delivery_notice"})
        row.update(extra)
        Ledger(self.root).record(session or s["session_id"],persisted,status,decision,
                                 detail="Synthetic fixture acknowledgment only.",attempted_at=attempted_at,
                                 operation_id=op,**row)
        s["results"]=[dict(jobId=job["jobId"],operation_id=op,status=status,decision=decision)]
        s["cross_page"]["candidates"][job["jobId"]]=dict(status="confirmed",operation_id=op)

    def test_previous_signed_head_is_retired_without_navigation_and_only_its_slot_advances(self):
        tickets, job, lane = self.ready()
        s = self.state
        base = (Path(tickets[0]["ticket"]).read_bytes(),Path(tickets[1]["ticket"]).read_bytes())
        original_contacts = Ledger(self.root,readonly=True).confirmed_round_receipts(s["round_id"])
        checkpoint_results = deepcopy(s["results"])
        original_audit = deepcopy(s["execution_audits"])
        self.assertIsNone(terminal_observation(lane,s))  # 2.5.12's local path
        self.assertIsNone(terminal_observation(lane,s,prior=PriorReaderEvidence(self.root,s)))
        fresh = deepcopy(lane)
        self.assertTrue(prepare_reader_work(fresh,s,{},confirmed=ConfirmedReaderContact(self.root,s)))
        self.assertEqual("new-left",fresh["pending"][0]["jobId"])
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("must not open old JD")):
            result = self.worker(tickets[0],"read")
            self.assertEqual(("complete","terminal_echo",job["jobId"]),
                             (result["status"],result["observation"],result["jobId"]))
        done = self.pump()
        self.assertEqual(["terminal_echo"],[item["observation"] for item in done["results"]])
        resumed = self.state
        new, peer = resumed["subagent_wave"]["tickets"]
        self.assertEqual("new-left",new["claim_card"]["jobId"])
        self.assertEqual(peer,tickets[1])
        self.assertEqual(base,tuple(Path(t["ticket"]).read_bytes() for t in tickets))
        self.assertEqual(original_contacts,Ledger(self.root,readonly=True).confirmed_round_receipts(s["round_id"]))
        self.assertEqual(checkpoint_results,resumed["results"])
        self.assertEqual(original_audit,resumed["execution_audits"])
        self.assertFalse(self.bridge.contacts)

    def test_other_evidence_is_not_native_confirmation_of_this_job(self):
        _, job, lane = self.ready()
        base = self.state
        for n, change in enumerate((
                dict(account_name="another-account"),dict(round_id="old-round"),
                dict(session="old-session"),dict(source_date="2001-01-01"),
                dict(attempted_at=(now()-timedelta(days=1)).isoformat()),
                dict(receipt={"evidence_kind":"delivery_notice","manual":True}),
                dict(receipt={"evidence_kind":"contact_transition"}),
                dict(receipt={"evidence_kind":"bound_explicit_send"}),
                dict(receipt={"evidence_kind":"delivery_notice"},legacy_source=True),
                dict(receipt={"evidence_kind":"delivery_notice"},receipt_review=True),
                dict(payload_job={"jobId":"distinct-similar-role"}),dict(status="failed"),
                dict(payload_job={"company":"Different employer"}),dict(decision="REJECT"))):
            with self.subTest(change=change):
                s=deepcopy(base)
                self.receipt(s,job,"other-op-"+str(n),**change)
                self.assertFalse(ConfirmedReaderContact(self.root,s).matches(lane,job))

    def test_current_unresolved_duplicate_or_scope_drift_still_cannot_become_echo(self):
        _, job, lane = self.ready()
        s = self.state
        key = job["jobId"]
        for current in (dict(lane, account_name="other account"),
                        dict(lane,target=dict(lane["target"],borrowed=True)),
                        dict(lane,target=dict(lane["target"],released=True)),
                        dict(lane, pending=[dict(job,company="Different employer")] + lane["pending"][1:])):
            self.assertIsNone(terminal_observation(current,s,confirmed=ConfirmedReaderContact(self.root,s)))
        self.assertFalse(ConfirmedReaderContact(self.root,s).matches(lane,dict(job,jobId="similar-but-distinct")))
        for field in ("force_full_ids","scan_ahead","refresh_stale_window","archived_job_detail"):
            current = dict(lane, **{field: True})
            self.assertIsNone(terminal_observation(current,s,confirmed=ConfirmedReaderContact(self.root,s)))
        for field, value in (("pending_revision",{"test":True}),("stop_reason","comm_limit"),
                             ("date",(now()-timedelta(days=1)).date().isoformat())):
            current = dict(s, **{field:value})
            self.assertFalse(ConfirmedReaderContact(self.root,current).matches(lane,job))
        changed = deepcopy(s)
        changed["cross_page"]["candidates"][key]["operation_id"]="not-the-original"
        self.assertFalse(ConfirmedReaderContact(self.root,changed).matches(lane,job))
        Ledger(self.root).record(s["session_id"],job,"unknown","APPROVE",
                                 account_name=s["account_name"],round_id=s["round_id"],
                                 operation_id="independent-unresolved-fixture")
        self.assertFalse(ConfirmedReaderContact(self.root,s).matches(lane,job))
        self.assertEqual(1,len(Ledger(self.root,readonly=True).unresolved_attempts(job_id=key)))

    def test_merge_revalidates_and_restores_exact_card_if_conflict_arrives(self):
        tickets, job, _ = self.ready()
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("local echo only")):
            self.assertEqual("terminal_echo",self.worker(tickets[0],"read")["observation"])
        cp=Checkpoint(self.root)
        cp.state["cross_page"]["conflicts"][job["jobId"]]={"test":"a genuine conflict was recorded"}
        cp.save(refresh_views=False)
        original=deepcopy(cp.state["results"])
        out=self.pump("--drain")
        self.assertEqual("terminal_echo",out["results"][0]["observation"])
        self.assertEqual(job,self.state["parallel"]["lanes"][tickets[0]["keyword"]]["pending"][0])
        self.assertEqual(original,self.state["results"])
        self.assertFalse(self.bridge.contacts)

    def test_native_risk_stop_has_priority_even_over_exact_confirmed_record(self):
        tickets,_,_=self.ready()
        write_json(self.root/"batch_delivery_stop.json",{"code":"risk_control","detail":"Fixture visible verification."})
        with patch("subagent_worker.advance_lane",side_effect=AssertionError("no page through site protection")):
            answer=self.worker(tickets[0],"read")
        self.assertNotEqual("terminal_echo",answer.get("observation"))
        self.assertFalse(self.bridge.contacts)


if __name__ == "__main__":
    unittest.main()

"""Offline native dispatch, page leases, semantic review and receipt-gated join."""
import threading
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import test_parallel_discovery as fixture
import test_round_workflow as serial_fixture
from ledger import Ledger
from round_plan import validate_round_plan
from storage import write_json
from subagent_worker import run_worker
from test_round_workflow import FIRST, LATER


class NativeSubagents(unittest.TestCase):
    setUp = fixture.ParallelDiscovery.setUp
    step = fixture.ParallelDiscovery.step
    state = fixture.ParallelDiscovery.state

    def start(self, n=2, strategy="fixed"):
        plan = {"subagent_count": n, "review_criteria": "Read the example duties.",
                "cross_page_priority": {"tiers": [FIRST, LATER], "keywords": list(self.bridge.pages),
                                        "include_recommendation": False, "source_strategy": strategy}}
        path = self.root / "criteria.json"
        write_json(path, plan)
        self.step("init", "--round-plan", str(path), "--additional", "1")
        result = self.step("confirm")
        self.assertEqual("subagent-dispatch", result["next"])

    def worker(self, ticket, step, **kwargs):
        agent = kwargs.pop("agent", f"fixture-child-{ticket['slot']}")
        return run_worker(ticket["ticket"], ticket["lease"], step, agent_id=agent, **kwargs)

    def review(self, ticket):
        result = self.worker(ticket, "read")
        if result["status"] == "review":
            job = result["job"]
            self.assertEqual(job["source_tab_id"], ticket["tab_id"])
            self.assertEqual(result["review_criteria"], "Read the example duties.")
            proposal = serial_fixture.RoundWorkflow.approval(job["jobId"])
            proposal["tier"] = FIRST if job["jobId"] == "high" else LATER
            result = self.worker(ticket, "submit", decision=proposal)
        return {"slot": ticket["slot"], "agent_id": f"fixture-child-{ticket['slot']}", "receipt": result["receipt"]}

    def join(self, batch, rows):
        path = self.root / "host-results.json"
        write_json(path, {"wave_id": batch["wave_id"], "parent_id": "fixture-parent", "agents": rows})
        return self.step("subagent-join", "--agents-file", str(path))

    def discover_all(self):
        for _ in range(12):
            if self.state["phase"] != "parallel_discovery":
                self.assertNotEqual("judgment", self.state["phase"], "Parent received a child's JD for manual review")
                return
            batch = self.step("subagent-dispatch")
            rows = [self.review(ticket) for ticket in batch["tickets"]]
            self.join(batch, rows)
        self.fail("The bounded fixture sources did not reach the unified delivery queue")

    def test_missing_search_account_holds_only_that_source_before_native_dispatch(self):
        self.bridge.pages["replacement"] = ["other"]
        self.start(strategy="adaptive")
        dom = self.bridge.dom
        missing_tab = set()

        def missing_on_one_source(tid, op, args):
            page = dom(tid, op, args)
            if op == "inspect" and "query=beta" in self.bridge.tabs[tid]["url"]:
                page["user"] = ""
                missing_tab.add(tid)
            return page

        with patch.object(self.bridge, "dom", side_effect=missing_on_one_source):
            pending = self.step("subagent-dispatch")
            self.assertNotIn("tickets", pending)
            self.assertEqual("account_unverified", self.state["parallel"]["lanes"]["beta"]["code"])
            self.assertNotIn("safety_source", self.state["parallel"])
            self.assertEqual(missing_tab, set(self.bridge.closed))
            batch = self.step("subagent-dispatch")
        self.assertEqual({"alpha", "replacement"}, {ticket["keyword"] for ticket in batch["tickets"]})
        self.assertFalse(self.bridge.contacts)

    def test_cleanup_of_unbound_page_stops_on_different_account_witness(self):
        self.start(strategy="adaptive")
        dom = self.bridge.dom

        def changed_witness(tid, op, args):
            page = dom(tid, op, args)
            url = self.bridge.tabs[tid]["url"]
            if op == "inspect" and "query=beta" in url:
                page["user"] = ""
            if op == "inspect" and "query=alpha" in url and args.get("identityOnly"):
                page["user"] = "Other fixture account"
            return page

        with patch.object(self.bridge, "dom", side_effect=changed_witness):
            result = self.step("subagent-dispatch")
        self.assertEqual("account_mismatch", result["code"])
        self.assertEqual("alpha", self.state["parallel"]["safety_source"])
        self.assertFalse(self.bridge.closed)
        self.assertFalse(self.bridge.contacts)

    def test_later_wave_reuses_completed_review_only_after_matching_the_live_card(self):
        self.bridge.pages = {"alpha": ["shared", "low"], "beta": ["high", "shared"]}
        self.start()
        self.discover_all()
        self.assertEqual(1, sum(key == "shared" for _, key in self.bridge.details))
        self.assertEqual({"shared", "low", "high"}, set(self.state["cross_page"]["candidates"]))
        self.assertFalse(self.bridge.contacts)

    def conflicting_wave(self, keyword, change):
        self.bridge.pages = {"alpha": ["shared"], "beta": ["shared"]}
        self.start()
        wave = self.step("subagent-dispatch")
        tab = next(t["tab_id"] for t in wave["tickets"] if t["keyword"] == keyword)
        dom = self.bridge.dom
        def observation(tid, op, args):
            result = dom(tid, op, args)
            return change(result) if tid == tab and op == "detail" else result
        with patch.object(self.bridge, "dom", side_effect=observation):
            self.join(wave, [self.review(t) for t in wave["tickets"]])
        plan = self.state["cross_page"]
        self.assertEqual({"alpha", "beta"}, {s["keyword"] for s in plan["conflicts"]["shared"]})
        self.assertNotIn("shared", plan["candidates"])
        self.assertFalse(self.bridge.contacts)

    def test_identity_failure_before_competing_approval_blocks_both_sources(self):
        self.conflicting_wave("alpha", lambda _: {"error": "job_identity_unverified", "detail": "ambiguous identity"})

    def test_identity_failure_after_competing_approval_blocks_both_sources(self):
        self.conflicting_wave("beta", lambda _: {"error": "job_identity_unverified", "detail": "ambiguous identity"})

    def test_disagreeing_full_review_fields_for_one_id_require_rechecking_both_sources(self):
        self.conflicting_wave("beta", lambda jd: dict(jd, degree="Another requirement"))

    def test_real_worker_entry_overlaps_page_reads_and_joins_without_parent_review(self):
        self.start()
        batch = self.step("subagent-dispatch")
        tickets = batch["tickets"]
        self.assertEqual(2, len({t["tab_id"] for t in tickets}))
        before = self.state
        self.bridge.barrier = threading.Barrier(2)
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(self.review, tickets))
        self.bridge.barrier = None
        self.assertEqual(set(t["tab_id"] for t in tickets), self.bridge.participants)
        self.assertEqual(before, self.state, "Isolated workers must not write the shared checkpoint")
        self.assertEqual([], self.bridge.contacts)
        self.join(batch, list(reversed(rows)))
        self.discover_all()
        self.assertCountEqual(["low", "high", "shared"], self.state["jd_reviews"])
        self.assertTrue(all(r.get("agent_id") and r.get("wave_id") for r in self.state["jd_reviews"].values()))
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual("target_reached", self.state["stop_reason"])
        self.assertEqual(["high"], [job for _, job in self.bridge.contacts])
        self.assertEqual(1, Ledger(self.root).cumulative_success())

    def test_persisted_wave_rejects_bad_lease_wrong_job_and_premature_parent_send(self):
        self.start()
        batch = self.step("subagent-dispatch")
        a, b = batch["tickets"]
        resumed = self.step("resume")
        self.assertEqual(batch["wave_id"], resumed["wave_id"])
        self.assertEqual(batch["tickets"], resumed["tickets"])
        for forbidden in ["decide", "parallel-discover", "finish"]:
            with self.subTest(step=forbidden), self.assertRaises(ValueError):
                self.step(forbidden)
        with self.assertRaises(ValueError):
            run_worker(a["ticket"], b["lease"], "read")
        self.assertEqual([], self.bridge.details)
        job = self.worker(a, "read")["job"]
        original_reads = len(self.bridge.details)
        self.assertEqual(job, self.worker(a, "read")["job"])
        self.assertEqual(original_reads, len(self.bridge.details))
        with self.assertRaises(ValueError):
            self.worker(a, "submit", decision=serial_fixture.RoundWorkflow.approval("wrong-fixture-job"))
        with self.assertRaises(ValueError):
            self.worker(a, "submit", agent="other-agent", decision=serial_fixture.RoundWorkflow.approval(job["jobId"]))
        self.assertEqual([], self.bridge.contacts)

    def test_join_rejects_incomplete_swapped_duplicate_and_parent_host_handles(self):
        self.start()
        batch = self.step("subagent-dispatch")
        rows = [self.review(t) for t in batch["tickets"]]
        invalid = [rows[:1]]
        for field, value in (("agent_id", rows[1]["agent_id"]), ("agent_id", "fixture-parent"),
                             ("receipt", rows[1]["receipt"])):
            wrong = deepcopy(rows)
            wrong[0][field] = value
            invalid.append(wrong)
        swapped = deepcopy(rows)
        swapped[1]["agent_id"], swapped[0]["agent_id"] = swapped[0]["agent_id"], swapped[1]["agent_id"]
        invalid.append(swapped)
        for wrong in invalid:
            with self.subTest(rows=wrong), self.assertRaises(ValueError):
                self.join(batch, wrong)
            self.assertEqual(batch["wave_id"], self.state["subagent_wave"]["id"])
            self.assertFalse(self.state.get("jd_reviews"))
        self.join(batch, rows)
        next_wave = self.step("subagent-dispatch")
        self.assertEqual(rows[0]["agent_id"], next_wave["tickets"][0]["agent_id"])
        with self.assertRaises(ValueError):
            self.worker(next_wave["tickets"][0], "read", agent=rows[1]["agent_id"])
        with self.assertRaises(ValueError):
            self.worker(batch["tickets"][0], "read")
        self.assertEqual([], self.bridge.contacts)

    def test_revoke_discards_unjoined_approval_and_issues_fresh_leases(self):
        self.start()
        old = self.step("subagent-dispatch")
        first = old["tickets"][0]
        self.review(first)
        self.step("subagent-cancel", "--reason", "Synthetic host interruption")
        self.assertFalse(self.state.get("jd_reviews"))
        with self.assertRaises(ValueError):
            self.worker(first, "read")
        new = self.step("subagent-dispatch")
        self.assertNotEqual(old["wave_id"], new["wave_id"])
        self.assertEqual(first["keyword"], new["tickets"][0]["keyword"])
        self.assertNotEqual(first["lease"], new["tickets"][0]["lease"])
        self.assertEqual([], self.bridge.contacts)

    def test_one_explicit_child_still_owns_review_and_unconfirmed_receipt_is_not_retried(self):
        self.bridge.pages = {"alpha": ["high"]}
        self.bridge.unconfirmed.add("high")
        self.start(n=1)
        self.discover_all()
        self.assertEqual("fixture-child-1", self.state["jd_reviews"]["high"]["agent_id"])
        self.step("read")
        self.step("decide")
        self.step("resume")
        self.assertEqual(0, Ledger(self.root).cumulative_success())
        self.assertEqual(["high"], [job for _, job in self.bridge.contacts])
        self.assertNotEqual(0, self.step("status")["remaining"])

    def test_single_command_pins_the_ranked_job_and_revalidates_changed_duties(self):
        self.start()
        self.discover_all()
        with self.assertRaisesRegex(ValueError, "岗位 ID"):
            self.step("deliver-reviewed", "--job-id", "low")
        original = self.bridge.dom

        def edited(tid, op, args):
            page = original(tid, op, args)
            if op == "detail":
                page.update(jd_text="Changed responsibilities.", full_text="Changed responsibilities.")
            return page

        with patch.object(self.bridge, "dom", side_effect=edited):
            result = self.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual("changed_jd", result["code_detail"])
        self.assertEqual([], self.bridge.contacts)

    def test_single_command_rechecks_history_before_opening_a_detail(self):
        self.start()
        self.discover_all()
        before = list(self.bridge.details)
        Ledger(self.root).record("other-session", {"jobId": "high"}, "unknown", detail="Pending receipt")
        result = self.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual("duplicate", result["status"])
        self.assertEqual(before, self.bridge.details)
        self.assertEqual([], self.bridge.contacts)

    def test_single_command_unknown_receipt_blocks_resend_and_lower_tier(self):
        self.start()
        self.discover_all()
        self.bridge.unconfirmed.add("high")
        result = self.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual("unknown", result["status"])
        self.step("resume")
        self.assertEqual("reconcile", self.step("status")["next"])
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.assertEqual(0, Ledger(self.root).cumulative_success())

    def test_n_independent_sources_required_at_start(self):
        self.bridge.pages = {"alpha": ["high"]}
        self.start(n=2, strategy="adaptive")
        result = self.step("subagent-dispatch")
        self.assertEqual(2, result["required_sources"])
        self.assertEqual(1, result["available_sources"])
        self.assertFalse(self.state.get("subagent_wave"))
        with self.assertRaises(ValueError):
            validate_round_plan({"subagent_count": 2, "parallel_pages": 3})
        for invalid in (None, True, 0, 1.5, "2"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_round_plan({"subagent_count": invalid})
        self.assertNotIn("subagent_count", validate_round_plan({"parallel_pages": 2}))

    def test_same_id_conflicting_employers_from_two_children_never_becomes_sendable(self):
        self.bridge.pages = {"alpha": ["shared"], "beta": ["shared"]}
        self.bridge.employers["beta", "shared"] = "Second fixture organization"
        self.start()
        self.discover_all()
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertEqual("incomplete", self.state["jd_reviews"]["shared"]["status"])
        self.assertEqual({"alpha", "beta"}, {row["keyword"] for row in self.state["cross_page"]["conflicts"]["shared"]})
        self.assertEqual([], self.bridge.contacts)

    def test_one_incident_stops_other_process_before_it_reads_and_blocks_early_delivery(self):
        self.start()
        batch = self.step("subagent-dispatch")
        first, second = batch["tickets"]
        key = self.bridge.pages[first["keyword"]][0]
        self.bridge.failures[key] = "risk_control"
        result = self.worker(first, "read")
        self.assertEqual("incident", result["status"])
        self.assertEqual("risk_control", result["code"])
        result2 = self.worker(second, "read")
        self.assertEqual("stopped", result2["observation"])
        self.assertNotIn(second["tab_id"], [tid for tid, _ in self.bridge.details])
        rows = [{"slot": t["slot"], "agent_id": f"fixture-child-{t['slot']}", "receipt": out["receipt"]}
                for t, out in [(first, result), (second, result2)]]
        stopped = self.join(batch, rows)
        self.assertEqual("risk_control", stopped["code"])
        self.assertEqual("halted", self.state["phase"])
        self.assertFalse(self.state.get("subagent_wave"))
        self.assertNotEqual("decide", stopped["next"])
        self.assertEqual([], self.bridge.contacts)

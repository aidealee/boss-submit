"""Exercise the normal workflow against an offline, tab-targeted WebBridge transport."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from browser import Browser, CHROME_EXTENSION, CHROME_KIND_JS, load_local_plan
from ledger import Ledger
from round_plan import validate_round_plan
from scripts.serial_loop import parser
from storage import Checkpoint, RunLocked, exclusive, write_json
import test_round_workflow as serial_fixture
from test_round_workflow import DUTIES, PAY, FIRST, LATER
from workflow import Workflow


class OfflineBridge:
    """Model an unrelated user tab, explicit tab IDs, session ownership and independent page DOMs."""
    user_tab = 111

    def __init__(self):
        self.tabs = {self.user_tab: dict(tabId=self.user_tab, url="https://example.test/", active=True)}
        self.owner = {}
        self.attached = {}
        self.next_tab = self.user_tab + 1
        self.cursor = {}
        self.pages = {"alpha": ["low", "shared"], "beta": ["high", "shared"]}
        self.employers = {}
        self.failures = {}
        self.blocked_filters = set()
        self.unconfirmed = set()
        self.marked = {}
        self.selected = {}
        self.begun = set()
        self.contacts = []
        self.closed = []
        self.details = []
        self.barrier = None
        self.participants = set()
        self.gate = threading.Lock()
        self.plan, _ = load_local_plan()
        self.plan["timing"].update(locate_wait_seconds=0, render_wait_seconds=0, delivery_wait_seconds=0,
                                   panel_poll_seconds=0, landing_poll_seconds=0, scroll_wait_seconds=0)

    def request(self, driver, route, payload=None, timeout=None):
        if route == "/status":
            return dict(extension_connected=True, extension_id=CHROME_EXTENSION, extension_version="2.0.40",
                        tab_id_arg=True, capabilities={"tab_lifecycle": 1})
        assert route == "/command"
        action, args, session = payload["action"], payload["args"], payload["session"]
        tid = args.get("tabId")
        if action == "evaluate":
            assert type(tid) is int, "Page operations must explicitly address a tab"
            if tid not in self.tabs:
                return {"ok": False, "error": {"code": "tab_not_found", "message": "Fixture tab is closed"}}
            code = args["code"]
            if code == CHROME_KIND_JS:
                data = {"value": "chrome"}
            else:
                decoder = json.JSONDecoder()
                _, offset = decoder.raw_decode(code[len("fixtureDOM("):])
                remaining = code[len("fixtureDOM(") + offset:].lstrip(", ")
                op, end = decoder.raw_decode(remaining)
                arguments, _ = decoder.raw_decode(remaining[end:].lstrip(", "))
                if self.owner.get(tid) != session:
                    assert tid in self.attached.get(session, set()) and op == "inspect", "Unapproved borrowed-page operation"
                data = {"value": self.dom(tid, op, arguments)}
        elif action in ("list_browser_tabs", "list_tabs"):
            data = {"tabs": [dict(tab, borrowed=self.owner.get(k) != session, keep=self.marked.get(k))
                             for k, tab in self.tabs.items()
                             if action == "list_browser_tabs" or self.owner.get(k) == session or k in self.attached.get(session, set())]}
        elif action == "navigate":
            if args.get("newTab") is True:
                tid = self.next_tab
                self.next_tab += 1
                self.tabs[tid] = dict(tabId=tid, active=False)
                self.owner[tid] = session
            assert self.owner[tid] == session
            self.cursor[session] = tid
            self.tabs[tid]["url"] = args["url"]
            data = dict(self.tabs[tid], workId="fixture-work", success=True)
        elif action == "attach_tab":
            self.cursor[session] = tid
            self.attached.setdefault(session, set()).add(tid)
            data = dict(self.tabs[tid], borrowed=self.owner.get(tid) != session)
        elif action == "mark_tab":
            self.marked[tid] = args["keep"]
            data = dict(success=True, managed=True)
        elif action == "close_tab":
            assert self.owner[tid] == session and tid not in self.marked
            self.tabs.pop(tid)
            self.closed.append(tid)
            data = dict(success=True, closed=True)
        else:
            raise AssertionError(f"Unexpected browser action {action}")
        return {"ok": True, "data": data}

    def dom(self, tid, op, args):
        page = self.tabs[tid]
        url = page["url"]
        keyword = parse_qs(urlsplit(url).query).get("query", [""])[0]
        rows = self.pages[keyword]
        account = "fixture-user"
        assert not args.get("expectedUser") or args["expectedUser"] == account
        if op == "filter_state":
            filters = args["filters"]
            return dict(user=account, url=url, target_url=url,
                        states=[dict(state="selected" if f["value"] in parse_qs(urlsplit(url).query).get(f["query_key"], [])
                                     else "available", key=f["query_key"]) for f in filters])
        if op == "filter_choose":
            if keyword in self.blocked_filters:
                return {"error": "page_filter_unverified", "detail": "Fixture control unavailable"}
            f = args["filters"][args["index"]]
            query = parse_qs(urlsplit(url).query)
            query[f["query_key"]] = [f["value"]]
            page["url"] = urlsplit(url)._replace(query=urlencode(sorted(query.items()), doseq=True)).geturl()
            return {"acted": True}
        assert not args.get("expectedUrl") or args["expectedUrl"] == url
        if op == "inspect":
            return dict(user=account, rows=len(rows), empty=not rows, url=url, target_url=url)
        if op == "cards":
            return dict(account_name=account, source_url=url, position=0, list_end_verified=True, at_end=True,
                        jobs=[dict(jobId=k, title=f"Fixture role {k}", company=self.employers.get((keyword, k), "Fixture Organization"), page_order=i,
                                   source_url=url) for i, k in enumerate(rows)])
        key = args.get("jobId")
        assert key in rows, (op, tid, key)
        if op == "select":
            self.selected[tid] = key
        if op in ("locate", "select", "expand"):
            return {}
        assert self.selected.get(tid) == key, "Selected detail panel belongs to another job"
        if op == "detail":
            if self.barrier is not None:
                with self.gate:
                    first = tid not in self.participants
                    self.participants.add(tid)
                if first:
                    self.barrier.wait(timeout=4)
            self.details.append((tid, key))
            if key in self.failures:
                return {"error": self.failures[key], "detail": "Synthetic page observation"}
            return dict(jobId=key, job_title=args["title"], company=args["company"], jd_text=DUTIES + " " + PAY,
                        full_text=DUTIES + " " + PAY, ready=True, jd_section_found=True, jd_clipped=False,
                        has_more=False, account_name=account, source_url=url, identity_basis="direct_id")
        if op == "inspect_delivery":
            confirmed = key in self.begun and key not in self.unconfirmed
            return dict(verified=True, button="立即沟通", unavailable="", dialog=False, stay=False, draft=False,
                        delivery_notice=confirmed, snippet="Fixture delivery receipt" if confirmed else "",
                        remaining=None, used=None)
        if op == "begin":
            self.contacts.append((tid, key))
            self.begun.add(key)
            return {"clicked": True}
        raise AssertionError(f"Unexpected page operation {op}")


class ParallelDiscovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bridge = OfflineBridge()
        write_json(self.root / "user_profile.json", {"location_mode": "any"})
        fixture = self.bridge
        for stub in (patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE": ""}),
                     patch.object(Browser, "_native_witness", return_value=True),
                     patch("browser.load_local_plan", return_value=(fixture.plan, "fixtureDOM")),
                     patch.object(Browser, "_request", lambda driver, *a, **k: fixture.request(driver, *a, **k)),
                     patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("Offline only"))):
            stub.start()
            self.addCleanup(stub.stop)

    def step(self, name, *args):
        argv = parser().parse_args(["--step", name, "--work-dir", str(self.root), *args])
        with exclusive(self.root, step=name):
            return Workflow(self.root, argv).run()

    @property
    def state(self):
        return Checkpoint(self.root).state

    def start(self, n=2, goal=1, immediate=None, **source_policy):
        plan = {"parallel_pages": n, "page_filters": {"search": [
                    {"group": "Fixture group", "value": "selected", "query_key": "option"}]},
                "cross_page_priority": {"tiers": [FIRST, LATER], "keywords": list(self.bridge.pages),
                                        "include_recommendation": False, "source_strategy": "fixed", **source_policy}}
        if immediate:
            plan["immediate_categories"] = immediate
        path = self.root / "criteria.json"
        write_json(path, plan)
        self.step("init", "--round-plan", str(path), "--additional", str(goal))
        self.step("confirm")

    def review_to_delivery(self):
        decisions = []
        for _ in range(30):
            state = self.state
            if state["phase"] == "parallel_discovery":
                self.step("parallel-discover")
            elif state["phase"] == "judgment":
                key = state["current_jd"]["jobId"]
                proposal = serial_fixture.RoundWorkflow.approval(key)
                proposal["tier"] = FIRST if key == "high" else LATER
                dest = self.root / "proposal.json"
                write_json(dest, proposal)
                self.step("write-decision", "--decision-file", str(dest))
                self.step("decide")
                decisions.append(key)
            else:
                return decisions
        self.fail("No transition to coordinated delivery after bounded fixture sources")

    def test_two_complete_jds_overlap_and_only_coordinator_sends_best_candidate(self):
        self.start()
        self.bridge.barrier = threading.Barrier(2)
        judged = self.review_to_delivery()
        self.assertCountEqual(judged, ["low", "shared", "high"])
        self.assertEqual(2, len(self.bridge.participants))
        self.assertEqual([], self.bridge.contacts)
        self.bridge.barrier = None
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        with exclusive(self.root, step="decide"), self.assertRaises(RunLocked):
            self.step("decide")
        self.step("decide")
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.assertEqual(1, Ledger(self.root).cumulative_success())
        read_count = len(self.bridge.details)
        self.assertEqual("target_reached", self.state["stop_reason"])
        self.step("finish")
        self.assertEqual({self.bridge.user_tab}, set(self.bridge.tabs))
        self.assertEqual(read_count, len(self.bridge.details))

    def test_resume_does_not_reissue_unknown_contact_or_release_lower_tier(self):
        self.bridge.unconfirmed.add("high")
        self.start()
        self.review_to_delivery()
        self.step("read")
        self.step("decide")
        self.step("resume")
        self.assertNotEqual(0, self.step("status")["remaining"])
        self.assertEqual(["high"], [key for _, key in self.bridge.contacts])
        self.assertIn(self.bridge.contacts[0][0], self.bridge.closed)
        ledger = Ledger(self.root)
        [pending] = ledger.pending_round_contacts(self.state["round_id"])
        self.assertEqual("high", pending["jobId"])
        self.assertEqual(0, ledger.cumulative_success())

    def test_round_authorized_early_wave_stops_active_and_unopened_sources_at_target(self):
        self.bridge.pages["gamma"] = ["unopened"]
        self.start(source_strategy="adaptive", start_delivery_when={"top_ready_count": 1})
        self.assertCountEqual(self.review_to_delivery(), ["low", "high"])
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertNotIn("gamma", self.state["parallel"]["lanes"])
        self.assertNotIn("shared", [key for _, key in self.bridge.details])
        self.assertEqual({self.bridge.user_tab}, set(self.bridge.tabs))

    def test_category_match_sends_before_the_next_parallel_semantic_review(self):
        category = "Fixture category"
        self.start(goal=2, immediate={category: DUTIES})
        self.step("parallel-discover")
        first = self.state["current_jd"]["jobId"]
        decision = dict(serial_fixture.RoundWorkflow.approval(first), tier=FIRST,
                        immediate_match={"category": category, "evidence": [DUTIES]})
        dest = self.root / "proposal.json"
        write_json(dest, decision)
        self.step("write-decision", "--decision-file", str(dest))
        self.step("decide")
        waiting, = self.state["parallel"]["pending_reviews"]
        self.assertEqual(first, self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertEqual([first], [key for _, key in self.bridge.contacts])
        self.assertEqual("judgment", self.state["phase"])
        self.assertEqual(waiting, self.state["current_jd"]["jobId"])
        self.assertNotIn("shared", [key for _, key in self.bridge.details])

    def test_one_blocked_detail_does_not_lose_another_pages_completed_jd(self):
        self.bridge.failures["low"] = "incomplete_jd"
        self.start()
        judged = self.review_to_delivery()
        self.assertCountEqual(["high", "shared"], judged)
        low = self.state["jd_reviews"]["low"]
        self.assertEqual("incomplete", low["status"])
        self.assertEqual([], self.bridge.contacts)

    def test_duplicate_id_with_different_employers_holds_both_sources_for_verification(self):
        self.bridge.pages = {"alpha": ["shared"], "beta": ["shared"]}
        self.bridge.employers["beta", "shared"] = "Second Fixture Organization"
        self.start()
        self.assertEqual([], self.review_to_delivery())
        conflict = self.state["cross_page"]["conflicts"]["shared"]
        self.assertEqual({"alpha", "beta"}, {row["keyword"] for row in conflict})
        self.assertEqual("incomplete", self.state["jd_reviews"]["shared"]["status"])
        self.step("resume", "--job-id", "shared")
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertIn("shared", self.state["cross_page"]["conflicts"])
        self.assertEqual([], self.bridge.contacts)

    def test_candidate_page_recreated_for_final_read_is_tracked_and_closed_at_goal(self):
        self.start()
        self.assertCountEqual(self.review_to_delivery(), ["low", "shared", "high"])
        old = self.state["cross_page"]["candidates"]["high"]["source_tab_id"]
        self.assertIn(old, self.bridge.closed)
        self.step("resume")
        result = self.step("read")
        self.assertEqual("high", result["job"]["jobId"])
        new = result["job"]["source_tab_id"]
        self.assertNotEqual(old, new)
        self.assertEqual(new, self.state["parallel"]["lanes"]["beta"]["target"]["tab_id"])
        self.step("decide")
        self.assertIn(new, self.bridge.closed)
        self.assertEqual({self.bridge.user_tab}, set(self.bridge.tabs))

    def test_releasing_last_used_page_does_not_block_the_next_candidates_own_tab(self):
        self.bridge.pages = {"alpha": ["low"], "beta": ["high"]}
        self.start(goal=2)
        self.review_to_delivery()
        tabs = {key: c["source_tab_id"] for key, c in self.state["cross_page"]["candidates"].items()}
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        self.step("decide")
        self.assertIn(tabs["high"], self.bridge.closed)
        self.assertIn(tabs["low"], self.bridge.closed)
        restored = self.step("read")["job"]
        self.assertEqual("low", restored["jobId"])
        self.assertNotEqual(tabs["low"], restored["source_tab_id"])
        self.step("decide")
        self.assertEqual(["high", "low"], [key for _, key in self.bridge.contacts])

    def test_crash_after_private_cursors_are_committed_resumes_saved_jds_without_rereading(self):
        self.start()
        with patch("parallel_coordinator._schedule", side_effect=RuntimeError("simulated process exit")):
            with self.assertRaisesRegex(RuntimeError, "simulated process exit"):
                self.step("parallel-discover")
        saved = self.state["parallel"]["pending_reviews"]
        self.assertEqual({"low", "high"}, set(saved))
        reads = list(self.bridge.details)
        self.step("resume")
        if self.state["phase"] == "parallel_discovery":
            self.step("parallel-discover")
        self.assertEqual("judgment", self.state["phase"])
        self.assertEqual(reads, self.bridge.details)
        self.assertCountEqual(self.review_to_delivery(), ["low", "high", "shared"])
        self.assertEqual([], self.bridge.contacts)

    def test_security_gate_stops_the_round_without_opening_replacement_sources(self):
        self.bridge.pages["gamma"] = ["third"]
        self.bridge.failures["low"] = "risk_control"
        self.start()
        self.review_to_delivery()
        self.assertEqual("risk_control", self.state["stop_reason"])
        self.assertFalse(any("gamma" in tab["url"] for tab in self.bridge.tabs.values()))
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual([], self.bridge.closed)

    def test_foreground_verification_between_discovery_waves_stops_bound_lanes(self):
        self.start()
        self.step("parallel-discover")
        while self.state["phase"] == "judgment":
            key = self.state["current_jd"]["jobId"]
            proposal = self.root / "current-proposal.json"
            write_json(proposal, serial_fixture.RoundWorkflow.approval(key))
            self.step("write-decision", "--decision-file", str(proposal))
            self.step("decide")
        before = list(self.bridge.details)
        self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/common/security-check"
        self.assertEqual("risk_control", self.step("parallel-discover").get("code"))
        self.assertEqual(before, self.bridge.details)
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual("risk_control", self.step("init", "--ack-risk").get("code"))
        self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/geek/job?query=alpha"
        self.step("init", "--ack-risk")
        self.assertEqual(["shared"], self.review_to_delivery())

    def test_foreground_verification_during_collection_stops_before_new_detail_panels(self):
        self.start()
        observe = self.bridge.dom
        def show_challenge(tid, action, args):
            result = observe(tid, action, args)
            if action == "cards":
                self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/common/security-check"
            return result
        with patch.object(self.bridge, "dom", side_effect=show_challenge):
            self.assertEqual("risk_control", self.step("parallel-discover").get("code"))
        self.assertEqual([], self.bridge.details)
        self.assertEqual([], self.bridge.contacts)

    def test_foreground_login_after_candidate_reread_stops_before_submission(self):
        self.start()
        self.review_to_delivery()
        self.assertEqual("high", self.step("read")["job"]["jobId"])
        self.bridge.tabs[self.bridge.user_tab]["url"] = "https://login.zhipin.com/login"
        self.assertEqual("auth_fail", self.step("decide").get("code"))
        self.assertEqual([], self.bridge.contacts)
        self.assertEqual([], Ledger(self.root).pending_round_contacts(self.state["round_id"]))

    def check_lost_incident(self, *, legacy_stale=False, repurposed=False):
        self.start()
        checkpoint = self.state
        key, lane = next(iter(checkpoint["parallel"]["lanes"].items()))
        old = lane["target"]["tab_id"]
        self.bridge.tabs[old]["url"] = "https://www.zhipin.com/verify/"
        self.assertEqual("risk_control", self.step("parallel-discover")["code"])
        if repurposed:
            self.bridge.owner.pop(old)
            self.bridge.tabs[old]["url"] = "https://www.zhipin.com/web/geek/job?query=beta"
        else:
            del self.bridge.tabs[old]
        if legacy_stale:
            # 2.0.0 recorded a failed acknowledgment as stale_page but kept the platform incident.
            self.assertEqual("stale_page", self.step("init", "--ack-risk")["code"])
        self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/geek/job?query=beta"
        restored = self.step("resume") if legacy_stale else self.step("init", "--ack-risk")
        self.assertEqual("parallel_discovery", restored["phase"])
        self.assertEqual(self.bridge.user_tab, restored["page"]["tabId"])
        self.assertEqual(checkpoint["round_id"], self.state["round_id"])
        self.assertNotIn("safety_source", self.state["parallel"])
        self.step("parallel-discover")
        target = self.state["parallel"]["lanes"][key]["target"]
        self.assertNotIn(target["tab_id"], {old, self.bridge.user_tab})
        self.assertEqual(lane["target"]["url"], target["url"])
        self.assertEqual([], self.bridge.contacts)
        if repurposed:
            self.assertEqual("https://www.zhipin.com/web/geek/job?query=beta", self.bridge.tabs[old]["url"])

    def test_ack_after_closed_incident_reopens_the_original_source(self):
        self.check_lost_incident()

    def test_resume_after_failed_ack_uses_live_witness_and_original_source(self):
        self.check_lost_incident(legacy_stale=True)

    def test_unbound_incident_returned_to_another_list_keeps_the_users_page(self):
        self.check_lost_incident(repurposed=True)

    def test_single_source_first_filter_rechecks_platform_before_reopening(self):
        path = self.root / "single-plan.json"
        write_json(path, {"page_filters": {"search": [
            {"group": "Field", "value": "selected", "query_key": "option"}]},
            "cross_page_priority": {"tiers": [FIRST], "keywords": ["alpha"], "include_recommendation": False}})
        dom = self.bridge.dom
        def challenge(tid, name, args):
            if name == "filter_state":
                return {"error": "risk_control", "detail": "Fixture human verification"}
            return dom(tid, name, args)
        with patch.object(self.bridge, "dom", side_effect=challenge):
            self.assertEqual("risk_control", self.step("init", "--round-plan", str(path), "--additional", "2")["code"])
        old = self.state
        del self.bridge.tabs[old["pending_page"]["filter_page"]["tabId"]]
        self.assertEqual("stale_page", self.step("init", "--ack-risk")["code"])
        self.assertEqual([self.bridge.user_tab], list(self.bridge.tabs))
        self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/geek/job?query=beta"
        result = self.step("resume")
        self.assertEqual("confirm", result["phase"])
        self.assertEqual(old["round_id"], self.state["round_id"])
        self.assertEqual("alpha", self.state["target_page"]["keyword"])
        self.assertNotEqual(self.bridge.user_tab, self.state["tab_id"])
        self.assertNotIn("serial_safety_incident", self.state)
        self.assertEqual([], self.bridge.contacts)

    def test_new_challenge_at_greeting_dialog_blocks_send_and_preserves_uncertain_intent(self):
        self.start()
        self.review_to_delivery()
        self.step("read")
        self.bridge.unconfirmed.add("high")
        observe = self.bridge.dom
        def show_challenge(tid, action, args):
            result = observe(tid, action, args)
            if action == "inspect_delivery" and "high" in self.bridge.begun:
                result["draft"] = True
                self.bridge.tabs[self.bridge.user_tab]["url"] = "https://www.zhipin.com/web/common/security-check"
            return result
        with patch.object(self.bridge, "dom", side_effect=show_challenge):
            self.assertEqual("risk_control", self.step("decide").get("code"))
        self.assertEqual(1, len(self.bridge.contacts))  # Only the initial contact button, never the draft's send action.
        self.assertEqual(0, Ledger(self.root).cumulative_success())
        self.assertTrue(Ledger(self.root).pending_round_contacts(self.state["round_id"]))

    def test_simultaneous_hard_stops_require_both_original_pages_to_clear(self):
        self.start()
        barrier = threading.Barrier(2)
        remaining = {"alpha": "risk_control", "beta": "account_mismatch"}
        observe = self.bridge.dom
        def blocked(tid, action, args):
            keyword = parse_qs(urlsplit(self.bridge.tabs[tid]["url"]).query)["query"][0]
            if action == "detail":
                barrier.wait(timeout=4)  # Both reads are already in flight when the restrictions appear.
                return {"error": remaining[keyword], "detail": keyword}
            return observe(tid, action, args)
        with patch.object(self.bridge, "dom", side_effect=blocked):
            self.assertIn(self.step("parallel-discover").get("code"), remaining.values())
        remaining.pop(self.state["parallel"]["safety_source"])
        def recheck(tid, action, args):
            keyword = parse_qs(urlsplit(self.bridge.tabs[tid]["url"]).query)["query"][0]
            if action == "inspect" and keyword in remaining:
                return {"error": remaining[keyword], "detail": keyword}
            return observe(tid, action, args)
        with patch.object(self.bridge, "dom", side_effect=recheck):
            self.assertIn(self.step("init", "--ack-risk").get("code"), remaining.values())
        self.assertEqual([], self.bridge.contacts)
        self.step("init", "--ack-risk")
        self.assertEqual("parallel_discovery", self.state["phase"])

    def test_first_search_filter_failure_is_parked_and_revisited_with_original_reviews(self):
        self.bridge.blocked_filters.add("alpha")
        self.start()
        later = self.review_to_delivery()
        self.assertCountEqual(["high", "shared"], later)
        self.assertIn("alpha", self.state["cross_page"]["deferred_keywords"])
        self.assertNotIn("alpha", self.state["cross_page"]["finished_pages"])
        self.assertEqual([], self.bridge.contacts)
        self.bridge.blocked_filters.clear()
        self.step("revisit-source", "--keyword", "alpha", "--reason", "Fixture selection is available again.")
        self.assertEqual(["low"], self.review_to_delivery())
        self.assertIn("alpha", self.state["cross_page"]["finished_pages"])

    def test_serial_round_still_enters_normal_batch_on_confirm(self):
        self.start(n=1)
        self.assertEqual("batch", self.state["phase"])
        self.assertEqual(1, len(self.bridge.owner))
        self.step("next-batch")
        self.step("build-queue")
        self.assertEqual("low", self.step("read")["job"]["jobId"])

    def test_nonpositive_or_noninteger_parallelism_rejected(self):
        for value in (0, -1, True, 2.5, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_round_plan({"parallel_pages": value})

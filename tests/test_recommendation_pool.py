"""Native review tickets on independent, identically addressed recommendation feeds."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import test_dot_inbox as inbox
import test_round_workflow as serial_fixture
from test_round_workflow import FIRST, LATER
from storage import Checkpoint, write_json


class RecommendationPool(unittest.TestCase):
    setUp = inbox.DotInbox.setUp
    step = inbox.DotInbox.step
    state = inbox.DotInbox.state
    worker = inbox.DotInbox.worker
    review = inbox.DotInbox.review
    register = inbox.DotInbox.register

    def start(self, feeds, *, more=None, employer=None, fail_filter=False, replacements=(), stalled=(),
              replacement_limit=None, goal=1):
        self.bridge.plan["urls"]["recommend"] = self.bridge.plan["urls"]["recommend"].split("?")[0]
        self.feed_tabs = []
        self.scrolled = set()
        self.selections = {}
        self.per_tab = {}
        self.bridge.pages = {"": []}
        old_dom = self.bridge.dom
        lock = RLock()

        def dom(tid, op, args):
            with lock:
                if tid == self.bridge.user_tab:
                    return old_dom(tid, op, args)
                if tid not in self.feed_tabs:
                    self.feed_tabs.append(tid)
                page = self.feed_tabs.index(tid)
                pages = [*feeds, *replacements]
                ids = pages[page % len(pages)]
                if more and tid in self.scrolled:
                    ids = ids + more[page]
                self.bridge.pages[""] = ids
                self.per_tab[tid] = ids
                if op == "scroll":
                    self.scrolled.add(tid)
                    return {}
                if op == "filter_choose":
                    self.selections.setdefault(tid, set()).add(args["filters"][args["index"]]["value"])
                if op == "filter_state" and fail_filter and page == 1:
                    return {"error": "page_filter_unverified", "detail": "Synthetic lost facet"}
                if employer:
                    self.bridge.employers["", "shared"] = employer[page]
                out = old_dom(tid, op, args)
                if op == "cards" and (page in stalled or (more and tid not in self.scrolled)):
                    out.update(list_end_verified=False, at_end=False)
                return out

        mock = patch.object(self.bridge, "dom", side_effect=dom)
        mock.start()
        self.addCleanup(mock.stop)
        plan = {"subagent_count": len(feeds), "review_criteria": "Read the example duties.",
                "page_filters": {"recommend": [
                    {"group": "role", "value": "example", "query_key": "exampleRole"},
                    {"group": "type", "value": "training", "query_key": "exampleType"}]},
                "cross_page_priority": {"tiers": [FIRST, LATER], "recommendation_only": True}}
        path = self.root / "plan.json"
        if replacement_limit is not None:
            plan["cross_page_priority"]["recommendation_replacement_limit"] = replacement_limit
        write_json(path, plan)
        self.step("init", "--round-plan", str(path), "--additional", str(goal))
        self.step("confirm")
        group = self.step("subagent-dispatch")
        if fail_filter:
            return group
        self.wave = group["wave_id"]
        self.register(group, [f"fixture-child-{i}" for i in range(1, len(feeds) + 1)])
        return group["tickets"]

    def cycle(self, tickets):
        with ThreadPoolExecutor(len(tickets)) as readers:
            list(readers.map(self.review, tickets))
        return self.step("subagent-pump", "--wave-id", self.wave)

    def drain(self, tickets):
        for _ in range(20):
            answer = self.cycle(tickets)
            if not self.state.get("subagent_wave"):
                return answer
            tickets = self.state["subagent_wave"]["tickets"]
        self.fail("The independent fixture pages never reached their end")

    def test_native_ticket_resumes_a_changed_window_and_preserves_unread_jobs(self):
        feeds = [["gone", "gone-too", "present"]]
        tickets = self.start(feeds)
        self.cycle(tickets)
        feeds[0] = ["fresh", "present"]
        dom = self.bridge.dom
        def changed(tid, op, args):
            result = dom(tid, op, args)
            if op == "cards" and args.get("focusId") and args["focusId"] not in feeds[0]:
                result.update(jobs=[], total_rows=len(feeds[0]), mounted_ids=list(feeds[0]))
            return result
        with patch.object(self.bridge, "dom", side_effect=changed):
            self.cycle(self.state["subagent_wave"]["tickets"])
            self.assertEqual({"gone", "gone-too"}, set(self.state["cross_page"]["unread"]))
            self.assertEqual(["present"], [j["jobId"] for j in self.state["parallel"]["lanes"][""]["pending"]])
            self.cycle(self.state["subagent_wave"]["tickets"])
        self.assertIn("present", self.state["jd_reviews"])
        self.assertEqual([], self.bridge.contacts)

    def test_old_automatic_daily_pay_rejection_gets_a_fresh_review_when_seen_again(self):
        from ledger import Ledger
        tickets = self.start([["repeat"]], replacements=[["repeat"]], stalled=[0], goal=2)
        dom = self.bridge.dom

        def internship(tid, op, args):
            response = dom(tid, op, args)
            if op == "cards":
                for card in response["jobs"]:
                    card["salary"] = "140-190元/天"
            if op == "detail":
                response["jd_text"] += "\n每周实习三天以上者优先。"
            return response

        with patch.object(self.bridge, "dom", side_effect=internship):
            self.cycle(tickets)
            # Reproduce the old release's automatic override of a valid worker proposal.
            with patch("policy._employment_type", return_value="unknown"):
                self.cycle(self.state["subagent_wave"]["tickets"])
            checkpoint = Checkpoint(self.root)
            original = checkpoint.state["jd_reviews"]["repeat"]
            self.assertEqual("非月薪（140-190元/天）", original["reason"])
            checkpoint.state.pop("employment_review_version")
            checkpoint.save()
            self.drain(self.state["subagent_wave"]["tickets"])
        self.assertEqual(2, len(self.bridge.details))
        self.assertEqual("approved", self.state["jd_reviews"]["repeat"]["status"])
        self.assertEqual(1, self.state["total_new_all"])
        self.assertFalse(self.bridge.contacts)
        ledger = Ledger(self.root, readonly=True)
        saved, = ledger.rejected_reviews(["repeat"], self.state["session_id"])
        self.assertEqual(original["reason"], saved["reason"])
        self.assertFalse(ledger.confirmed_job_ids())
        # A previous release could also have committed the exclusion at the send gate.
        contact_op = self.state["session_id"] + "/cross-page/repeat"
        Ledger(self.root).record(self.state["session_id"], saved, "rejected", "REJECT", saved["reason"],
                                 operation_id=contact_op)
        self.step("drain-approved")
        with patch.object(self.bridge, "dom", side_effect=internship):
            self.step("deliver-reviewed", "--job-id", "repeat")
        self.assertEqual("rejected", ledger.get_operation(contact_op)["status"])
        self.assertEqual("success", ledger.get_operation(contact_op + "/employment-recheck")["status"])
        self.assertEqual(1, len(self.bridge.contacts))

    def test_three_identical_urls_count_distinct_jobs_and_reverify_reopened_candidate(self):
        feeds = [["shared", "one"], ["shared", "high"], ["shared", "three"]]
        tickets = self.start(feeds)
        self.assertEqual(3, len({t["tab_id"] for t in tickets}))
        urls = [self.bridge.tabs[t["tab_id"]]["url"] for t in tickets]
        self.assertEqual(1, len(set(urls)))
        self.assertTrue(all("query" not in parse_qs(urlsplit(u).query) for u in urls))
        self.assertTrue(all(self.selections[t["tab_id"]] == {"example", "training"} for t in tickets))
        result = self.drain(tickets)
        self.assertEqual(4, self.state["total_new_all"])
        self.assertCountEqual(["shared", "one", "high", "three"], self.state["jd_reviews"])
        self.assertCountEqual(["shared", "one", "high", "three"], [job for _, job in self.bridge.details])
        self.assertEqual("deliver-reviewed --job-id high", result["next"])
        self.assertEqual([], self.bridge.contacts)
        self.assertNotIn(tickets[1]["tab_id"], self.bridge.tabs)
        feeds[0] = ["high"]  # The new page must establish the job again under the original filters.
        self.step("deliver-reviewed", "--job-id", "high")
        (new, key), = self.bridge.contacts
        self.assertEqual("high", key)
        self.assertNotIn(new, {t["tab_id"] for t in tickets})
        self.assertEqual(tickets[1]["tab_id"], self.state["cross_page"]["candidates"][key]["job"]["original_source_tab_id"])

    def test_late_identical_feed_checks_all_mounted_repeats_in_one_readonly_ticket(self):
        all_ids = ["a", "b", "c"]
        first, slow = self.start([all_ids, all_ids])
        while self.state["parallel"]["lanes"][""]["status"] == "active":
            ticket = next(t for t in self.state["subagent_wave"]["tickets"] if t["slot"] == 1)
            self.review(ticket)
            self.step("subagent-pump", "--wave-id", self.wave)
        self.review(slow)  # publish the independently observed second window
        self.step("subagent-pump", "--wave-id", self.wave)
        second = self.state["subagent_wave"]["tickets"][0]
        self.review(second)
        self.step("subagent-pump", "--wave-id", self.wave)
        lane = self.state["parallel"]["lanes"][slow["keyword"]]
        self.assertEqual([], lane["pending"])
        self.assertEqual(3, lane["reader_events"]["review_reused"])
        self.assertEqual(3, len(self.bridge.details))
        self.assertEqual(3, self.state["total_new_all"])

    def test_recruiter_presence_differs_across_tabs_but_job_is_read_and_counted_once(self):
        tickets = self.start([["shared"], ["shared"]])
        old_dom = self.bridge.dom
        def different_presence(tid, op, args):
            out = old_dom(tid, op, args)
            if op == "cards":
                for card in out["jobs"]:
                    card["online"] = "active" if tid == tickets[0]["tab_id"] else "recent"
            return out
        with patch.object(self.bridge, "dom", side_effect=different_presence):
            self.drain(tickets)
        self.assertEqual(["shared"], [key for _, key in self.bridge.details])
        self.assertEqual({"shared"}, set(self.state["jd_reviews"]))
        self.assertEqual(1, self.state["total_new_all"])

    def test_recover_lost_candidate_feed_keeps_other_identical_address_binding(self):
        feeds = [["first"], ["high"]]
        tickets = self.start(feeds)
        self.drain(tickets)
        first, lost = [t["tab_id"] for t in tickets]
        key = tickets[1]["keyword"]
        self.assertNotIn(lost, self.bridge.tabs)
        feeds[0] = ["high"]  # live replacement feed again surfaces this approved ID
        result = self.step("read")
        self.assertEqual("high", result["job"]["jobId"])
        new = result["job"]["source_tab_id"]
        self.assertNotIn(new, {first, lost})
        lanes = self.state["parallel"]["lanes"]
        self.assertEqual(first, lanes[""]["target"]["tab_id"])
        self.assertEqual(new, lanes[key]["target"]["tab_id"])
        self.assertEqual(key, self.state["cross_page"]["candidates"]["high"]["keyword"])
        self.assertFalse(self.bridge.contacts)

    def test_unverified_facets_block_tickets_and_all_reads(self):
        result = self.start([["one"], ["two"]], fail_filter=True)
        self.assertNotIn("tickets", result)
        self.assertFalse(self.bridge.details)
        self.assertFalse(self.bridge.contacts)

    def test_idle_slot_rotates_without_waiting_for_peer_and_closes_only_unneeded_feed(self):
        first, slow = self.start([["same"], ["other"]], replacements=[["same", "fresh"]], stalled=[0])
        current = first
        request = self.bridge.request
        replacement_opens = []
        def audit(event_driver, route, payload=None, timeout=None):
            if payload and payload["action"] == "navigate" and payload["args"].get("newTab"):
                self.assertNotIn(first["tab_id"], self.bridge.tabs)
                self.assertTrue(self.state["source_tabs"][str(first["tab_id"])]["released"])
                self.assertIn(slow["tab_id"], self.bridge.tabs)
                self.assertLess(len(set(self.bridge.tabs) - {self.bridge.user_tab}), 2)
                replacement_opens.append(payload["args"]["url"])
            return request(event_driver, route, payload, timeout)
        trace = patch.object(self.bridge, "request", side_effect=audit)
        trace.start()
        self.addCleanup(trace.stop)
        for _ in range(5):
            item = self.worker(current, "read")
            if item["status"] == "review":
                decision = serial_fixture.RoundWorkflow.approval("same")
                decision.update(decision="REJECT", reason="Fixture JD outside this round")
                self.worker(current, "submit", decision=decision)
            self.step("subagent-pump", "--wave-id", self.wave)
            current, waiting = self.state["subagent_wave"]["tickets"]
            self.assertEqual(slow, waiting)
            if current["keyword"] != first["keyword"]:
                break
        self.assertEqual(1, len(replacement_opens))
        trace.stop()
        self.assertEqual("@recommend/3", current["keyword"])
        self.assertEqual((1, "fixture-child-1"), (current["slot"], current["agent_id"]))
        self.assertEqual({"example", "training"}, self.selections[current["tab_id"]])
        self.assertNotIn("query", parse_qs(urlsplit(self.bridge.tabs[current["tab_id"]]["url"]).query))
        self.assertEqual([first["tab_id"]], self.bridge.closed)
        self.assertIn(self.bridge.user_tab, self.bridge.tabs)
        scope = self.state["cross_page"]
        self.assertEqual({"": "@recommend/3"}, scope["recommendation_successors"])
        self.assertIn("", scope["deferred_keywords"])
        self.assertNotIn("", scope["finished_pages"])
        self.drain([current, waiting])
        self.assertCountEqual(["same", "other", "fresh"], self.state["jd_reviews"])
        self.assertEqual(3, self.state["total_new_all"])
        self.assertEqual(1, self.state["parallel"]["lanes"]["@recommend/3"]["global_new_count"])
        self.assertEqual(1, sum(key == "same" for _, key in self.bridge.details))
        self.assertFalse(self.bridge.contacts)

    def test_retained_feed_holds_slot_until_released_then_resumes_replacement(self):
        first, = self.start([["same"]], replacements=[["new"]], stalled=[0], goal=3)
        self.step("retain-tab", "--tab-id", str(first["tab_id"]))
        self.drain([first])
        s = self.state
        self.assertEqual([first["tab_id"]], self.feed_tabs)
        self.assertEqual("page_limit_reached", s["parallel"]["lanes"]["@recommend/2"]["code"])
        self.assertNotIn("", s["cross_page"]["finished_pages"])
        self.assertIn("same", s["jd_reviews"])
        self.step("retain-tab", "--tab-id", str(first["tab_id"]), "--clear-retention")
        self.assertNotIn(first["tab_id"], self.bridge.tabs)
        result = self.step("subagent-dispatch")
        self.assertEqual(["@recommend/2"], [t["keyword"] for t in result["tickets"]])
        self.assertIn(self.bridge.user_tab, self.bridge.tabs)
        self.assertFalse(self.bridge.contacts)

    def test_default_stops_duplicate_only_chain_and_keeps_its_unfinished_range(self):
        tickets = self.start([["same"]], replacements=[["same"]], stalled=[0, 1], goal=8)
        result = self.drain(tickets)
        self.assertEqual("parallel_wait", self.state["phase"])
        self.assertEqual("revisit-source", result["next"])
        self.assertEqual({"": "@recommend/2"}, self.state["cross_page"]["recommendation_successors"])
        self.assertEqual(0, self.state["parallel"]["lanes"]["@recommend/2"]["global_new_count"])
        self.assertFalse(self.state["cross_page"]["finished_pages"])
        self.assertEqual(2, len(self.feed_tabs))
        self.assertEqual("revisit-source", self.step("resume")["next"])
        self.assertEqual(1, self.state["total_new_all"])
        self.assertFalse(self.bridge.contacts)

    def test_fast_productive_chain_preserves_first_replacement_for_slow_peer(self):
        current, slow = self.start([["first"], ["second"]], replacements=[["fresh"], ["fourth"]], stalled=[0, 1, 2])
        for _ in range(10):
            self.review(current)
            self.step("subagent-pump", "--wave-id", self.wave)
            tickets = self.state["subagent_wave"]["tickets"]
            if tickets == [slow]:
                break
            current = tickets[0]
        self.assertEqual([slow], self.state["subagent_wave"]["tickets"])
        self.assertEqual(1, self.state["parallel"]["lanes"]["@recommend/3"]["global_new_count"])
        self.assertEqual({"": "@recommend/3"}, self.state["cross_page"]["recommendation_successors"])
        self.drain([slow])
        self.assertEqual("@recommend/4", self.state["cross_page"]["recommendation_successors"][slow["keyword"]])
        self.assertEqual(4, self.state["total_new_all"])
        self.assertFalse(self.bridge.contacts)

    def test_explicit_budget_allows_finite_duplicate_only_replacements(self):
        tickets = self.start([["same"]], stalled=[0, 1, 2], replacement_limit=2)
        result = self.drain(tickets)
        self.assertEqual("parallel_wait", self.state["phase"])
        self.assertEqual("revisit-source", result["next"])
        self.assertEqual({"": "@recommend/2", "@recommend/2": "@recommend/3"},
                         self.state["cross_page"]["recommendation_successors"])
        self.assertTrue(result["parallel"]["recommendation_rotation"]["budget_exhausted"])
        self.assertEqual(1, self.state["total_new_all"])
        self.assertFalse(self.bridge.contacts)

    def test_old_all_parked_checkpoint_dispatches_fresh_verified_feeds(self):
        tickets = self.start([["one"], ["two"]], replacements=[["three"], ["four"]],
                             stalled=[0, 1], replacement_limit=0)
        self.drain(tickets)
        checkpoint = Checkpoint(self.root)
        self.assertEqual("parallel_wait", checkpoint.state["phase"])
        # Previous versions stored the two parked cursors and no replacement policy or history.
        for scope in (checkpoint.state["cross_page"], checkpoint.state["round_plan"]["cross_page_priority"]):
            scope.pop("recommendation_replacement_limit")
            scope.pop("recommendation_source_count", None)
        checkpoint.save()
        self.assertEqual("subagent-dispatch", self.step("resume")["next"])
        batch = self.step("subagent-dispatch")
        self.assertEqual(["@recommend/3", "@recommend/4"], [t["keyword"] for t in batch["tickets"]])
        self.assertEqual(["fixture-child-1", "fixture-child-2"], [t["agent_id"] for t in batch["tickets"]])
        self.assertEqual({"one", "two"}, set(self.state["jd_reviews"]))
        self.assertEqual(set(), set(self.state["cross_page"]["finished_pages"]))
        self.assertCountEqual(["", "@recommend/2"], self.state["cross_page"]["deferred_keywords"])
        self.assertEqual(batch["tickets"], self.step("resume")["tickets"])
        self.assertFalse(self.bridge.contacts)

    def test_unverified_replacement_is_not_issued_or_replaced_again(self):
        tickets = self.start([["one"]], replacements=[["two"]], stalled=[0], goal=3)
        original = self.bridge.dom

        def missing_filter(tid, op, args):
            if op == "filter_state" and tid != tickets[0]["tab_id"]:
                original(tid, op, args)
                return {"error": "page_filter_unverified", "detail": "Fixture replacement facet absent"}
            return original(tid, op, args)

        with patch.object(self.bridge, "dom", side_effect=missing_filter):
            answer = self.drain(tickets)
        self.assertEqual("revisit-source", answer["next"])
        lane = self.state["parallel"]["lanes"]["@recommend/2"]
        self.assertEqual(("parked", "page_filter_unverified"), (lane["status"], lane["code"]))
        self.assertEqual(["one"], list(self.state["jd_reviews"]))
        self.assertEqual(2, len(self.feed_tabs))
        self.assertFalse(self.bridge.contacts)

    def test_peer_stop_arriving_during_replacement_binding_prevents_new_lease(self):
        current, slow = self.start([["one"], ["two"]], stalled=[0])
        marker = Path(slow["ticket"]).parents[1] / "STOP"
        first_tabs = {current["tab_id"], slow["tab_id"], self.bridge.user_tab}
        original = self.bridge.dom

        def stop_during_binding(tid, op, args):
            out = original(tid, op, args)
            if tid not in first_tabs and op == "filter_state":
                marker.touch()
            return out

        with patch.object(self.bridge, "dom", side_effect=stop_during_binding):
            for _ in range(5):
                self.review(current)
                self.step("subagent-pump", "--wave-id", self.wave)
                if marker.exists():
                    break
                current = self.state["subagent_wave"]["tickets"][0]
        self.assertTrue(marker.exists())
        self.assertEqual([slow], self.state["subagent_wave"]["tickets"])
        self.assertFalse(self.bridge.contacts)

    def test_different_jd_after_a_rejection_is_held_for_recheck_on_both_tabs(self):
        tickets = self.start([["shared"], ["shared"]])
        first_tab, second_tab = [t["tab_id"] for t in tickets]
        original = self.bridge.dom

        def changed(tid, op, args):
            out = original(tid, op, args)
            if tid == second_tab and op == "cards":
                for job in out["jobs"]:
                    job["tags"] = ["changed visible detail"]
            if tid == second_tab and op == "detail":
                out["jd_text"] += " Updated responsibilities."
                out["full_text"] = out["jd_text"]
            return out

        with patch.object(self.bridge, "dom", side_effect=changed):
            self.cycle(tickets)
            first, second = self.state["subagent_wave"]["tickets"]
            evidence = self.worker(first, "read")
            decision = serial_fixture.RoundWorkflow.approval(evidence["job"]["jobId"])
            decision.update(decision="REJECT", reason="Original fixture duties")
            self.worker(first, "submit", decision=decision)
            self.step("subagent-pump", "--wave-id", self.wave)
            self.assertEqual("rejected", self.state["jd_reviews"]["shared"]["status"])
            self.review(second)
            self.step("subagent-pump", "--wave-id", self.wave)
            conflicts = self.state["cross_page"]["conflicts"]["shared"]
            self.assertEqual({first_tab, second_tab}, {item["source_tab_id"] for item in conflicts})
            self.assertEqual("incomplete", self.state["jd_reviews"]["shared"]["status"])
            self.assertFalse(self.bridge.contacts)

    def test_conflicting_employer_on_identically_addressed_tabs_preserves_both_sources(self):
        tickets = self.start([["shared"], ["shared"]], employer=["Fixture A", "Fixture B"])
        self.drain(tickets)
        conflicts = self.state["cross_page"]["conflicts"]["shared"]
        self.assertEqual({t["tab_id"] for t in tickets}, {c["source_tab_id"] for c in conflicts})
        self.assertEqual(1, self.state["total_new_all"])
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertFalse(self.bridge.contacts)

    def test_overlapping_window_advances_a_second_feed_without_discarding_cards(self):
        tickets = self.start([["a", "b", "c"], ["a", "b", "c"]], more=[["extra"], ["high"]])
        self.cycle(tickets)
        second_work = self.state["subagent_wave"]["tickets"]
        self.cycle(second_work)
        self.assertIn(tickets[1]["tab_id"], self.scrolled)
        self.assertLess(len(self.bridge.details), 3)
        self.drain(self.state["subagent_wave"]["tickets"])
        self.assertEqual({"a", "b", "c", "extra", "high"}, set(self.state["jd_reviews"]))
        self.assertEqual(5, self.state["total_new_all"])
        self.assertFalse(self.bridge.contacts)

"""Native review tickets on independent, identically addressed recommendation feeds."""
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import test_dot_inbox as inbox
import test_round_workflow as serial_fixture
from test_round_workflow import FIRST, LATER
from storage import write_json


class RecommendationPool(unittest.TestCase):
    setUp = inbox.DotInbox.setUp
    step = inbox.DotInbox.step
    state = inbox.DotInbox.state
    worker = inbox.DotInbox.worker
    review = inbox.DotInbox.review
    register = inbox.DotInbox.register

    def start(self, feeds, *, more=None, employer=None, fail_filter=False):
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
                ids = feeds[page % len(feeds)]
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
                if op == "cards" and more and tid not in self.scrolled:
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
        write_json(path, plan)
        self.step("init", "--round-plan", str(path), "--additional", "1")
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

    def test_three_identical_urls_contribute_distinct_jobs_and_deliver_from_original_tab(self):
        tickets = self.start([["shared", "one"], ["shared", "high"], ["shared", "three"]])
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
        self.step("deliver-reviewed", "--job-id", "high")
        self.assertEqual([(tickets[1]["tab_id"], "high")], self.bridge.contacts)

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

    def test_recover_lost_candidate_feed_keeps_other_identical_address_binding(self):
        feeds = [["first"], ["high"]]
        tickets = self.start(feeds)
        self.drain(tickets)
        first, lost = [t["tab_id"] for t in tickets]
        key = tickets[1]["keyword"]
        self.bridge.tabs.pop(lost)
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

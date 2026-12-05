"""Blank, authenticated searches during navigation, collection and recovery."""
import unittest
from unittest.mock import patch

from browser import BrowserError
from storage import Checkpoint, write_json
from workflow import Workflow
import test_round_workflow as fixture
from test_full_jd_browser import ReviewTab
from test_page_filters import FilterTabs, PROFILE, CHOICE


class EmptySearch(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    state = fixture.RoundWorkflow.state
    step = fixture.RoundWorkflow.step
    contacts = fixture.RoundWorkflow.contacts

    def configure(self):
        self.site.pages = {fixture.QUERY: [], "next": ["candidate"]}
        self.plan["cross_page_priority"].update(keywords=[fixture.QUERY, "next"], include_recommendation=False)
        write_json(self.criteria, self.plan)

    def start(self):
        return self.step("init", "--round-plan", str(self.criteria), "--additional", "1")

    def test_open_blank_search_only_after_final_filters_and_keep_first_confirmation(self):
        self.configure()
        original = fixture.OfflineDriver.restore_filters
        def observe(driver, profile, keyword, filters, **kwargs):
            page = original(driver, profile, keyword, filters, **kwargs)
            return dict(page, list_unloaded=keyword == fixture.QUERY)
        with patch.object(fixture.OfflineDriver, "restore_filters", observe):
            self.assertEqual("evolve", self.start()["next"])
            parked = self.state["cross_page"]["parked_sources"][fixture.QUERY]
            self.assertEqual(self.filters["search"], parked["target"]["applied_filters"])
            self.assertFalse(parked["progress"]["batch"]["exhaust_verified"])
            self.assertEqual("batch", parked["phase"])
            self.assertEqual("confirm", self.step("evolve")["next"])
            self.step("confirm")
            self.assertNotIn("source_confirmation_pending", self.state)
            self.step("next-batch")
            self.step("build-queue")
            self.assertEqual("candidate", self.step("read")["job"]["jobId"])
        self.assertEqual([], self.contacts())

    def test_unverified_empty_batch_and_old_stop_choose_the_next_keyword(self):
        self.configure()
        self.start()
        self.step("confirm")
        checkpoint = Checkpoint(self.root)
        before = checkpoint.state
        before.update(phase="halted", halted_from="batch", stop_reason="empty_list", stop_manual=False)
        checkpoint.save()
        with patch.object(fixture.OfflineDriver, "collect", side_effect=BrowserError("empty_list", "still blank")) as collect:
            resumed = self.step("resume")
            self.assertTrue(collect.call_args.kwargs["loaded_only"])
        self.assertEqual(("evolve", "tier_next_page"), (resumed["next"], self.state["phase"]))
        self.assertEqual([], self.state["cross_page"]["finished_pages"])
        self.assertFalse(self.state["page"]["keyword_runs"][0]["exhausted"])
        self.assertIn(fixture.QUERY, self.state["cross_page"]["parked_sources"])
        self.step("evolve")
        self.assertEqual("next", self.state["target_page"]["keyword"])
        with patch.object(fixture.OfflineDriver, "collect", side_effect=BrowserError("empty_list", "still blank")):
            self.step("next-batch")
        self.assertEqual("tier_discovery", self.state["phase"])
        self.assertCountEqual([fixture.QUERY, "next"], self.state["cross_page"]["deferred_keywords"])
        self.assertEqual([], self.contacts())

    def test_a_restored_card_remains_available_for_review_on_the_original_source(self):
        self.configure()
        self.start()
        self.step("confirm")
        cp = Checkpoint(self.root)
        cp.state.update(phase="halted", halted_from="batch", stop_reason="empty_list", stop_manual=False)
        cp.save()
        self.site.pages[fixture.QUERY] = ["restored"]
        self.assertEqual("next-batch", self.step("resume")["next"])
        self.step("next-batch")
        self.step("build-queue")
        self.assertEqual("restored", self.step("read")["job"]["jobId"])
        self.assertNotIn(fixture.QUERY, self.state["cross_page"].get("deferred_keywords", {}))
        self.assertEqual([], self.contacts())

    def test_empty_list_does_not_release_an_unconfirmed_delivery_or_retry(self):
        self.configure()
        self.start()
        original = self.state
        flow = Workflow.__new__(Workflow)
        flow.s = original
        flow.s["phase"] = "queue"
        for stage in ("delivery", "immediate"):
            with self.subTest(stage=stage):
                flow.s["jd_batch_stage"] = stage
                self.assertFalse(flow.defer_unloaded_search("blank"))
        flow.s.update(jd_batch_stage="review", inflight={"operation_id": "pending"})
        self.assertFalse(flow.defer_unloaded_search("blank"))
        self.assertEqual("queue", flow.s["phase"])
        self.assertNotIn("deferred_keywords", original["cross_page"])

    def test_an_ordinary_empty_keyword_can_evolve_without_a_false_end(self):
        write_json(self.criteria, {"page_filters": self.filters})
        self.site.pages = {"": [], fixture.QUERY: []}
        self.step("init", "--round-plan", str(self.criteria))
        self.step("next-batch")
        self.step("evolve")
        self.step("navigate-search", "--keyword", fixture.QUERY)
        with patch.object(fixture.OfflineDriver, "collect", side_effect=BrowserError("empty_list", "blank")):
            self.assertEqual("evolve", self.step("next-batch")["next"])
        self.assertFalse(self.state["page"]["keyword_runs"][-1]["exhausted"])
        self.assertEqual("blank", self.state["page"]["keyword_runs"][-1]["incomplete_reason"])


class EmptyListEvidence(unittest.TestCase):
    def test_loaded_only_blank_cannot_reuse_past_end_and_login_challenge_stops_checks(self):
        tab = ReviewTab([{"jobs": []}])
        tab.timing.update(landing_checks=3, landing_poll_seconds=0)
        with self.assertRaises(BrowserError) as caught:
            tab.collect([], {"exhausted":True, "exhaust_verified":True}, loaded_only=True)
        self.assertEqual("empty_list", caught.exception.code)
        self.assertEqual(["cards"] * 3, tab.actions)
        for code in ("risk_control", "auth_fail", "account_mismatch", "comm_limit", "wrong_landing"):
            with self.subTest(code=code), patch.object(tab, "_op", side_effect=BrowserError(code, "stop")), self.assertRaises(BrowserError) as caught:
                tab.collect([], {}, loaded_only=True)
            self.assertEqual(code, caught.exception.code)

        tab.windows[0].update(empty=True, list_empty_verified=True)
        self.assertTrue(tab.collect([], {})["state"]["exhaust_verified"])

    def test_guarded_navigation_can_bind_a_blank_shell_only_on_the_verified_account(self):
        for requested in ([], [CHOICE]):
            with self.subTest(requested=requested):
                tab = FilterTabs()
                tab.allow_unloaded_search = True
                tab.timing.update(landing_checks=2, landing_poll_seconds=0, page_ready_seconds=.01)
                original = tab._op
                def inspect(op, arg=None):
                    page = original(op, arg)
                    if op == "inspect" and tab.tab_id != 10:
                        page.update(rows=0, empty=False)
                    return page
                with patch.object(tab, "_op", inspect):
                    page = tab.open(PROFILE, "keywordA", page_filters=requested)
                    self.assertTrue(page["list_unloaded"])
                    self.assertEqual(tab.expected_user, page["user"])
                    self.assertIn("query=keywordA", page["target_url"])
                    self.assertEqual(len(requested),len(page.get("applied_filters", [])))
                    tab.user = "wrong account"
                    with self.assertRaises(BrowserError) as error:
                        tab.open(PROFILE, "keywordB")
                    self.assertEqual("account_mismatch", error.exception.code)

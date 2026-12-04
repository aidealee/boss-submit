"""Offline serial CLI scenarios for per-page filters and a cross-page tier barrier."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from browser import BrowserError
from ledger import Ledger
from scripts.serial_loop import parser
from storage import Checkpoint, write_json
from workflow import Workflow


DUTIES = "The example role reviews and maintains the sample material."
PAY = "Compensation for this example is recorded in the full description."
QUERY = "fixture-query"
FIRST, LATER = "first requested label", "later requested label"


class OfflinePages:
    """The fake site drops all filter selections on every new navigation."""
    def __init__(self):
        self.tabs = {}
        self.pages = {"": ["early-card", "spare-card"], QUERY: ["early-card", "late-card"]}
        self.events = []
        self.errors = {}
        self.weak_receipts = set()
        self.manual_filter = set()
        self.verified_end = True

    def driver(self, **args):
        return OfflineDriver(self, **args)

    @staticmethod
    def url(keyword, pairs):
        query = ([("query", keyword)] if keyword else []) + [(p["query_key"], p["value"]) for p in pairs]
        path = "/web/geek/job" if keyword else "/web/geek/jobs"
        return "https://www.zhipin.com" + path + ("?" + urlencode(query) if query else "")


class OfflineDriver:
    def __init__(self, site, *, tab_id=None, expected_url=None, **kwargs):
        self.site = site
        self.tab_id = tab_id
        self.expected_url = expected_url
        self.borrowed_tab = self.work_id = None
        self.expected_user = ""
        self.on_filter_pending = None

    @staticmethod
    def _page_key(url):
        return url

    def check(self):
        return {"connected": True}

    def check_profile(self, page, profile, *, search=False):
        if self.expected_user and self.expected_user != page["user"]:
            raise BrowserError("account_mismatch", "Synthetic account changed")
        self.expected_user = page["user"]
        return page

    def open(self, profile, keyword, *, page_filters=None):
        keyword = keyword or ""
        self.tab_id = len(self.site.tabs) + 1
        base = self.site.url(keyword, [])
        self.site.tabs[self.tab_id] = {"keyword": keyword, "url": base, "target_url": base, "user": "fixture-user",
                                       "tabId": self.tab_id, "applied_filters": []}
        self.site.events.append(("open", keyword, base))
        if self.on_filter_pending:
            self.on_filter_pending({"tabId": self.tab_id, "base_url": base, "applied_filters": page_filters})
        return self.restore_filters(profile, keyword, page_filters or [], source_url=base)

    def restore_filters(self, profile, keyword, page_filters, *, source_url):
        page = self.site.tabs[self.tab_id]
        if page["keyword"] != (keyword or ""):
            raise BrowserError("wrong_landing", "Synthetic keyword changed")
        self.check_profile(page, profile)
        if page["applied_filters"] != page_filters:
            if (keyword or "") in self.site.manual_filter:
                raise BrowserError("page_filter_unverified", "Synthetic control requires a manual selection")
            self.site.events.append(("select", page["keyword"], page_filters))
        final_url = self.site.url(keyword, page_filters)
        page.update(url=final_url, target_url=final_url, applied_filters=page_filters)
        self.expected_url = final_url
        return dict(page)

    def return_to_source(self, profile, keyword, source_url, tab_id, *, page_filters):
        self.tab_id = tab_id
        page = self.restore_filters(profile, keyword, page_filters, source_url=source_url)
        if page["target_url"] != source_url:
            raise BrowserError("wrong_landing", "Synthetic list changed")
        self.site.events.append(("return", tab_id, keyword or ""))
        return page

    def resume(self):
        page = self.site.tabs[self.tab_id]
        if self.expected_url != page["target_url"]:
            raise BrowserError("wrong_landing", "Original fixture list is not visible")
        return dict(page)

    def collect(self, seen, batch, *, full_jd_first=False, loaded_only=False):
        page = self.resume()
        self.site.events.append(("collect", page["keyword"], full_jd_first))
        rows = [{"jobId": key, "title": "Fixture vacancy " + key, "company": "Fixture organization",
                 "source_url": page["url"], "source_tab_id": self.tab_id, "source_position": 0}
                for key in self.site.pages[page["keyword"]] if key not in seen]
        result = dict(batch)
        if not loaded_only:
            result.update(exhausted=True, exhaust_verified=self.site.verified_end,
                          exhaust_reason="Synthetic list end" if self.site.verified_end else "Synthetic scroll budget")
        return {"jobs": rows, "new_jobs": rows, "unidentified": [], "state": result}

    def read_complete(self, job):
        page = self.resume()
        key = job["jobId"]
        assert job["source_tab_id"] == self.tab_id and job["source_url"] == page["url"]
        assert key in self.site.pages[page["keyword"]]
        self.site.events.append(("read", key, self.tab_id))
        if key in self.site.errors:
            raise BrowserError(self.site.errors[key], "Synthetic incomplete review")
        return {**job, "job_title": job["title"], "account_name": page["user"], "jd_text": DUTIES + " " + PAY,
                "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
                "identity_basis": "direct_id"}

    def deliver(self, job, jd):
        assert self.resume()["url"] == jd["source_url"] and self.tab_id == jd["source_tab_id"]
        key = job["jobId"]
        self.site.events.append(("contact", key, self.tab_id))
        kind = "send_click" if key in self.site.weak_receipts else "delivery_notice"
        return {"status": "success", "detail": "Synthetic receipt " + key, "evidence_kind": kind}

    def finish(self, work_id=None, *, handoff=False):
        return {"handoff": handoff}


class RoundWorkflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.site = OfflinePages()
        self.filters = {key: [{"group": "Fixture group", "value": key + "-option", "query_key": "fixtureOption"}]
                        for key in ("recommend", "search")}
        self.plan = {"page_filters": self.filters, "cross_page_priority": {"tiers": [FIRST, LATER], "keywords": [QUERY]}}
        self.criteria = self.root / "criteria.json"
        write_json(self.criteria, self.plan)
        write_json(self.root / "user_profile.json", {"location_mode": "any"})
        for setup in (patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE": ""}),
                      patch("workflow.Browser", side_effect=self.site.driver)):
            setup.start()
            self.addCleanup(setup.stop)

    def step(self, name, *args):
        parsed = parser().parse_args(["--step", name, "--work-dir", str(self.root), *args])
        return Workflow(self.root, parsed).run()

    @property
    def state(self):
        return Checkpoint(self.root).state

    def start(self):
        self.step("init", "--additional", str(len(self.plan["cross_page_priority"]["tiers"])),
                  "--round-plan", str(self.criteria))
        self.criteria.unlink()  # Later CLI invocations must use the stored round snapshot.
        self.assertEqual(self.site.url(None, self.filters["recommend"]), self.state["target_page"]["url"])

    def review(self, expected):
        self.step("next-batch")
        self.step("build-queue")
        for key in expected:
            result = self.step("read")
            if key in self.site.errors:
                self.assertEqual("incomplete", result["status"])
                continue
            self.assertEqual(key, result["job"]["jobId"])
            self.assertEqual(result["job"]["source_url"], self.state["target_page"]["url"])
            classification = FIRST if key == "late-card" else LATER
            decision = {"decision": "APPROVE", "jobId": key, "reason": DUTIES, "tier": classification,
                        "priority": 1, "sub": {"function": {"verdict": "PASS", "evidence": DUTIES},
                                                "direction": {"verdict": "PASS", "evidence": DUTIES},
                                                "salary": {"verdict": "PASS", "evidence": PAY}}}
            write_json(self.root / "proposal.json", decision)
            self.step("write-decision", "--decision-file", str(self.root / "proposal.json"))
            self.step("decide")
        if self.state.get("jd_batch_stage") == "verify_window":
            self.step("next-batch")

    def contacts(self):
        return [(key, tab) for action, key, tab in self.site.events if action == "contact"]

    def inspect_pages(self):
        self.start()
        self.review(["early-card", "spare-card"])
        self.assertEqual("tier_next_page", self.state["phase"])
        self.assertEqual([], self.contacts())
        self.step("evolve")
        self.assertIn(("open", QUERY, self.site.url(QUERY, [])), self.site.events)
        self.assertIn(("select", QUERY, self.filters["search"]), self.site.events)
        self.assertEqual(self.site.url(QUERY, self.filters["search"]), self.state["target_page"]["url"])
        self.review(["late-card"])
        self.assertEqual(["early-card", "spare-card", "late-card"],
                         [key for action, key, _ in self.site.events if action == "read"])
        self.assertEqual([], self.contacts())

    def send(self, expected):
        current = self.step("read")
        self.assertEqual(expected, current["job"]["jobId"])
        self.step("decide")

    def test_final_filtered_lists_are_bound_before_reading_and_high_tier_is_delivered_first(self):
        self.inspect_pages()
        self.send("late-card")
        self.send("early-card")
        self.assertEqual([("late-card", 2), ("early-card", 1)], self.contacts())
        self.assertIn(("return", 1, ""), self.site.events)
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual(len(self.contacts()), Ledger(self.root).confirmed_round_success(self.state["round_id"]))

    def test_page_filters_alone_keep_card_first_and_use_the_normal_keyword_steps(self):
        write_json(self.criteria, {"page_filters": self.filters})
        self.site.pages[""] = []
        self.step("init", "--round-plan", str(self.criteria))
        self.criteria.unlink()
        state = self.state
        self.assertEqual("card_first", state["screening_mode"])
        self.assertFalse(state.get("round_id"))
        self.assertFalse(state.get("cross_page"))
        self.assertEqual(self.site.url(None, self.filters["recommend"]), state["target_page"]["url"])
        self.step("next-batch")
        self.assertEqual("evolve", self.state["phase"])
        self.step("evolve")
        self.assertEqual("keyword", self.state["phase"])
        self.step("navigate-search", "--keyword", QUERY)
        self.assertEqual(QUERY, self.state["page"]["current_keyword"])
        self.assertEqual(self.site.url(QUERY, self.filters["search"]), self.state["target_page"]["url"])
        self.step("next-batch")
        self.assertEqual([("", False), (QUERY, False)], [
            (keyword, mode) for event, keyword, mode in self.site.events if event == "collect"])
        self.assertEqual([], self.contacts())

    def test_unconfirmed_high_tier_waits_for_reconciliation_before_releasing_older_page(self):
        self.site.weak_receipts.add("late-card")
        self.inspect_pages()
        self.send("late-card")
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertEqual("late-card", self.state["cross_page"]["blockers"][0]["jobId"])
        self.step("resume")
        self.assertEqual([("late-card", 2)], self.contacts())
        self.step("reconcile", "--job-id", "late-card", "--outcome", "success", "--reason", "Synthetic verified receipt")
        self.step("resume")
        self.send("early-card")
        self.assertEqual([("late-card", 2), ("early-card", 1)], self.contacts())

    def test_incomplete_identity_never_releases_lower_tier(self):
        self.site.errors["late-card"] = "job_identity_unverified"
        self.inspect_pages()
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertIn("Synthetic incomplete review", str(self.state["cross_page"]["blockers"]))
        self.assertEqual([], self.contacts())

    def test_resume_after_manual_filter_selection_uses_pending_keyword_and_tab_exactly_once(self):
        self.start()
        self.review(["early-card", "spare-card"])
        self.site.manual_filter.add(QUERY)
        blocked = self.step("evolve")
        self.assertEqual("page_filter_unverified", blocked["code"])
        state = self.state
        self.assertEqual(QUERY, state["pending_page"]["keyword"])
        search_tab = state["pending_page"]["filter_page"]["tabId"]
        self.assertNotEqual(state["target_page"]["tab_id"], search_tab)
        completed = state["page"]["pages_processed"]
        old_source = state["target_page"]["url"]
        still_blocked = self.step("resume")
        self.assertEqual("page_filter_unverified", still_blocked["code"])
        self.assertEqual(completed, self.state["page"]["pages_processed"])
        self.assertEqual(old_source, self.state["target_page"]["url"])
        selected = self.site.url(QUERY, self.filters["search"])
        self.site.tabs[search_tab].update(url=selected, target_url=selected, applied_filters=self.filters["search"])
        self.step("resume")
        self.assertEqual(search_tab, self.state["target_page"]["tab_id"])
        self.assertEqual(selected, self.state["target_page"]["url"])
        self.assertFalse(self.state.get("pending_page"))
        self.assertEqual([QUERY], self.state["page"]["tried_keywords"])
        self.assertEqual(completed + 1, self.state["page"]["pages_processed"])
        self.assertEqual(1, self.site.events.count(("open", QUERY, self.site.url(QUERY, []))))
        self.review(["late-card"])
        self.assertEqual([], self.contacts())

    def test_scroll_limit_without_page_end_is_a_coverage_blocker(self):
        self.site.verified_end = False
        self.start()
        self.review(["early-card", "spare-card"])
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertIn("Synthetic scroll budget", str(self.state["cross_page"]["blockers"]))
        self.assertEqual([], self.contacts())

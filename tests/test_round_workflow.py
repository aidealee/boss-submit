"""Offline serial CLI scenarios for per-page filters and a cross-page tier barrier."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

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
        self.last_tab_id = 0
        self.pages = {"": ["early-card", "spare-card"], QUERY: ["early-card", "late-card"]}
        self.events = []
        self.errors = {}
        self.weak_receipts = set()
        self.previously_contacted = set()
        self.manual_filter = set()
        self.more_pages = set()
        self.verified_end = True

    def driver(self, **args):
        return OfflineDriver(self, **args)

    def allocate_tab_id(self):
        self.last_tab_id = max([self.last_tab_id, *self.tabs]) + 1
        return self.last_tab_id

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

    def open(self, profile, keyword, *, page_filters=None, prefer_current=True):
        keyword = keyword or ""
        self.tab_id = self.site.allocate_tab_id()
        base = self.site.url(keyword, [])
        self.site.tabs[self.tab_id] = {"keyword": keyword, "url": base, "target_url": base, "user": "fixture-user",
                                       "tabId": self.tab_id, "applied_filters": []}
        self.site.events.append(("open", keyword, base))
        if self.on_filter_pending:
            self.on_filter_pending({"tabId": self.tab_id, "base_url": base, "applied_filters": page_filters})
        return self.restore_filters(profile, keyword, page_filters or [], source_url=base)

    def restore_filters(self, profile, keyword, page_filters, *, source_url):
        if self.tab_id not in self.site.tabs:
            raise BrowserError("stale_page", "Original fixture tab disappeared")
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

    def recover_list_tab(self, old, url, **options):
        assert old not in self.site.tabs
        self.tab_id = self.created_tab_id = self.site.allocate_tab_id()
        self.borrowed_tab = None
        keyword = parse_qs(urlsplit(url).query).get("query", [""])[0]
        self.site.tabs[self.tab_id] = dict(tabId=self.tab_id, keyword=keyword, url=url, target_url=url,
                                           user="fixture-user", applied_filters=[])
        self.site.events.append(("reopen", old, self.tab_id))

    def _filter_checkpoint(self, base, filters):
        self.on_filter_pending(dict(tabId=self.tab_id, base_url=base, applied_filters=filters, created=True))

    def _owned_tab(self):
        if self.tab_id not in self.site.tabs:
            raise BrowserError("stale_page", "Fixture tab is gone")
        return self.site.tabs[self.tab_id]

    def return_to_source(self, profile, keyword, source_url, tab_id, *, page_filters, known_url=None):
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

    def collect(self, seen, batch, *, loaded_only=False):
        page = self.resume()
        self.site.events.append(("collect", page["keyword"], loaded_only))
        rows = [{"jobId": key, "title": "Fixture vacancy " + key, "company": "Fixture organization",
                 "source_url": page["url"], "source_tab_id": self.tab_id, "source_position": 0}
                for key in self.site.pages[page["keyword"]] if key not in seen]
        result = dict(batch)
        if not loaded_only:
            exhausted = page["keyword"] not in self.site.more_pages
            result.update(exhausted=exhausted, exhaust_verified=exhausted and self.site.verified_end,
                          exhaust_reason="Synthetic list end" if self.site.verified_end else "Synthetic scroll budget")
        return {"jobs": rows, "new_jobs": rows, "unidentified": [], "state": result}

    def read_complete(self, job):
        page = self.resume()
        key = job["jobId"]
        assert job["source_tab_id"] == self.tab_id and job["source_url"] == page["url"]
        if key not in page.get("mounted_ids", self.site.pages[page["keyword"]]):
            raise BrowserError("stale_job", "The original fixture job is absent after restoring the source.")
        self.site.events.append(("read", key, self.tab_id))
        if key in self.site.errors:
            raise BrowserError(self.site.errors[key], "Synthetic incomplete review")
        return {**job, "job_title": job["title"], "account_name": page["user"], "jd_text": DUTIES + " " + PAY,
                "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
                "identity_basis": "direct_id",
                "contact_state": "contacted" if key in self.site.previously_contacted else "open"}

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
        self.plan = {"page_filters": self.filters, "cross_page_priority": {
            "tiers": [FIRST, LATER], "keywords": [QUERY], "source_strategy": "fixed"}}
        self.criteria = self.root / "criteria.json"
        write_json(self.criteria, self.plan)
        write_json(self.root / "user_profile.json", {"location_mode": "any", "daily_target": 12})
        for setup in (patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE": ""}),
                      patch("workflow.Browser", side_effect=self.site.driver)):
            setup.start()
            self.addCleanup(setup.stop)

    def step(self, name, *args):
        parsed = parser().parse_args(["--step", name, "--work-dir", str(self.root), *args])
        flow = Workflow(self.root, parsed)
        if hasattr(self, "batch_size"):
            flow.plan["timing"]["batch_size"] = self.batch_size
        return flow.run()

    @property
    def state(self):
        return Checkpoint(self.root).state

    def start(self):
        self.step("init", "--additional", str(len(self.plan["cross_page_priority"]["tiers"])),
                  "--round-plan", str(self.criteria))
        self.criteria.unlink()  # Later CLI invocations must use the stored round snapshot.
        self.assertEqual(self.site.url(None, self.filters["recommend"]), self.state["target_page"]["url"])

    def test_fixed_search_only_confirms_profile_on_first_source(self):
        self.plan["cross_page_priority"]["include_recommendation"] = False
        write_json(self.criteria, self.plan)
        result = self.step("init", "--additional", "1", "--round-plan", str(self.criteria))
        self.assertEqual("confirm", result["next"])
        self.assertEqual(QUERY, self.state["target_page"]["keyword"])
        self.assertEqual([], self.contacts())

    def old_button_stop(self):
        import json
        import sqlite3
        from contextlib import closing
        self.start()
        cp = Checkpoint(self.root)
        s = cp.state
        s.pop("message_receipts_checked")
        s.update(phase="halted", halted_from="tier_done", stop_reason="target_reached", target_met=True)
        ledger = Ledger(self.root)
        for key, evidence in (("weak", "contact_transition"), ("strong", "delivery_notice")):
            row = ledger.record(s["session_id"], {"jobId": key}, "success", operation_id=key,
                                round_id=s["round_id"], receipt={"evidence_kind": evidence})
            if key == "weak":
                row["status"] = "success"
                with closing(sqlite3.connect(ledger.database)) as db, db:
                    db.execute("UPDATE records SET outcome='success', payload=? WHERE operation_id=?",
                               (json.dumps(row), key))
            s["results"].append(dict(jobId=key, status="success", operation_id=key))
            s["cross_page"]["candidates"][key] = dict(job={"jobId": key}, tier=FIRST, status="confirmed",
                                                      operation_id=key, priority=1)
        cp.save(refresh_views=False)
        return ledger

    def test_old_goal_stop_reconciles_only_the_unverified_message(self):
        self.old_button_stop()
        events = list(self.site.events)
        status = self.step("status")
        self.assertEqual((1, 1, False, "reconcile"), (status["round_confirmed"], status["remaining"],
                                                      status["target_met"], status["next"]))
        self.assertEqual("success", self.state["results"][0]["status"])  # status did not change the file
        for command in ("resume", "finish", "init"):
            self.assertEqual([{"jobId": "weak", "operation_id": "weak"}], self.step(command)["pending"])
            self.assertEqual("unconfirmed", self.state["cross_page"]["candidates"]["weak"]["status"])
            self.assertEqual("confirmed", self.state["cross_page"]["candidates"]["strong"]["status"])
        self.assertEqual("weak", self.step("reconcile")["pending"][0]["operation_id"])
        logged = self.step("reconcile", "--job-id", "weak", "--operation-id", "weak",
                           "--outcome", "success", "--reason", "Verified the posted message.")
        self.assertEqual((2, "finish"), (logged["round_confirmed"], logged["next"]))
        self.assertEqual("confirmed", self.state["cross_page"]["candidates"]["weak"]["status"])
        self.assertEqual(events, self.site.events)

    def test_unrelated_stop_closed_round_and_previously_reviewed_message_are_preserved(self):
        ledger = self.old_button_stop()
        cp = Checkpoint(self.root)
        cp.state.update(stop_reason="risk_control", target_met=False, stop_manual=True)
        cp.save(refresh_views=False)
        self.assertEqual("risk_control", self.step("status")["stop_reason"])
        cp.state.update(phase="finished", ended_explicitly=True)
        cp.save(refresh_views=False)
        self.assertEqual("init", self.step("resume")["next"])
        cp.state.update(phase="halted", ended_explicitly=False, stop_reason="target_reached", target_met=True)
        cp.save(refresh_views=False)
        ledger.review_attempt("weak", "success", "Verified this message before reopening the checkpoint.")
        status = self.step("status")
        self.assertEqual((2, True, "finish"), (status["round_confirmed"], status["target_met"], status["next"]))

    def test_manually_failed_old_click_does_not_reopen_discovery_or_send(self):
        ledger = self.old_button_stop()
        events = list(self.site.events)
        self.assertEqual("reconcile", self.step("resume")["next"])
        self.step("reconcile", "--job-id", "weak", "--operation-id", "weak",
                  "--outcome", "failed", "--reason", "No outbound message in the original conversation.")
        result = self.step("resume")
        self.assertEqual(("halted", 1, [], "end-round"),
                         (result["phase"], result["round_confirmed"], result["pending"], result["next"]))
        self.assertEqual("failed", ledger.get_operation("weak/review")["status"])
        self.assertEqual(events, self.site.events)

    def test_raise_only_replacement_budget_keeps_saved_jds_and_legacy_scope(self):
        self.plan["cross_page_priority"].update(keywords=[], recommendation_only=True, recommendation_replacement_limit=0)
        write_json(self.criteria, self.plan)
        self.site.pages = {"": ["early-card"]}
        self.site.verified_end = False
        self.step("init", "--additional", "3", "--round-plan", str(self.criteria))
        self.review(["early-card"])
        before = self.state
        self.assertEqual("tier_discovery", before["phase"])
        revision = self.root / "revision.json"
        write_json(revision, {"round_id": before["round_id"], "base_revision": 0,
                              "plan": {"cross_page_priority": {"recommendation_replacement_limit": 1}}})
        self.step("revise-round", "--revision-file", str(revision))
        after = self.state
        self.assertEqual(before["jd_reviews"], after["jd_reviews"])
        self.assertEqual(before["cross_page"]["candidates"], after["cross_page"]["candidates"])
        self.assertEqual("tier_next_page", after["phase"])
        self.assertEqual(1, after["round_plan"]["cross_page_priority"]["recommendation_pages"])
        self.assertNotIn("recommendation_source_count", after["round_plan"]["cross_page_priority"])
        self.assertEqual("evolve", self.step("resume")["next"])
        self.assertEqual([], self.contacts())

    def test_unbound_decision_file_cannot_inherit_the_current_job_id(self):
        self.start()
        self.step("next-batch")
        self.step("build-queue")
        job = self.step("read")["job"]
        decision = self.approval(job["jobId"])
        del decision["jobId"]
        path = self.root / "proposal.json"
        write_json(path, decision)
        with self.assertRaisesRegex(ValueError, "jobId"):
            self.step("write-decision", "--decision-file", str(path))
        self.assertEqual("judgment", self.state["phase"])
        self.assertEqual([], self.contacts())

    def test_unspecified_target_is_not_invented_and_old_checkpoint_keeps_its_target(self):
        profile_path = self.root / "user_profile.json"
        write_json(profile_path, {"location_mode": "any"})
        with self.assertRaisesRegex(ValueError, "additional"):
            self.step("init")
        self.assertEqual([], self.site.events)
        # Simulate an older effective target already saved with its profile hash.
        write_json(profile_path, {"location_mode": "any", "daily_target": 12})
        self.step("init")
        saved = self.state
        write_json(profile_path, {"location_mode": "any"})
        self.assertEqual("confirm", self.step("resume")["next"])
        self.assertEqual((saved["session_id"], 12), (self.state["session_id"], self.state["daily_target"]))

    def test_html_shows_unfinished_search_scope_and_escapes_transition_evidence(self):
        import tiers
        from reporting import _cross_page
        plan = tiers.new([FIRST, LATER], [QUERY, "unopened"], adaptive=True, include_recommendation=False)
        plan.update(discovery_policy={"switch_when": "fixture"},
                    condition_events=[{"action": "switch", "keyword": QUERY, "reason": "<observed>",
                                       "counts": {"no_new_top": 1}, "ready_by_tier": {FIRST: 0}}],
                    parked_sources={QUERY: {"phase": "queue", "progress": {
                        "queue": [{"jobId": "remaining"}], "jd_batch_reviews": {}}}})
        html = _cross_page({"cross_page": plan, "page": {"page_type": "search", "current_keyword": QUERY}})
        self.assertNotIn("推荐页", html)
        self.assertNotIn("已核实页尾", html)
        for field in ("待处理 1 个岗位", "尚未打开", "按条件换词", "&lt;observed&gt;"):
            self.assertIn(field, html)

    def review_card(self, key):
        result = self.step("read")
        if key in self.site.errors:
            self.assertEqual("incomplete", result["status"])
            return
        self.assertEqual(key, result["job"]["jobId"])
        self.assertEqual(result["job"]["source_url"], self.state["target_page"]["url"])
        self.assertIn(DUTIES, result["job"]["jd_text"])
        self.assertIn(PAY, result["job"]["jd_text"])
        write_json(self.root / "proposal.json", self.approval(key))
        self.step("write-decision", "--decision-file", str(self.root / "proposal.json"))
        self.step("decide")

    @staticmethod
    def approval(key):
        classification = FIRST if key == "late-card" else LATER
        return {"decision": "APPROVE", "jobId": key, "reason": DUTIES, "tier": classification,
                "priority": 1, "sub": {"function": {"verdict": "PASS", "evidence": DUTIES},
                                       "direction": {"verdict": "PASS", "evidence": DUTIES},
                                       "salary": {"verdict": "PASS", "evidence": PAY}}}

    def review(self, expected):
        self.step("next-batch")
        self.step("build-queue")
        for key in expected:
            self.review_card(key)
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

    def start_discovery(self, keywords, *, recommend=True):
        spec = self.plan["cross_page_priority"]
        del spec["source_strategy"]  # Exercise the default for new rounds.
        spec["keywords"] = keywords
        if not recommend:
            spec["include_recommendation"] = False
        write_json(self.criteria, self.plan)
        self.step("init", "--additional", "2", "--round-plan", str(self.criteria))
        self.criteria.unlink()

    def set_keywords(self, keywords):
        path = self.root / "pending-keywords.json"
        write_json(path, keywords)
        return self.step("set-keywords", "--keywords-file", str(path))

    def opened(self):
        return [keyword for event, keyword, _ in self.site.events if event == "open"]

    def test_search_first_revises_pending_terms_and_waits_for_global_review(self):
        self.site.pages[QUERY] = ["early-card", "pending-card"]
        revised = "refined-fixture"
        deferred = "later-fixture"
        self.site.pages[revised] = ["early-card", "late-card"]
        self.site.pages[deferred] = ["late-card"]
        self.start_discovery([QUERY, deferred, "unused-fixture"])
        self.assertEqual([QUERY], self.opened())
        self.assertEqual(self.site.url(QUERY, self.filters["search"]), self.state["target_page"]["url"])
        self.step("next-batch")
        self.step("build-queue")
        self.review_card("early-card")
        judgment = self.step("read")
        self.assertEqual("pending-card", judgment["job"]["jobId"])
        draft, jd = Path(judgment["decision_file"]), Path(judgment["jd_file"])
        write_json(draft, self.approval("pending-card"))
        before_edit = (draft.read_bytes(), jd.read_bytes())
        with self.assertRaises(ValueError):
            self.set_keywords([QUERY])
        self.set_keywords([revised, deferred])
        self.assertEqual(before_edit, (draft.read_bytes(), jd.read_bytes()))
        self.step("decide")  # Consume the preserved decision directly.
        self.step("resume")
        self.assertEqual([QUERY], self.opened())
        self.step("next-batch")
        self.step("evolve")
        self.assertEqual([QUERY, revised], self.opened())
        self.review(["late-card"])
        # Even a reviewed higher-tier match cannot be released yet.
        with self.assertRaises(ValueError):
            self.step("seal-discovery")
        self.step("evolve")
        self.review([])
        self.step("evolve")
        self.assertEqual([QUERY, revised, deferred, ""], self.opened())
        self.assertEqual(self.site.url(None, self.filters["recommend"]), self.state["target_page"]["url"])
        self.review(["spare-card"])
        self.assertEqual(["early-card", "pending-card", "late-card", "spare-card"],
                         [key for action, key, _ in self.site.events if action == "read"])
        self.assertEqual("tier_discovery", self.state["phase"])
        results = self.step("status")["cross_page_priority"]["source_results"]
        self.assertEqual({QUERY: 2, revised: 1, deferred: 0, "": 1},
                         {row["keyword"]: row["reviewed"] for row in results})
        self.assertEqual({revised: 1}, {row["keyword"]: row["tier_matches"][FIRST] for row in results
                                         if row["tier_matches"].get(FIRST)})
        self.assertEqual([], self.contacts())
        self.step("seal-discovery")
        self.site.weak_receipts.add("late-card")
        self.send("late-card")
        self.assertEqual("tier_hold", self.state["phase"])
        self.step("resume")
        self.assertEqual([("late-card", 2)], self.contacts())
        self.step("reconcile", "--job-id", "late-card", "--outcome", "success", "--reason", "Synthetic receipt verified")
        self.step("resume")
        self.send("early-card")
        self.assertEqual([("late-card", 2), ("early-card", 1)], self.contacts())
        self.assertEqual(0, self.step("status")["remaining"])

    def test_yields_unfinished_recommendation_and_restores_original_filtered_tab(self):
        self.batch_size = 1
        self.site.pages[""] = ["spare-card"]
        self.site.more_pages.add("")
        self.start_discovery([])
        rec = self.state["target_page"]
        self.step("next-batch")
        self.step("build-queue")
        with self.assertRaises(ValueError):
            self.step("evolve")
        self.review_card("spare-card")
        self.step("next-batch")  # Verify the loaded window, which is not the end of the page.
        self.set_keywords([QUERY])
        self.site.manual_filter.add(QUERY)
        self.assertEqual("page_filter_unverified", self.step("evolve")["code"])
        pending_tab = self.state["pending_page"]["filter_page"]["tabId"]
        self.assertEqual([""], list(self.state["cross_page"]["parked_sources"]))
        self.site.manual_filter.clear()
        self.step("resume")
        self.assertEqual(pending_tab, self.state["target_page"]["tab_id"])
        self.assertEqual(["", QUERY], self.opened())
        self.assertNotIn("", self.state["cross_page"]["finished_pages"])
        self.assertEqual([], self.contacts())
        self.review(["early-card", "late-card"])
        with self.assertRaises(ValueError):
            self.step("seal-discovery")
        self.site.more_pages.remove("")
        self.site.pages[""].append("remaining-card")
        self.step("evolve")
        self.assertEqual((rec["tab_id"], rec["url"]),
                         (self.state["target_page"]["tab_id"], self.state["target_page"]["url"]))
        self.assertEqual(["", QUERY], self.opened())
        self.review(["remaining-card"])
        self.assertEqual(1, sum(action == "read" and key == "spare-card" for action, key, _ in self.site.events))
        self.assertEqual("tier_discovery", self.state["phase"])
        self.assertEqual([], self.contacts())

    def test_resume_reopens_pending_filter_without_losing_the_search_plan(self):
        self.site.manual_filter.add(QUERY)
        self.start_discovery([QUERY], recommend=False)
        old = self.state["pending_page"]["filter_page"]["tabId"]
        del self.site.tabs[old]
        self.site.manual_filter.clear()
        self.step("resume")
        new = self.state["tab_id"]
        self.assertNotEqual(old, new)
        self.assertEqual(QUERY, self.state["target_page"]["keyword"])
        self.assertEqual(self.filters["search"], self.state["target_page"]["applied_filters"])
        self.assertIn(("reopen", old, new), self.site.events)
        self.step("next-batch")
        self.step("build-queue")
        self.assertIn(DUTIES, self.step("read")["job"]["jd_text"])
        self.assertEqual([], self.contacts())

    def test_resume_reopens_bound_source_and_rereads_instead_of_using_stale_approval(self):
        self.start()
        self.step("next-batch")
        self.step("build-queue")
        self.review_card("early-card")
        self.step("read")
        path = self.root / "second.json"
        write_json(path, self.approval("spare-card"))
        self.step("write-decision", "--decision-file", str(path))
        self.assertEqual("decide", self.state["phase"])
        old = self.state["tab_id"]
        del self.site.tabs[old]
        self.assertEqual("stale_page", self.step("decide")["code"])
        self.site.manual_filter.add("")
        self.assertEqual("page_filter_unverified", self.step("resume")["code"])
        self.assertEqual(old, self.state["tab_id"])
        self.assertIn(str(old), self.state["reopening_sources"])
        self.site.manual_filter.clear()
        self.assertEqual("read --index 2", self.step("resume")["next"])
        state = self.state
        new = state["tab_id"]
        self.assertNotEqual(old, new)
        self.assertEqual("queue", state["phase"])
        self.assertIsNone(state["decision"])
        self.assertIsNone(state["current_jd"])
        candidate = state["cross_page"]["candidates"]["early-card"]
        for row in (state["queue"][1], candidate, candidate["jd"], candidate["job"]):
            self.assertEqual((old, new), (row["original_source_tab_id"], row["source_tab_id"]))
        self.assertEqual("spare-card", self.step("read")["job"]["jobId"])
        self.assertEqual([("reopen", old, new)], [event for event in self.site.events if event[0] == "reopen"])
        self.assertEqual([], self.contacts())

    def test_search_only_can_extend_discovery_and_cannot_seal_a_blocked_filter(self):
        self.site.manual_filter.add(QUERY)
        self.start_discovery([QUERY], recommend=False)
        self.assertEqual("page_filter_unverified", self.state["stop_reason"])
        held_tab = self.state["pending_page"]["filter_page"]["tabId"]
        with self.assertRaises(ValueError):
            self.step("seal-discovery")
        self.assertEqual([], self.contacts())
        self.site.manual_filter.clear()
        self.step("resume")
        self.assertEqual(held_tab, self.state["target_page"]["tab_id"])
        self.review(["early-card", "late-card"])
        self.assertEqual("tier_discovery", self.state["phase"])
        supplemental = "follow-up-fixture"
        self.site.pages[supplemental] = ["blocked-card"]
        self.site.errors["blocked-card"] = "job_identity_unverified"
        self.set_keywords([supplemental])
        self.step("evolve")
        self.review(["blocked-card"])
        results = self.step("status")["cross_page_priority"]["source_results"]
        self.assertEqual({QUERY: 0, supplemental: 1}, {row["keyword"]: row["incomplete"] for row in results})
        self.step("seal-discovery")
        self.send("late-card")
        self.assertEqual("tier_hold", self.state["phase"])
        self.assertIn("blocked-card", str(self.state["cross_page"]["blockers"]))
        self.assertEqual([QUERY, supplemental], self.opened())
        self.assertEqual([("late-card", held_tab)], self.contacts())

    def test_old_recommendation_checkpoint_resumes_with_its_original_source_order(self):
        self.start()
        cp = Checkpoint(self.root)
        del cp.state["round_plan"]["cross_page_priority"]["source_strategy"]
        # These are the exact cross-page fields persisted before adaptive discovery.
        keys = ("tiers", "keywords", "finished_pages", "candidates", "unread", "conflicts", "current_tier", "blockers")
        cp.state["cross_page"] = {key: cp.state["cross_page"][key] for key in keys}
        cp.save()
        self.step("resume")
        self.review(["early-card", "spare-card"])
        self.step("evolve")
        self.review(["late-card"])
        self.assertEqual(["", QUERY], self.opened())
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.assertEqual("late-card", self.state["queue"][0]["jobId"])

    def test_search_only_round_waits_for_a_seed_instead_of_sealing_an_empty_scope(self):
        self.start_discovery([], recommend=False)
        self.assertEqual([], self.opened())
        self.assertEqual("tier_discovery", self.state["phase"])
        with self.assertRaises(ValueError):
            self.step("seal-discovery")
        self.step("resume")
        self.set_keywords([QUERY])
        self.step("evolve")
        self.assertEqual([QUERY], self.opened())
        self.assertEqual(self.site.url(QUERY, self.filters["search"]), self.state["target_page"]["url"])

    def test_final_filtered_lists_are_bound_before_reading_and_high_tier_is_delivered_first(self):
        self.inspect_pages()
        self.send("late-card")
        self.send("early-card")
        self.assertEqual([("late-card", 2), ("early-card", 1)], self.contacts())
        self.assertIn(("return", 1, ""), self.site.events)
        self.assertEqual(0, self.step("status")["remaining"])
        self.assertEqual(len(self.contacts()), Ledger(self.root).confirmed_round_success(self.state["round_id"]))

    def test_unclear_platform_button_skips_without_contact_and_next_job_still_sends(self):
        self.inspect_pages()
        original = OfflineDriver.deliver
        def guard(driver, job, jd):
            if job["jobId"] == "late-card":
                err = BrowserError("contact_state_unverified", "Fixture conflicting platform labels")
                err.attempted = False
                raise err
            return original(driver, job, jd)
        with patch.object(OfflineDriver, "deliver", guard):
            self.send("late-card")
            self.assertFalse(self.contacts())
            self.assertEqual("contact_unverified",self.state["cross_page"]["candidates"]["late-card"]["status"])
            self.assertEqual(0,Ledger(self.root).confirmed_round_success(self.state["round_id"]))
            self.send("early-card")
            self.assertEqual([("early-card",1)],self.contacts())

    def test_page_filters_alone_keep_full_review_and_normal_keyword_steps(self):
        write_json(self.criteria, {"page_filters": self.filters})
        self.site.pages[""] = []
        self.step("init", "--round-plan", str(self.criteria))
        self.criteria.unlink()
        state = self.state
        self.assertEqual("full_jd_first", state["screening_mode"])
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

    def test_stalled_keyword_is_resumable_while_other_keywords_keep_their_review_order(self):
        self.site.pages = {QUERY: ["shared"], "second": ["shared", "late-card"]}
        self.site.verified_end = False
        self.start_discovery([QUERY, "second"], recommend=False)
        original = self.state["target_page"]
        self.review(["shared"])
        self.assertEqual("tier_next_page", self.state["phase"])
        before = self.state["cross_page"]["candidates"]["shared"]
        coverage = self.step("status")["cross_page_priority"]
        self.assertEqual([], coverage["finished_pages"])
        parked = next(item for item in coverage["unfinished_sources"] if item["keyword"] == QUERY)
        self.assertIn("Synthetic scroll budget", parked["reason"])
        self.assertFalse(self.state["page"]["keyword_runs"][0]["exhausted"])

        self.step("resume")
        self.step("evolve")
        self.site.verified_end = True
        self.review(["late-card"])
        self.assertEqual(["second"], self.state["cross_page"]["finished_pages"])
        self.assertEqual(before, self.state["cross_page"]["candidates"]["shared"])
        self.assertEqual("tier_discovery", self.state["phase"])
        with self.assertRaises(ValueError):
            self.step("seal-discovery")

        self.site.pages[QUERY].append("newly-visible")
        self.step("revisit-source", "--keyword", QUERY, "--reason", "Another result appeared on the original list.")
        self.assertEqual(original, self.state["target_page"])
        self.review(["newly-visible"])
        self.assertEqual(["second", QUERY], self.state["cross_page"]["finished_pages"])
        self.assertTrue(self.state["page"]["keyword_runs"][0]["exhausted"])
        self.assertEqual(["shared", "late-card", "newly-visible"],
                         [key for op, key, _ in self.site.events if op == "read"])
        self.step("seal-discovery")
        self.assertEqual("late-card", self.state["queue"][0]["jobId"])
        self.assertEqual([], self.contacts())

    def test_resume_of_legacy_fixed_keyword_coverage_hold_switches_and_keeps_approved_jobs(self):
        self.plan["cross_page_priority"].update(include_recommendation=False, keywords=[QUERY, "second"])
        write_json(self.criteria, self.plan)
        self.site.pages = {QUERY: ["earlier"], "second": ["later"]}
        self.step("init", "--additional", "1", "--round-plan", str(self.criteria))
        self.step("next-batch")
        self.step("build-queue")
        self.review_card("earlier")
        # 1.10.0 stored this state after checking the mounted window without a verified end.
        checkpoint = Checkpoint(self.root)
        saved = checkpoint.state
        saved["page"].pop("source_number", None)
        saved.update(phase="tier_hold", jd_batch_stage="coverage_hold", next_index=0, current_index=0)
        reason = "连续滚动没有新增"
        saved["batch"].update(exhausted=True, exhaust_verified=False, exhaust_reason=reason,
                              stable=3, total_scrolls=8, review_position=20)
        saved["cross_page"]["blockers"] = [{"kind": "page", "keyword": QUERY, "reason": reason}]
        checkpoint.save()
        candidate = saved["cross_page"]["candidates"]["earlier"]

        resumed = self.step("resume")
        self.assertEqual("tier_next_page", resumed["phase"])
        self.assertEqual([], self.state["cross_page"]["finished_pages"])
        self.assertEqual(candidate, self.state["cross_page"]["candidates"]["earlier"])
        self.step("resume")
        events = self.state["cross_page"]["condition_events"]
        self.assertEqual([("defer_coverage", reason)], [(event["action"], event["reason"]) for event in events])
        self.step("evolve")
        self.review(["later"])
        self.assertEqual(["second"], self.state["cross_page"]["finished_pages"])
        self.assertNotEqual("delivery", self.state["jd_batch_stage"])
        self.site.pages[QUERY].append("on-revisit")
        self.step("revisit-source", "--keyword", QUERY, "--reason", "New results appeared.")
        resumed_batch = self.state["batch"]
        self.assertEqual((8, 8, 20), (resumed_batch["scroll_budget_start"], resumed_batch["total_scrolls"],
                                      resumed_batch["review_position"]))
        self.review(["on-revisit"])
        self.assertEqual("delivery", self.state["jd_batch_stage"])
        self.assertEqual([], self.contacts())

    def test_unverified_end_keeps_an_ordinary_keyword_run_incomplete(self):
        write_json(self.criteria, {"page_filters": self.filters})
        self.site.pages = {"": [], QUERY: []}
        self.step("init", "--round-plan", str(self.criteria))
        self.step("next-batch")
        self.step("evolve")
        self.step("navigate-search", "--keyword", QUERY)
        self.site.verified_end = False
        self.step("next-batch")
        self.assertEqual("evolve", self.state["phase"])
        self.assertFalse(self.state["page"]["keyword_runs"][0]["exhausted"])
        self.assertEqual([], self.contacts())

    def test_single_reader_without_tiers_releases_the_previous_recommendation(self):
        self.site.pages = {"": [], QUERY: []}
        write_json(self.criteria, {"page_filters": self.filters})
        original_open = OfflineDriver.open
        closed = []
        def open_owned(driver, *args, **kwargs):
            info = original_open(driver, *args, **kwargs)
            driver.created_tab_id = info["tabId"]
            return info
        def close(driver, source, account, *, release_current):
            self.assertEqual(self.state["target_page"]["tab_id"], driver.tab_id)
            self.assertTrue(release_current)
            self.assertEqual(driver.tab_id, source["tab_id"])
            self.assertEqual(self.state["session_id"], source["created_in_round"])
            self.assertEqual(source["saved_progress"]["seen_ids"], [])
            self.assertEqual(self.state["source_tabs"][str(source["tab_id"])]["saved_progress"], source["saved_progress"])
            closed.append(source["tab_id"])
            del self.site.tabs[source["tab_id"]]
            return True
        with patch.object(OfflineDriver, "open", open_owned), patch.object(OfflineDriver, "close_idle_source", close, create=True):
            self.step("init", "--round-plan", str(self.criteria))
            first = self.state["tab_id"]
            self.step("next-batch")
            self.step("evolve")
            self.step("navigate-search", "--keyword", QUERY)
            self.assertEqual([first], closed)
            self.assertTrue(self.state["source_tabs"][str(first)]["released"])

    def test_switch_closes_before_filtering_and_reordered_source_requires_original_id(self):
        # Capture closure at the bridge boundary, after reloading the actual checkpoint.
        self.site.pages.update({QUERY: ["rejected-card"], "second": ["rejected-card", "late-card"], "third": ["low-card"]})
        self.site.closed = []
        original_open = OfflineDriver.open

        def open_owned(driver, *args, **kwargs):
            on_pending = driver.on_filter_pending
            if on_pending:
                driver.on_filter_pending = lambda marker: on_pending(dict(marker, created=True))
            result = original_open(driver, *args, **kwargs)
            driver.created_tab_id = result["tabId"]
            return result

        def close_unused(driver, source, account, *, release_current=False):
            persisted = self.state
            self.assertIn(source["keyword"], persisted["cross_page"]["finished_pages"])
            self.assertEqual(driver.tab_id, persisted["target_page"]["tab_id"])
            if release_current:
                self.assertEqual(driver.tab_id, source["tab_id"])
            self.assertEqual("fixture-user", account)
            self.site.closed.append(source["tab_id"])
            del self.site.tabs[source["tab_id"]]
            return True

        with patch.object(OfflineDriver, "open", open_owned), patch.object(
                OfflineDriver, "close_idle_source", close_unused, create=True):
            self.start_discovery([QUERY, "second", "third"], recommend=False)
            first = self.state["tab_id"]
            self.step("next-batch")
            self.step("build-queue")
            self.step("read")
            decision = dict(self.approval("rejected-card"), decision="REJECT")
            path = self.root / "decline.json"
            write_json(path, decision)
            self.step("write-decision", "--decision-file", str(path))
            self.step("decide")
            self.step("next-batch")
            self.site.manual_filter.add("second")
            self.assertEqual("page_filter_unverified", self.step("evolve")["code"])
            self.assertEqual([first], self.site.closed)
            self.site.manual_filter.clear()
            self.step("resume")
            self.assertEqual([first], self.site.closed)
            self.assertTrue(self.state["source_tabs"][str(first)]["released"])
            second = self.state["tab_id"]
            self.review(["late-card"])  # The original rejection still deduplicates.
            self.site.tabs[second]["mounted_ids"] = list(self.site.pages["second"])
            self.step("evolve")
            self.assertEqual([first, second], self.site.closed)
            # A fresh visit to the very same search URL now has different first-page results.
            self.site.pages["second"] = ["replacement-card"]
            self.review(["low-card"])
            self.step("seal-discovery")
            result = self.step("read")
            self.assertEqual(("late-card", "incomplete"), (result["jobId"], result["status"]))
            self.assertTrue(any(event[:2] == ("reopen", second) for event in self.site.events))
            self.assertEqual("ready", self.state["cross_page"]["candidates"]["low-card"]["status"])
            self.assertEqual([], self.contacts())

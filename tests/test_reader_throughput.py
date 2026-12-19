"""Offline coverage for selective live reads and evidence-only source feedback."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import parallel_coordinator as pages
import parallel_lanes as readers
from browser import BrowserError, MissingCardError
from test_full_jd_browser import URL, ReviewTab, card


class ReaderThroughput(unittest.TestCase):
    def test_resumed_reader_releases_only_proven_absences_and_reads_current_window(self):
        def saved(key, position=0):
            return dict(card(key), source_tab_id=42, source_position=position)

        originals = [saved("gone"), saved("other-gone"), saved("mounted"), saved("next-window", 1)]
        lane = dict(keyword="", target=dict(url=URL, tab_id=42), pending=deepcopy(originals),
                    seen_ids=[j["jobId"] for j in originals])
        # The focused DOM query returns full card fields only for matching IDs or titles.
        tab = ReviewTab([{"jobs":[card("mounted")], "mounted_ids":["mounted"], "total_rows":1}])
        self.enter_reader(tab)
        params = dict(profile={}, plan={"cross_page_priority":{"recommendation_only":True}},
                      filters=[], account="fixture", session="s", round_id="r")
        result = readers.advance_lane(lane, **params)
        self.assertEqual(("incomplete", "stale_job"), (result["kind"], result["code"]))
        self.assertEqual([originals[1]], result["missing_jobs"])
        self.assertEqual(originals[2:], lane["pending"])
        self.assertEqual(["cards"], tab.actions)
        self.assertEqual("mounted", readers.advance_lane(lane, **params)["jd"]["jobId"])
        self.assertNotIn("restore_list", tab.actions)
        # Only a real later sighting on this page reactivates the incomplete review.
        lane["pending"].clear()
        reviews = {j["jobId"]: dict(status="incomplete", reason=MissingCardError.absent) for j in originals[:2]}
        tab.windows = [{"jobs":[card("gone"), card("fresh")]}]
        self.assertEqual("window", readers.advance_lane(lane, reviews=reviews, **params)["kind"])
        self.assertEqual(["gone", "fresh"], [j["jobId"] for j in lane["pending"]])
        self.assertEqual(1, lane["seen_ids"].count("gone"))

    def old_recommendation(self, keyword=""):
        source = dict(url=URL, tab_id=42)
        pending = [dict(card(jid), source_tab_id=42, source_position=1900)
                   for jid in ("first", "second", "reappears", "unseen")]
        scope = {"recommendation_only": True, "recommendation_pages": 2}
        lane = dict(keyword=keyword, status="active", target=source, pending=pending,
                    seen_ids=[j["jobId"] for j in pending], batch={"review_position": 0})
        params = dict(profile={}, plan={"cross_page_priority":scope}, filters=[], account="fixture",
                      session="s", round_id="r")
        return lane, scope, params

    def test_two_same_tab_absences_without_missing_jobs_choose_a_fresh_window(self):
        lane, scope, params = self.old_recommendation()
        # The live list clamps restoration to a different position. This
        # produces two real absent results without the old exact-window proof.
        tab = ReviewTab([{"jobs":[card("reappears"), card("new")], "mounted_ids":["reappears", "new"]}])
        original = tab._op

        def clamped(name, arg=None):
            if name == "restore_list":
                tab.actions.append(name)
                return {}
            return original(name, arg)

        tab._op = clamped
        self.enter_reader(tab)
        initial = deepcopy(lane["pending"])
        for old in initial[:2]:
            result = readers.advance_lane(lane, **params)
            self.assertEqual(("incomplete", "stale_job"), (result["kind"], result["code"]))
            self.assertEqual(old, result["job"])
            self.assertNotIn("missing_jobs", result)
        state = {"cross_page":scope, "parallel":{"lanes":{"":lane}}}
        self.assertTrue(readers.prepare_reader_work(lane, state, {}))
        self.assertIsNone(readers.claim_card(lane))
        tab.actions.clear()
        self.assertEqual("window", readers.advance_lane(lane, **params)["kind"])
        self.assertEqual(["cards"], tab.actions)
        self.assertEqual(["reappears", "new"], [c["jobId"] for c in lane["pending"]])
        self.assertEqual({"unseen":initial[-1]}, lane["stale_buffer"]["held"])
        self.assertEqual(1, lane["seen_ids"].count("reappears"))
        self.assertEqual("reappears", readers.advance_lane(lane, **params)["jd"]["jobId"])
        self.assertEqual("new", readers.advance_lane(lane, **params)["jd"]["jobId"])
        tab.windows = [{"jobs":[card("unseen")]}]
        self.assertEqual("window", readers.advance_lane(lane, **params)["kind"])
        self.assertEqual(["unseen"], [c["jobId"] for c in lane["pending"]])
        self.assertFalse(lane["stale_buffer"]["held"])
        self.assertEqual(1, lane["seen_ids"].count("unseen"))
        self.assertFalse({"begin", "send", "close_tab", "open"} & set(tab.actions))

    def test_old_checkpoint_exhausts_at_existing_boundary_without_rejecting_held_cards(self):
        lane, scope, params = self.old_recommendation()
        lane["reader_events"] = {"incomplete": 6}
        initial = deepcopy(lane["pending"])
        tab = ReviewTab([{"jobs":[card("seen-already")]}])
        tab.timing["stable_threshold"] = 2
        lane["seen_ids"].append("seen-already")
        self.enter_reader(tab)
        # An approval on a different page and any existing final delivery
        # evidence are not revoked by a target's stale window.
        reviews = {"first": {"status":"approved"}, "seen-already":{"status":"duplicate"}}
        trusted = deepcopy(reviews)
        result = readers.advance_lane(lane, reviews=reviews, **params)
        self.assertEqual(("parked", "coverage_unverified"), (result["kind"], result["code"]))
        self.assertIsInstance(result["guarded_park_time"], float)
        self.assertNotIn("job", result)
        self.assertNotIn("missing_jobs", result)
        self.assertEqual(trusted, reviews)
        self.assertEqual(dict((c["jobId"], c) for c in initial), lane["stale_buffer"]["held"])
        self.assertFalse(lane["pending"])
        self.assertEqual(["cards", "scroll", "cards", "scroll", "cards"], tab.actions)
        with patch.object(pages, "_merge"):
            flow = SimpleNamespace(s={"parallel":{"lanes":{"":dict(lane,status="active")}},
                                     "total_new_all":0,"total_scrolls_all":0,"total_batches_all":0}, ledger=Mock())
            pages.accept_observation(flow, "", lane, result)
            flow.ledger.cache_surface.assert_not_called()

    def test_bad_account_unloaded_list_and_real_safety_stop_leave_stale_buffer_intact(self):
        lane, scope, params = self.old_recommendation()
        lane["reader_events"] = {"incomplete":6}
        tab = ReviewTab([{"jobs":[card("new")]}])
        self.enter_reader(tab)
        for code in ("account_unverified", "empty_list", "comm_limit", "daily_limit", "risk_control"):
            with self.subTest(code=code):
                snapshot = deepcopy(lane)
                before = deepcopy(snapshot["pending"])
                with patch.object(tab, "_op", side_effect=BrowserError(code, "Fixture actual guard")):
                    if code in {"account_unverified", "empty_list"}:
                        out = readers.advance_lane(snapshot, **params)
                        self.assertEqual(("parked", code), (out["kind"], out["code"]))
                    else:
                        with self.assertRaises(BrowserError) as caught:
                            readers.advance_lane(snapshot, **params)
                        self.assertEqual(code, caught.exception.code)
                self.assertEqual(before, snapshot["pending"])
                self.assertNotIn("stale_buffer", snapshot)

    def test_coordinator_refresh_ticket_preserves_healthy_reader_and_delivery_state(self):
        import subagent_coordinator as native

        lane, scope, _ = self.old_recommendation("")
        lane["reader_events"] = {"incomplete":6}
        lane["agent_slot"] = 1
        other, _, _ = self.old_recommendation("@recommend/2")
        other["agent_slot"] = 2
        other["target"] = dict(other["target"], tab_id=44)
        healthy = {"slot":2, "keyword":"@recommend/2", "tab_id":44}
        wave = {"id":"test-wave", "tickets":[healthy]}
        state = {"phase":"parallel_discovery", "inflight":None, "cross_page":scope,
                 "subagent_wave":wave, "parallel":{"lanes":{"":lane,"@recommend/2":other}},
                 "round_plan":{"subagent_count":2},
                 "execution_audits":{"sent":{"verdict":"APPROVE","witness":"bound"}},
                 "jd_reviews":{"sent":{"status":"approved"}}}
        scope["candidates"] = {"sent":{"status":"confirmed"}}
        before = deepcopy(other), deepcopy(state["execution_audits"]), deepcopy(state["jd_reviews"]), deepcopy(scope)
        flow = SimpleNamespace(s=state, cp=Mock())
        with (patch.object(native, "wave_incident", return_value=None), patch.object(native, "known_agents", return_value={"1":"reader-a","2":"reader-b"}),
              patch.object(pages, "discovery_work", return_value=["","@recommend/2"]),
              patch.object(pages, "prepare_sources", return_value=[""]) as bind,
              patch.object(native.workers, "create_ticket", return_value={"slot":1,"keyword":"","tab_id":42}) as issue):
            issued, = native._renew(flow, wave)
        self.assertIs(healthy, wave["tickets"][1])
        self.assertIs(issued, wave["tickets"][0])
        self.assertNotIn("claim_card", issued)
        self.assertEqual([""], list(bind.call_args.args[1]))
        cursor = issue.call_args.kwargs["lane"]
        self.assertTrue(cursor["refresh_stale_window"])
        self.assertEqual(42, cursor["target"]["tab_id"])
        self.assertEqual(before, (other,state["execution_audits"],state["jd_reviews"],scope))
        self.assertIsNone(state["inflight"])

    def enter_reader(self, tab):
        for stub in (patch.object(readers, "_driver", return_value=tab), patch.object(readers, "_snapshot_tabs")):
            stub.start()
            self.addCleanup(stub.stop)

    def test_claimed_identical_head_stays_pending_while_second_card_can_be_read(self):
        original = {"pending": [card("same"), card("other")]}
        claimed = readers.claim_card(original)
        claimed["title"] = "  " + claimed["title"]
        lane = deepcopy(original)
        readers.prefer_unclaimed_card(lane, {"same": claimed})
        self.assertEqual(["other", "same"], [j["jobId"] for j in lane["pending"]])
        for updated in (dict(claimed, company="other"), dict(claimed, salary="different"), dict(claimed, welfare="new")):
            lane = deepcopy(original)
            readers.prefer_unclaimed_card(lane, {"same": updated})
            self.assertEqual(original, lane)
        for lane in ({"pending": [card("same")]}, dict(original, force_full_ids=["same"])):
            before = deepcopy(lane)
            readers.prefer_unclaimed_card(lane, {"same": claimed})
            self.assertEqual(before, lane)

    def test_targeted_card_read_has_one_guarded_dom_pass_and_keeps_other_namesakes(self):
        tab = ReviewTab([{"jobs": [card("same"), card("other")]}])
        with patch.object(tab, "_op", wraps=tab._op) as op:
            tab.align_card(card("same"))
        self.assertEqual(["cards"], tab.actions)
        self.assertEqual({"focusTitle": "Fixture same", "focusId": "same"}, op.call_args.args[1])
        with patch.object(tab, "_op", return_value={"account_name": "another", "jobs": [card("same")]}):
            with self.assertRaises(BrowserError) as caught:
                tab.align_card(card("same"))
            self.assertEqual("account_mismatch", caught.exception.code)

    def test_source_yield_attributes_only_reviewed_evidence_to_its_source(self):
        kw1, kw2 = "source one", "source two"
        state = {"parallel": {"lanes": {kw1: {"seen_ids": ["one", "overlap", "pending"]},
                                       kw2: {"seen_ids": ["two", "overlap"]}}},
                 "cross_page": {"tiers": ["priority"], "candidates": {"one": {"tier": "priority"}},
                                "conflicts": {"pending": []}},
                 "jd_reviews": {key: {"status": status, "review_source": {"keyword": kw, "job": {"company": firm}}}
                                for key, status, kw, firm in [("one", "approved", kw1, "Actual employer"),
                                                             ("overlap", "rejected", kw1, "Another employer"),
                                                             ("two", "incomplete", kw2, "Actual employer"),
                                                             ("pending", "rejected", kw1, "Uncertain employer")]}}
        first, second = pages.source_yields(state)
        self.assertEqual((2, 2, 1, 1), (first["reviewed"], first["distinct_reviewed_employers"],
                                          first["overlap_ids"], first["tier_matches"]["priority"]))
        self.assertEqual((0, 1), (second["reviewed"], second["overlap_ids"]))

    def test_cached_surfaces_append_once_per_observation_and_keep_changes(self):
        job = card("same")
        loaded = dict(keyword="example", seen_ids=["same"], pending=[job], batch={"batch_num": 1})
        state = {"parallel": {"lanes": {"example": {"keyword": "example"}}}, "total_new_all": 0,
                 "total_scrolls_all": 0, "total_batches_all": 0}
        flow = SimpleNamespace(s=state, ledger=Mock())
        with patch.object(pages, "_merge"):
            pages.accept_observation(flow, "example", deepcopy(loaded), {"kind": "window"})
            pages.accept_observation(flow, "example", dict(loaded, pending=[]), {"kind": "jd", "job": job})
            self.assertEqual([job], flow.ledger.cache_surface.call_args.args[0])
            flow.ledger.cache_surface.assert_called_once()
            changed = dict(job, company="changed")
            pages.accept_observation(flow, "example", dict(loaded, pending=[]), {"kind": "incomplete", "job": changed})
            self.assertEqual([changed], flow.ledger.cache_surface.call_args.args[0])
            self.assertEqual(2, flow.ledger.cache_surface.call_count)

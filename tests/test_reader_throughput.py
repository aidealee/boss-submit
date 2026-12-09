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

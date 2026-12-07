"""Coverage is based on observed IDs on recommendation tabs, even if their URLs coincide."""
import unittest

import tiers
from insights import recommendation_coverage, recommendation_rotation
from reporting import _cross_page, _status
from round_plan import recommendation_keys


class RecommendationCoverage(unittest.TestCase):
    def test_ordered_gain_and_shared_ids_exclude_search_and_repeat_sightings(self):
        scope = tiers.new(["priority"], ["search"])
        scope["recommendation_pages"] = 3
        keys = recommendation_keys(scope)
        observations = [["a", "b", "b"], ["b", "c"], ["b", "c", "d"], ["d", "outside"]]
        lanes = {key: {"seen_ids": ids, "status": "active"} for key, ids in zip(keys + ["search"], observations)}
        state = {"cross_page": scope, "parallel": {"lanes": lanes}}
        counts = recommendation_coverage(state)
        self.assertEqual([2, 1, 1], [row["new_vs_previous"] for row in counts["pages"]])
        self.assertEqual([1, 0, 1], [row["exclusive"] for row in counts["pages"]])
        self.assertEqual((7, 4, 2, 2), tuple(counts[k] for k in
                         ("sum_page_ids", "unique_ids", "overlapping_ids", "extra_vs_first")))
        report = _cross_page(state)
        for n in (1, 2, 3):
            self.assertIn(f"推荐页 {n}", report)
        self.assertNotIn("@recommend/", report)
        self.assertIn("合并后共 4 个不同岗位", report)
        state["page"] = {"page_type": "recommend", "current_keyword": keys[1]}
        self.assertIn("推荐页 2", _status(state, ""))

    def test_unobserved_page_contributes_zero_and_legacy_search_is_unaffected(self):
        scope = tiers.new(["priority"], [])
        scope.update(recommendation_pages=2, recommendation_only=True)
        state = {"cross_page": scope, "parallel": {"lanes": {"": {"seen_ids": ["one"]}}}}
        self.assertEqual(0, recommendation_coverage(state)["pages"][1]["distinct"])
        self.assertIsNone(recommendation_coverage({"cross_page": tiers.new(["priority"], ["search"])}))

    def test_single_serial_recommendation_counts_live_and_parked_observations_once(self):
        scope = tiers.new(["priority"], [])
        scope.update(recommendation_only=True, parked_sources={"": {"progress": {"seen_ids": ["a", "b"]}}})
        counts = recommendation_coverage({"cross_page": scope, "seen_ids": ["b", "c"]})
        self.assertEqual((3, 3, 0), (counts["pages"][0]["distinct"], counts["unique_ids"], counts["extra_vs_first"]))

    def test_rotated_serial_sources_keep_their_own_observations(self):
        scope = tiers.new(["tier"], [])
        scope.update(recommendation_only=True, recommendation_source_count=3,
                     recommendation_successors={"": "@recommend/2", "@recommend/2": "@recommend/3"},
                     recommendation_seen_ids={"": ["first", "shared"]},
                     parked_sources={"@recommend/2": {"progress": {"seen_ids": ["second", "shared"]}}})
        state = {"cross_page": scope, "round_target": 4,
                 "page": {"page_type": "recommend", "current_keyword": "@recommend/3"},
                 "seen_ids": ["shared", "third"]}
        coverage = recommendation_coverage(state)
        self.assertEqual([2, 1, 1], [page["new_vs_previous"] for page in coverage["pages"]])
        self.assertEqual((4, 1), (coverage["unique_ids"], coverage["overlapping_ids"]))
        self.assertEqual(recommendation_rotation(state), {"used": 2, "limit": 4, "remaining": 2,
                                                         "budget_exhausted": False})
        html = _cross_page(state)
        self.assertIn("推荐页补位已用 2 次", html)
        self.assertIn("接替的推荐来源", html)
        self.assertIn("推荐页 3", _status(state, ""))
        self.assertNotIn("@recommend/", html)
        scope["deferred_keywords"] = {"@recommend/3": {"code": "coverage_unverified"}}
        self.assertEqual(["@recommend/3"], recommendation_rotation(state)["paused_without_new_ids"])
        scope["recommendation_replacement_limit"] = 1
        self.assertEqual(2, recommendation_rotation(state)["used"])
        self.assertTrue(recommendation_rotation(state)["budget_exhausted"])

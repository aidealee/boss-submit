"""Coverage is based on observed IDs on recommendation tabs, even if their URLs coincide."""
import unittest

import tiers
from insights import recommendation_coverage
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

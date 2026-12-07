"""Offline round-plan contracts use arbitrary labels unrelated to a job profile."""
import json
import tempfile
import unittest
from pathlib import Path

from round_plan import (configure_round, load_round_plan, recommendation_keys, recommendation_replacements_left,
                        reserve_recommendation, source_label, source_query, validate_round_plan)
import tiers
from scripts.serial_loop import parser


class RoundPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "round.json"
        self.tiers = ["Earlier label", "Later label"]
        self.priority = {"tiers": self.tiers, "keywords": ["Source label"]}

    def write(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8-sig")

    def args(self, *extra, step="init"):
        return parser().parse_args(["--step", step, "--round-plan", str(self.path), *extra])

    def test_filters_are_independent_on_each_page_and_snapshot_is_detached(self):
        group = "Synthetic group"
        first = {"group": group, "value": "First option", "query_key": "optionKey"}
        other = {"group": group, "value": "Other option"}
        original = {"page_filters": {"recommend": [first, other], "search": [other]}}
        self.write(original)
        args = self.args()
        saved = configure_round(args)
        self.assertEqual(original, saved)
        self.path.unlink()
        self.assertEqual(original, validate_round_plan(saved))

    def test_priority_requires_agents_order_and_a_positive_round_goal(self):
        payload = {"cross_page_priority": self.priority}
        self.write(payload)
        args = self.args("--additional", str(len(self.tiers)))
        self.assertEqual(payload, configure_round(args))
        for options in ((), ("--additional", "0")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                configure_round(self.args(*options))
        only_recommend = {"cross_page_priority": {"tiers": self.tiers, "keywords": []}}
        self.assertEqual(only_recommend, validate_round_plan(only_recommend))

    def test_invalid_and_ambiguous_plans_fail_before_initialization(self):
        for value in ({"page_filter": {}}, {"page_filters": {"other": []}}, {"page_filters": {"search": {}}},
                      {"cross_page_priority": {"tiers": self.tiers}},
                      {"cross_page_priority": {"tiers": [], "keywords": []}},
                      {"cross_page_priority": {"tiers": ["Label", " Label "], "keywords": []}},
                      {"cross_page_priority": {"tiers": ["Label"], "keywords": [False]}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_round_plan(value)
        for key in ("query", "CITY", "securityId", "a&b", "a=b"):
            condition = {"group": "Synthetic group", "value": "Synthetic option", "query_key": key}
            with self.subTest(query_key=key), self.assertRaises(ValueError):
                validate_round_plan({"page_filters": {"search": [condition]}})
        self.path.write_text('{"page_filters": {}, "page_filters": {}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重复字段"):
            load_round_plan(self.path)

    def test_invalid_source_strategy_or_non_boolean_supplement_cannot_change_coverage(self):
        for fields in ({"source_strategy": "typo"}, {"include_recommendation": "false"},
                       {"include_recommendation": 1}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                validate_round_plan({"cross_page_priority": {**self.priority, **fields}})

    def test_independent_recommendation_sources_use_declared_count_and_no_browser_query(self):
        filters = {"recommend": [{"group": "Profile", "value": "Selected intention"},
                                 {"group": "Type", "value": "Selected type"}]}
        for n in (1, 2, 4):
            with self.subTest(n=n):
                plan = validate_round_plan({"subagent_count": n, "page_filters": filters,
                                            "cross_page_priority": {"recommendation_only": True}})
                self.assertEqual(plan, validate_round_plan(plan))
                cross = tiers.from_scope(plan["cross_page_priority"])
                self.assertFalse(tiers.adaptive({"cross_page": cross}))
                keys = recommendation_keys(cross)
                self.assertEqual(["", *(f"@recommend/{i}" for i in range(2, n + 1))], keys)
                self.assertEqual(keys, recommendation_keys(plan))
                self.assertEqual(n, len(set(keys)))
                self.assertTrue(all(source_query(key, plan) is None for key in keys))
                self.assertEqual(f"推荐页 {n}", source_label(keys[-1], cross))
                self.assertEqual([], cross["keywords"])

    def test_search_labels_remain_searches_and_mixed_sources_have_stable_order(self):
        filters = {"recommend": [{"group": "Example", "value": "Value"}]}
        old = validate_round_plan({"subagent_count": 1, "cross_page_priority": {"keywords": ["@recommend/2"]}})
        self.assertEqual("@recommend/2", source_query("@recommend/2", old))
        scope = {"keywords": ["term"], "recommendation_pages": 2}
        plan = validate_round_plan({"subagent_count": 3, "page_filters": filters, "cross_page_priority": scope})
        cross = tiers.from_scope(plan["cross_page_priority"])
        state = {"cross_page": cross, "phase": "opening"}
        self.assertEqual("term", tiers.next_source(state))
        cross["finished_pages"].append("term")
        self.assertEqual("", tiers.next_source(state))
        self.assertEqual("@recommend/2", tiers.next_source(state, exclude=""))
        with self.assertRaisesRegex(ValueError, "重名"):
            tiers.set_pending_keywords(state, ["@recommend/2"])

    def test_replacement_keys_are_runtime_only_and_do_not_change_mixed_search_routing(self):
        scope = {"recommendation_only": True, "recommendation_pages": 2, "tiers": ["first"], "keywords": []}
        live = tiers.from_scope(scope)
        self.assertEqual(4, recommendation_replacements_left(live, 4))
        key = reserve_recommendation(live, 4)
        self.assertEqual("@recommend/3", key)
        self.assertIsNone(source_query(key, {"cross_page_priority": scope}))
        self.assertEqual(key, source_query(key, {"recommendation_pages": 2}))
        self.assertNotIn(key, recommendation_keys(scope))
        self.assertIn(key, recommendation_keys(live))
        self.assertEqual(3, recommendation_replacements_left(live, 4))
        for invalid in ("@recommend/01", "@recommend/1", "@recommend/-2", "@recommend/3a"):
            self.assertEqual(invalid, source_query(invalid, scope))

    def test_recommendation_plan_fails_closed_on_conflicting_sources_or_missing_filters(self):
        filters = {"recommend": [{"group": "Example", "value": "Value"}]}
        for spec in ({"recommendation_pages": 0}, {"recommendation_pages": 3}, {"recommendation_pages": True},
                     {"recommendation_pages": 2, "keywords": ["@recommend/2"]},
                     {"recommendation_only": True, "keywords": ["term"]},
                     {"recommendation_only": True, "include_recommendation": False},
                     {"recommendation_only": True, "recommendation_pages": 1},
                     {"recommendation_only": True, "switch_when": "criterion"},
                     {"recommendation_replacement_limit": 2},
                     {"recommendation_only": True, "recommendation_replacement_limit": -1},
                     {"recommendation_only": True, "recommendation_replacement_limit": True}):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                validate_round_plan({"subagent_count": 2, "page_filters": filters, "cross_page_priority": spec})
        with self.assertRaisesRegex(ValueError, "page_filters.recommend"):
            validate_round_plan({"subagent_count": 2, "cross_page_priority": {"recommendation_only": True}})
        scope = {"recommendation_only": True, "source_strategy": "adaptive"}
        plan = validate_round_plan({"subagent_count": 2, "page_filters": filters, "cross_page_priority": scope})
        with self.assertRaisesRegex(ValueError, "只刷推荐页"):
            tiers.set_pending_keywords({"cross_page": tiers.from_scope(plan["cross_page_priority"]), "phase": "opening"}, ["term"])

    def test_omitted_plan_uses_normal_mode_and_resume_never_reloads_input(self):
        args = parser().parse_args(["--step", "init"])
        self.assertEqual({}, configure_round(args))
        with self.assertRaisesRegex(ValueError, "init"):
            configure_round(self.args(step="resume"))

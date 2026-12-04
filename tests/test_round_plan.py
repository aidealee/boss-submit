"""Offline round-plan contracts use arbitrary labels unrelated to a job profile."""
import json
import tempfile
import unittest
from pathlib import Path

from round_plan import configure_round, load_round_plan, validate_round_plan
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
        self.assertIsNone(args.screening_mode)
        self.path.unlink()
        self.assertEqual(original, validate_round_plan(saved))

    def test_priority_requires_agents_order_and_a_positive_round_goal(self):
        payload = {"cross_page_priority": self.priority}
        self.write(payload)
        args = self.args("--additional", str(len(self.tiers)))
        self.assertEqual(payload, configure_round(args))
        self.assertEqual("full_jd_first", args.screening_mode)
        for options in ((), ("--additional", "0"), ("--additional", "1", "--screening-mode", "card_first")):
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

    def test_omitted_plan_uses_normal_mode_and_resume_never_reloads_input(self):
        args = parser().parse_args(["--step", "init"])
        self.assertEqual({}, configure_round(args))
        self.assertIsNone(args.screening_mode)
        with self.assertRaisesRegex(ValueError, "init"):
            configure_round(self.args(step="resume"))

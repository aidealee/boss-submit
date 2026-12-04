"""Offline checks for full-description screening and the original card policy."""
import unittest

from policy import (approval_reject_reason, decision_prompt, normalize_profile, rule_screen,
                    screening_mode, validate_full_jd_decision)


class FullJobDescriptionPolicy(unittest.TestCase):
    def setUp(self):
        self.profile = normalize_profile({"min_salary_k": 12, "core_prefer": ["系统评测"],
                                          "location_mode": "any", "screening_mode": "full_jd_first"})
        self.card = {"jobId": "mock-1", "title": "AI训练师助理", "company": "示例实验室", "salary": "3-5K"}
        self.duties = "开发系统评测工具并分析实验结果，编写可复现的基准用例。"
        self.detail = {"jobId": "mock-1", "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
                       "identity_basis": "panel_job_id", "job_title": self.card["title"],
                       "salary_decrypted": "18-25K", "jd_text": self.duties}
        self.decision = {"decision": "APPROVE", "priority": 1,
                         "sub": {"function": {"verdict": "PASS", "evidence": self.duties}}}

    def test_original_mode_preserves_old_profile_shape_and_rules(self):
        legacy = normalize_profile({"min_salary_k": 12, "location_mode": "any"})
        self.assertNotIn("screening_mode", legacy)
        self.assertEqual("card_first", screening_mode(legacy))
        self.assertEqual("REJECT", rule_screen(self.card, legacy)["verdict"])
        self.assertNotIn("sub.function.evidence", decision_prompt(legacy))
        self.assertIn("sub.function.evidence", decision_prompt(self.profile))
        for invalid in ("full", None, False, []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_profile({"screening_mode": invalid})

    def test_missing_or_unverified_detail_never_eliminates_any_card(self):
        candidates = [self.card, dict(self.card, jd_text=self.duties)]
        candidates.extend(self.card | self.detail | override for override in (
            {"has_more": True}, {"has_more": None}, {"identity_basis": ""}, {"ready": False},
            {"jd_text": " "}, {"jobId": ""}, {"jd_section_found": False}, {"jd_clipped": True}))
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                result = rule_screen(candidate, dict(self.profile, black_title=["训练师"]))
                self.assertEqual("REVIEW", result["verdict"])
                self.assertEqual("待读完整 JD", result["rule"])

    def test_verified_duties_and_panel_salary_take_precedence_over_card_hints(self):
        hints = self.card | {"industry": "广告", "tags": ["内容审核"], "page_order": 98}
        result = rule_screen(hints | self.detail, self.profile)
        self.assertEqual(("REVIEW", "主要职责待判"), (result["verdict"], result["rule"]))
        self.assertEqual("", approval_reject_reason(hints, self.profile, self.detail, self.decision))
        self.assertIn("薪资门槛", approval_reject_reason(
            self.card | {"salary": "50K"}, self.profile, self.detail | {"salary_decrypted": "4-6K"}, self.decision))
        self.assertIn("画像黑名单", approval_reject_reason(
            hints, self.profile | {"black_title": ["训练师"]}, self.detail, self.decision))

    def test_daily_rate_is_decided_with_the_original_employment_rules_after_reading(self):
        job = self.card | {"title": "系统评测研究员", "salary": "200元/天"}
        detail = self.detail | {"job_title": job["title"], "salary_decrypted": job["salary"]}
        self.assertIn("非月薪", approval_reject_reason(job, self.profile, detail, self.decision))
        intern = detail | {"jd_text": "系统评测实习生\n" + self.duties}
        self.assertEqual("", approval_reject_reason(job, self.profile, intern, self.decision))
        part_time = intern | {"jd_text": "岗位性质：兼职。\n" + intern["jd_text"]}
        self.assertIn("非月薪", approval_reject_reason(job, self.profile, part_time, self.decision))

    def test_both_decisions_require_a_contiguous_duties_quote(self):
        jd = self.detail | {"jd_text": self.card["title"] + "\n" + self.duties}
        for verdict in ("APPROVE", "REJECT"):
            decision = self.decision | {"decision": verdict}
            validate_full_jd_decision(decision, jd)
            for invalid in ("", "卡片标签的整段文字与本岗位职责无关", self.card["title"], "工具"):
                with self.subTest(verdict=verdict, invalid=invalid), self.assertRaises(ValueError):
                    validate_full_jd_decision(decision | {"sub": {"function": {"evidence": invalid}}}, jd)
        for priority in (0, -1, True, 1.5, "1", None):
            with self.subTest(priority=priority), self.assertRaises(ValueError):
                validate_full_jd_decision(self.decision | {"priority": priority}, jd)


if __name__ == "__main__":
    unittest.main()

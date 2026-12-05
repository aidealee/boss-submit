"""Exercise daily-pay screening with fictional jobs and a local browser substitute."""
import unittest

from policy import decision_override, normalize_profile, rule_screen, approval_reject_reason


CARD = {"jobId": "fixture-modeling", "title": "模型评估工程师", "company": "示例计算研究中心",
        "salary": "260-310元/天"}
DUTIES = "负责模型评估工具开发和实验结果分析。"
BENEFIT = "实习补贴：日薪 260–310 元。"
PROFILE = {"location_mode": "any", "core_prefer": ["模型"], "daily_target": 8,
           "part_time_policy": {"allowed": False}}


def detail(job, **fields):
    return dict(job, ready=True, has_more=False, jd_section_found=True, jd_clipped=False,
                identity_basis="panel_id", **fields)


class InternshipScreening(unittest.TestCase):
    def setUp(self):
        self.profile = normalize_profile(PROFILE)

    def test_unmarked_daily_card_waits_for_jd(self):
        self.assertEqual("REVIEW", rule_screen(CARD, self.profile)["verdict"])

    def test_first_jd_line_can_name_the_internship(self):
        for heading in ("ML / Model Evaluation 实习生", "模型评估实习生", "职位名称：数据产品实习岗"):
            body = "\n  " + heading + "\r\n" + DUTIES
            job = detail(CARD, jd_text=body)
            with self.subTest(heading=heading):
                self.assertEqual("REVIEW", rule_screen(job, self.profile)["verdict"])
                self.assertEqual("", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_heading_requires_a_role_and_only_the_first_nonempty_line_is_eligible(self):
        for body in ("曾任模型实习生\n" + DUTIES, "负责带教模型实习生\n" + DUTIES,
                     "本次不考虑模型实习生\n" + DUTIES,
                     "2020/07-2021/03 ML Research 实习生\n" + DUTIES,
                     "应聘者须有 ML Research 实习生经历\n" + DUTIES,
                     "要求：有模型实习经历\n" + DUTIES, "日薪 260 元\n" + DUTIES,
                     "过去的项目成员\nML / Model Evaluation 实习生\n" + DUTIES):
            with self.subTest(body=body):
                self.assertEqual("非月薪", rule_screen(detail(CARD, jd_text=body), self.profile)["rule"])

    def test_part_time_declaration_overrides_an_internship_heading(self):
        for body in ("ML / Model Evaluation 实习生\n岗位性质：兼职。", "模型兼职实习生\n" + DUTIES,
                     "模型实习生（兼职）\n" + BENEFIT, "模型研究实习生\n本岗位兼职，按天结算。",
                     "ML Research 实习生\n兼职岗。按天结算。"):
            job = detail(CARD, jd_text=body)
            with self.subTest(body=body):
                self.assertEqual("REJECT", rule_screen(job, self.profile)["verdict"])
                self.assertIn("兼职", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_positive_evidence_from_title_or_role_description(self):
        for title, body in ((CARD["title"], DUTIES + BENEFIT + "表现优秀者可转全职。"),
                            (CARD["title"], "岗位性质：实习。" + DUTIES),
                            (CARD["title"], "本岗位为算法实习生。实习结束后可转全职。" + DUTIES),
                            (CARD["title"], "实习岗位职责：" + DUTIES),
                            ("模型研究实习生", DUTIES)):
            with self.subTest(title=title, jd=body):
                job = detail(CARD, title=title, jd_text=body)
                result = rule_screen(job, self.profile)
                self.assertNotEqual("REJECT", result["verdict"], result["reason"])
                self.assertEqual("", decision_override(job, self.profile, body, {"decision":"APPROVE"}))

    def test_daily_rate_and_incidental_mentions_do_not_establish_an_internship(self):
        for body in (DUTIES, "日薪按出勤天数计算。", "要求有相关实习经验。", "负责指导实习生。",
                     "负责制定实习补贴发放制度。", "招聘实习生培训经验优先。",
                     "本岗位不招实习生，只招全职员工。", "岗位性质：非实习。" + BENEFIT):
            with self.subTest(jd=body):
                result = rule_screen(detail(CARD, jd_text=body), self.profile)
                self.assertEqual(("REJECT", "非月薪"), (result["verdict"], result["rule"]))

    def test_explicit_part_time_takes_precedence(self):
        for title, body in ((CARD["title"], "岗位性质：兼职。" + BENEFIT),
                            (CARD["title"], "本岗位只招兼职人员。" + BENEFIT),
                            ("模型研究兼职", DUTIES + BENEFIT)):
            with self.subTest(title=title, jd=body):
                job = detail(CARD, title=title, jd_text=body)
                self.assertEqual("REJECT", rule_screen(job, self.profile)["verdict"])
                self.assertIn("兼职", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_short_pay_uses_one_period_check_and_requires_a_positive_internship_role(self):
        profile = normalize_profile({"min_salary_k": 5, "location_mode": "any"})
        for pay in ("1K／天", "日薪 400 元", "400元/日", "每小时 60 元"):
            for title, jd, expected in (("实习生导师", DUTIES, "REJECT"),
                                        ("研究助理（实习经验优先）", DUTIES, "REJECT"),
                                        ("实习生", "岗位性质：兼职。" + DUTIES, "REJECT"),
                                        ("研究助理", BENEFIT + DUTIES, "REVIEW")):
                with self.subTest(pay=pay, title=title, jd=jd):
                    job = detail(CARD, title=title, salary=pay, jd_text=jd)
                    self.assertEqual(expected, rule_screen(job, profile)["verdict"])

    def test_page_context_cannot_override_the_verified_job_description(self):
        job = detail(CARD, jd_text=DUTIES, full_text=DUTIES + "。其他职位：" + BENEFIT)
        self.assertEqual("非月薪", rule_screen(job, self.profile)["rule"])

    def test_textual_daily_rate_alone_keeps_the_part_time_check(self):
        job = detail(CARD, salary="日薪 260–310 元", jd_text=DUTIES)
        self.assertIn("兼职", decision_override(job, self.profile, DUTIES, {"decision": "APPROVE"}))

    def test_other_hard_filters_apply_when_employment_type_is_pending_or_confirmed(self):
        profile = normalize_profile(dict(PROFILE, black_title=[CARD["title"]]))
        self.assertEqual("REVIEW", rule_screen(CARD, profile)["verdict"])
        result = rule_screen(detail(CARD, jd_text=DUTIES + BENEFIT), profile)
        self.assertEqual(("REJECT", "画像黑名单"), (result["verdict"], result["rule"]))

    def test_precontact_gate_still_uses_complete_verified_jd_and_daily_pay_evidence(self):
        profile = normalize_profile(PROFILE)
        for body, allowed in ((DUTIES + BENEFIT, True), ("ML / Model Evaluation 实习生\n" + DUTIES, True),
                              (DUTIES + "日薪按出勤天数计算。", False), ("岗位性质：兼职。" + BENEFIT, False)):
            with self.subTest(body=body):
                rejected = approval_reject_reason(CARD, profile, detail(CARD, jd_text=body), {"decision": "APPROVE"})
                self.assertEqual(allowed, not rejected)
        with self.assertRaises(ValueError):
            approval_reject_reason(CARD, profile, dict(CARD, jd_text=DUTIES + BENEFIT), {"decision": "APPROVE"})


if __name__ == "__main__":
    unittest.main()

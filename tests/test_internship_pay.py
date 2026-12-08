"""Exercise daily-pay screening with fictional jobs and a local browser substitute."""
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace

from full_jd import refresh_pay_review_cache
from ledger import Ledger
from workflow import Workflow

from policy import (_employment_type, _width, apply_review_policy, decision_override, normalize_profile,
                    rule_screen, approval_reject_reason, verified_internship_pay_source)
from round_plan import validate_round_plan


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

    def test_named_fellowship_and_joint_recruitment_describe_this_opening(self):
        title = "【晨露】青年人才计划"
        cases = (
            ("“晨露计划”是示例技术团队的实习⽣专项，选拔有志青年。", True),
            ("本项目是一项带薪实习计划。", True),
            ("团队介绍\n示例研究中心招聘工具开发、信号处理等方向全职员工和实习生。", True),
            ("“晓露计划”是示例技术团队的实习生专项。", False),
            ("往期招聘\n示例研究中心招聘工具开发等方向全职员工和实习生。", False),
            ("合作团队招聘平台方向全职员工和实习生。", False),
            ("负责协助其他团队招聘技术方向全职员工和实习生。", False),
            ("往期项目\n“晨露计划”是示例技术团队的实习生专项。", False),
            ("“晨露计划”是示例技术团队的实习生专项。\n只招全职员工。", False),
            ("示例研究中心招聘工具开发等方向全职员工和实习生。\n岗位性质：兼职。", False))
        for body, offered in cases:
            with self.subTest(body=body):
                job = detail(CARD, title=title, jd_text=body + "\n" + DUTIES)
                self.assertEqual(offered, not approval_reject_reason(CARD, self.profile, job, {"decision": "APPROVE"}))

    def test_round_or_single_job_must_accept_the_exact_verified_discovery_filter(self):
        condition = {"group": "工作类别", "value": "实习"}
        filters = {"recommend": [dict(condition, query_key="kind")]}
        plan = validate_round_plan({"page_filters": filters, "internship_pay_filter": condition})
        with self.assertRaises(ValueError):
            validate_round_plan({"page_filters": filters, "internship_pay_filter": dict(condition, group="其他")})
        with self.assertRaises(ValueError):
            validate_round_plan({"page_filters": filters, "internship_pay_filter": dict(condition, value="不限")})
        listing = "https://www.zhipin.com/web/geek/job-recommend"
        card = dict(CARD, source_tab_id=7, source_url=listing)
        jd = detail(card, jd_text=DUTIES, account_name="fixture")
        binding = {"session": "test", "tab_id": 7, "url": listing, "keyword": "", "applied_filters": filters["recommend"]}
        state = {"round_plan": plan, "bridge_session": "test", "account_name": "fixture", "source_tabs": {"7": binding}}
        by_job = dict(state, round_plan={"page_filters": filters},
                      job_requirements={card["jobId"]: {"profile": {"internship_pay_filter": condition}}})
        self.assertEqual("unknown", _employment_type(_width(card["title"]), _width(jd["jd_text"])))
        for allowed in (state, by_job):
            self.assertTrue(verified_internship_pay_source(allowed, card, jd))
        for mismatch in (dict(state, account_name="other"), dict(state, bridge_session="other"),
                         dict(state, round_plan={"page_filters": filters}), dict(by_job, job_requirements={}),
                         dict(state, source_tabs={"7": dict(binding, applied_filters=[])}),
                         dict(state, source_tabs={"7": dict(binding, source_kind="search")})):
            self.assertFalse(verified_internship_pay_source(mismatch, card, jd))
        sub = {k: {"verdict": "PASS", "evidence": DUTIES} for k in ("direction", "function")}
        for verdict, expected in (("PASS", "APPROVE"), ("REJECT", "REJECT"), ("UNKNOWN", "REJECT")):
            proposed = {"decision": "APPROVE", "priority": 1,
                        "sub": dict(sub, salary={"verdict": verdict, "evidence": CARD["salary"]})}
            self.assertEqual(expected, apply_review_policy(card, self.profile, jd, proposed, state=state)[0]["decision"])
        for body in ("岗位性质：兼职。", "本岗只招全职员工。", "仅接受兼职。", "本职位仅提供全职岗位。"):
            self.assertTrue(approval_reject_reason(card, self.profile, dict(jd, jd_text=body + DUTIES),
                                                  {"decision": "APPROVE"}, verified_internship_source=True))
        # Reopening a saved detail URL proves the job ID, not membership of today's list.
        origin = dict(binding, jobId=card["jobId"], title=card["title"], company=card["company"],
                      account_name="fixture", page_type="recommend")
        reopened = dict(card, recheck_detail_url="https://www.zhipin.com/job_detail/fixture.html")
        for wrong in ({}, dict(origin, account_name="other"), dict(origin, jobId="other"),
                      dict(origin, session="other"), dict(origin, applied_filters=[]), dict(origin, page_type="search")):
            self.assertFalse(verified_internship_pay_source(state, dict(reopened, archived_origin=wrong), jd))
        self.assertTrue(verified_internship_pay_source(state, dict(reopened, archived_origin=origin), jd))

    def test_options_for_this_role_and_prospective_attendance_across_the_whole_jd(self):
        for body in (
                "团队简介\n我们开发软件。\n" + CARD["title"] + "（平台组）（全职和实习转正）\n【岗位职责】\n" + DUTIES,
                "工作类型：全职 / 带薪实习。\n" + DUTIES,
                DUTIES + "\n任职要求\n2. 每周实习 3 天及以上、能连续到岗者优先。",
                DUTIES + "\n能够每周至少实习四天，持续到岗。",
                DUTIES + "\n可每周实习 2 至 3 天者优先。"):
            with self.subTest(body=body):
                job = detail(CARD, jd_text=body)
                self.assertNotEqual("REJECT", rule_screen(job, self.profile)["verdict"])
                self.assertEqual("", approval_reject_reason(CARD, self.profile, job, {"decision": "APPROVE"}))

    def test_another_position_past_attendance_and_explicit_restrictions_do_not_qualify(self):
        for body in (
                "往期岗位\n别的职位（全职或实习）\n【岗位职责】\n" + DUTIES,
                "过往履历\n" + CARD["title"] + "（实习）\n参与过多个团队。\n" + DUTIES,
                DUTIES + "\n曾每周实习 3 天及以上者优先。",
                DUTIES + "\n曾在研发组工作，每周实习三天。",
                DUTIES + "\n过往实习经历：\n每周实习三天以上。",
                DUTIES + "\n2. 每周实习 3 天及以上的经历须能提供证明。",
                CARD["title"] + "（实习）（兼职）\n岗位职责\n" + DUTIES,
                "岗位性质：全职或实习。\n本岗位不接受实习。\n" + DUTIES):
            with self.subTest(body=body):
                job = detail(CARD, jd_text=body)
                self.assertEqual("非月薪", rule_screen(job, self.profile)["rule"])

    def test_identified_daily_internship_retains_round_pay_judgment(self):
        job = detail(CARD, jd_text=DUTIES + "\n每周实习三天以上者优先。")
        sub = {key: {"verdict": "PASS", "evidence": DUTIES} for key in ("function", "direction")}
        for salary_verdict, expected in (("PASS", "APPROVE"), ("REJECT", "REJECT"), ("UNKNOWN", "REJECT")):
            with self.subTest(salary_verdict=salary_verdict):
                proposal = {"decision": "APPROVE", "priority": 1,
                            "sub": dict(sub, salary={"verdict": salary_verdict, "evidence": CARD["salary"]})}
                effective, gate = apply_review_policy(CARD, self.profile, job, proposal)
                self.assertEqual(expected, effective["decision"])
                self.assertEqual(salary_verdict, gate["sub_report"]["salary"]["verdict"])

    def test_old_review_cache_is_expired_only_with_attributable_rule_evidence(self):
        with TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory))
            state = {"session_id": "session", "round_id": "round", "jd_reviews": {}, "employment_review_version": 1}
            for key in ("affected", "unknown_type", "contact_pending", "human", "later_human"):
                job = detail(CARD, jobId=key, jd_text=DUTIES if key == "unknown_type" else DUTIES + BENEFIT)
                reason = "非月薪（" + CARD["salary"] + "）"
                state["jd_reviews"][key] = dict(CARD, jobId=key, status="rejected", reason=reason)
                ledger.record("session", job, "rejected", "REJECT", reason, round_id="round",
                              decision_source="semantic" if key == "human" else "rule")
                if key == "contact_pending":
                    ledger.record("session", job, "unknown", "APPROVE", round_id="round")
                if key == "later_human":
                    ledger.record("session", job, "rejected", "REJECT", reason, round_id="round", decision_source="semantic")
            refresh_pay_review_cache(state, ledger)
            self.assertEqual(2, state["employment_review_version"])
            self.assertEqual(["affected"], [key for key, row in state["jd_reviews"].items() if row.get("recheck_pay_on_sighting")])
            self.assertTrue(all(row["status"] == "rejected" for row in state["jd_reviews"].values()))

    def test_serial_contact_operation_preserves_original_attempts(self):
        with TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory))
            job = detail(CARD, jd_text=DUTIES + BENEFIT)
            reason = "非月薪（" + CARD["salary"] + "）"
            for idx, old in enumerate(("rejected", "unknown", "success", "failed"), 1):
                session = f"serial-{idx}"
                state = {"session_id": session, "job_requirements": {}, "phase": "decide",
                         "jd_batch_stage": "delivery", "next_index": 1, "page": {"pages_processed": 1},
                         "batch": {"batch_num": 1}}
                flow = SimpleNamespace(s=state, ledger=ledger, job=lambda: job)
                base = session + "/1/1/1"
                ledger.record(session, job, old, "REJECT" if old == "rejected" else "APPROVE", reason,
                              operation_id=base, decision_source="rule")
                self.assertEqual(base + "/employment-recheck" if old == "rejected" else base,
                                 Workflow.operation_id(flow))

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

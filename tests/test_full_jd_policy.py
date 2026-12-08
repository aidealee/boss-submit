"""Offline checks for full-description screening and the original card policy."""
import unittest

from policy import (approval_reject_reason, apply_review_policy, salary_bounds, decision_prompt, normalize_profile, rule_screen, validate_decision,
                    validate_full_jd_decision)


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

    def test_legacy_profile_field_no_longer_changes_effective_policy(self):
        normal = normalize_profile({"location_mode": "any"})
        for old_mode in ("card_first", "full_jd_first"):
            self.assertEqual(normal, normalize_profile({"location_mode": "any", "screening_mode": old_mode}))
        self.assertEqual("REVIEW", rule_screen(self.card, normal)["verdict"])
        self.assertIn("sub.function.evidence", decision_prompt(normal))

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

    def test_explicitly_unmet_condition_blocks_approval_in_both_evidence_modes(self):
        for mode in ("shadow", "enforce"):
            for verdict in ("REJECT", "UNKNOWN"):
                with self.subTest(mode=mode, verdict=verdict):
                    sub = {k: {"verdict": "PASS", "evidence": self.duties} for k in ("function", "salary", "direction")}
                    sub["direction"]["verdict"] = verdict
                    gate = validate_decision(dict(self.decision, sub=sub), self.duties, mode,
                                             profile=self.profile, job=self.detail)
                    self.assertEqual("REJECT", gate["forced_decision"])

    def test_daily_rate_is_decided_with_the_original_employment_rules_after_reading(self):
        job = self.card | {"title": "系统评测研究员", "salary": "200元/天"}
        detail = self.detail | {"job_title": job["title"], "salary_decrypted": job["salary"]}
        self.assertIn("非月薪", approval_reject_reason(job, self.profile, detail, self.decision))
        intern = detail | {"jd_text": "系统评测实习生\n" + self.duties}
        self.assertEqual("", approval_reject_reason(job, self.profile, intern, self.decision))
        part_time = intern | {"jd_text": "岗位性质：兼职。\n" + intern["jd_text"]}
        self.assertIn("非月薪", approval_reject_reason(job, self.profile, part_time, self.decision))

    def test_monthly_range_uses_both_bounds_and_an_explicit_period_when_required(self):
        for value, bounds in (("8K–15K·13薪", (8, 15)), ("８千至１．５万／月", (8, 15)),
                              ("8,000–15,000元/月", (8, 15)), ("1K/天", (0, 0)),
                              ("20万元/年", (0, 0)), ("8K以上", (0, 0)), ("15–8K", (0, 0))):
            with self.subTest(value=value):
                self.assertEqual(bounds, salary_bounds(value))
        self.assertEqual((0, 0), salary_bounds("8K–15K", explicit_monthly=True))
        self.assertEqual((8, 15), salary_bounds("月薪 8K–15K", explicit_monthly=True))
        self.assertEqual((0, 0), salary_bounds("月薪 8K–15K·13薪", explicit_monthly=True))
        for value, rule in (("8K–15K", "薪资可谈"), ("8-11K/月", "薪资门槛"), ("8K以上", "薪资待核")):
            with self.subTest(value=value):
                job = self.card | self.detail | {"salary_decrypted": value}
                self.assertEqual(rule, rule_screen(job, self.profile)["rule"])

    def test_policy_returns_effective_result_without_overwriting_reviewers_decision(self):
        jd = self.card | self.detail | {"salary_decrypted": "8K–11K/月"}
        submitted = self.decision | {"reason": "Fixture duties aligned.", "sub": {
            key: {"verdict": "PASS", "evidence": self.duties} for key in ("salary", "direction", "function")}}
        result, audit = apply_review_policy(self.card, self.profile, jd, submitted)
        self.assertEqual("APPROVE", submitted["decision"])
        self.assertTrue(audit["ok"])
        self.assertEqual("REJECT", result["decision"])
        self.assertIn("薪资门槛", result["reason"])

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

    def test_only_a_declared_mandatory_conflict_with_two_verified_sources_can_veto(self):
        role = dict(self.decision, reason="Duties align.", sub={
            k: {"verdict": "PASS", "evidence": self.duties} for k in ("salary", "direction", "function")})
        def evaluate(requirement, fact, proof, *, source="review_criteria", changes=None):
            jd = self.detail | {"jd_text": self.duties + "\n" + requirement}
            state = {"round_plan": {}, "job_requirements": {}}
            profile = self.profile.copy()
            if source == "review_criteria":
                state["round_plan"]["review_criteria"] = fact
            elif source == "role_summary":
                profile["role_summary"] = fact
            else:
                state["job_requirements"][source] = {"reason": fact}
            decision = role | ({"qualification_conflict": proof} if proof is not None else {})
            if changes:
                jd.update(changes)
            return apply_review_policy(self.card, profile, jd, decision, state=state)[0]

        hard, contrary = "须持有效操作证。", "我没有该操作证。"
        proof = dict(mandatory=True, known_mismatch=True, jd_requirement=hard, applicant_fact=contrary)
        for source in ("review_criteria", "role_summary", self.card["jobId"]):
            with self.subTest(source=source):
                out = evaluate(hard, contrary, proof, source=source)
                self.assertEqual("REJECT", out["decision"])
                self.assertIn("任职条件明确冲突", out["reason"])
        for jd, personal, claim, source in (
                (hard, contrary, None, "review_criteria"),
                (hard, "", proof, "review_criteria"),
                (hard, contrary, proof, "other-job"),
                ("可参加岗位培训。", contrary, proof, "review_criteria"),
                ("持有效操作证优先。", contrary, dict(proof, jd_requirement="持有效操作证"), "review_criteria"),
                (hard, "我尚未确认持证情况。", dict(proof, applicant_fact="持证情况"), "review_criteria"),
                (hard, contrary, dict(proof, mandatory=False), "review_criteria"),
                (hard, contrary, dict(proof, known_mismatch=False), "review_criteria")):
            with self.subTest(jd=jd, personal=personal, claim=claim, source=source):
                self.assertEqual("APPROVE", evaluate(jd, personal, claim, source=source)["decision"])
        hours = "Applicants must work night shifts."
        fact = "I can only work mornings."
        alternate = dict(mandatory=True, known_mismatch=True, jd_requirement=hours, applicant_fact=fact)
        self.assertEqual("REJECT", evaluate(hours, fact, alternate)["decision"])
        low_pay = evaluate(hard, "", proof, changes={"salary_decrypted": "1-2K/月"})
        self.assertEqual("REJECT", low_pay["decision"])
        self.assertIn("薪资门槛", low_pay["reason"])


if __name__ == "__main__":
    unittest.main()

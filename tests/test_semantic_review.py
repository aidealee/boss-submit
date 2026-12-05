"""Discovery terms, evidence and attribution through the offline serial workflow."""
import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import test_round_workflow as fixture
from ledger import Ledger
from policy import approval_reject_reason, decision_prompt, normalize_profile, validate_decision
from round_plan import validate_round_plan
from storage import write_json


class SemanticReview(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state

    def test_off_query_employer_and_translated_duties_retain_their_own_tier(self):
        query = "Example Search Firm 货运排程"
        rule = "协调货运到场及装卸计划"
        profile = {"location_mode": "any", "prefer": [rule], "search_keywords": [query],
                   "direction_groups": {"fixture discovery group": [query]}}
        write_json(self.root / "user_profile.json", profile)
        prompt = decision_prompt(normalize_profile(profile))
        self.assertNotIn(query, prompt)
        self.assertNotIn("fixture discovery group", prompt)
        self.assertIn(rule, prompt)
        self.plan["cross_page_priority"].update(keywords=[query], include_recommendation=False)
        self.plan["review_criteria"] = rule + "\n按实际雇主独立分档。"
        write_json(self.criteria, self.plan)
        self.site.pages = {query: ["other-employer"]}
        duties = "Design dispatch schedules for incoming freight and coordinate loading slots."
        original = fixture.OfflineDriver.read_complete

        def english_detail(driver, job):
            return dict(original(driver, job), jd_text=duties, salary_decrypted="12K")

        with patch.object(fixture.OfflineDriver, "read_complete", english_detail), patch.dict(
                "os.environ", {"BOSS_DECISION_GATE": "enforce"}):
            self.step("init", "--additional", "1", "--round-plan", str(self.criteria))
            self.criteria.unlink()
            self.step("resume")
            self.step("next-batch")
            self.step("build-queue")
            info = self.step("read")
            self.assertEqual(self.plan["review_criteria"], info["review_criteria"])
            self.assertEqual(info["review_criteria"], self.step("rules")["review_criteria"])
            employer = info["job"]["company"]
            decision = {"decision": "APPROVE", "jobId": "other-employer", "employer": "Example Search Firm",
                        "tier": fixture.LATER, "priority": 1, "reason": rule, "sub": {
                            "direction": {"verdict": "PASS", "evidence": duties},
                            "function": {"verdict": "PASS", "evidence": duties},
                            "salary": {"verdict": "PASS", "evidence": "12K"}}}
            path = self.root / "proposal.json"
            write_json(path, decision)
            with self.assertRaisesRegex(ValueError, "employer"):
                self.step("write-decision", "--decision-file", str(path))
            write_json(path, dict(decision, employer=employer))
            self.step("write-decision", "--decision-file", str(path))
            self.assertEqual("approved", self.step("decide")["status"])
            self.step("next-batch")
            self.step("read")
            self.step("decide")
        row = Ledger(self.root).get_operation(self.state["session_id"] + "/cross-page/other-employer")
        self.assertEqual((query, employer, fixture.LATER), (row["keyword"], row["company"], row["tier"]))
        reviews = [json.loads(line) for line in (self.root / "decision_audit.jsonl").read_text("utf-8").splitlines()]
        self.assertTrue(all(r["evidence_ok"] and r["company"] == employer for r in reviews))

    def test_panel_salary_can_only_substantiate_salary_for_a_verified_job(self):
        duties = "Plan and reconcile arrivals for the warehouse network."
        sub = {k: {"verdict": "PASS", "evidence": duties} for k in ("function", "direction")}
        sub["salary"] = {"verdict": "PASS", "evidence": "12K"}
        job = dict(jobId="one", jd_text=duties, ready=True, has_more=False, jd_section_found=True,
                   jd_clipped=False, identity_basis="panel_id", salary="12K")
        def gate():
            return validate_decision({"decision": "APPROVE", "sub": sub}, duties, "enforce",
                                     profile={"location_mode": "any"}, job=job)["forced_decision"]
        self.assertIsNone(gate())
        job["jd_clipped"] = True
        self.assertEqual("REJECT", gate())
        job["jd_clipped"] = False
        sub["direction"]["evidence"] = "12K"
        self.assertEqual("REJECT", gate())

    def test_invalid_round_criteria_never_replace_a_saved_policy(self):
        for invalid in ("\n ", None, ["First"], {}):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                validate_round_plan({"review_criteria": invalid})

    def test_part_time_equivalence_requires_a_named_specialty_and_duties_quote(self):
        core = "协调货运到场及装卸计划"
        duties = "Design dispatch schedules for incoming freight and coordinate loading slots."
        profile = normalize_profile({"core_prefer": [core], "location_mode": "any",
                                     "part_time_policy": {"require_core": True, "min_company_years": 3}})
        job = dict(jobId="one", title="岗位样例", company="示例集团", jd_text="本岗位兼职。\n"+duties,
                   company_age="8年", ready=True, has_more=False, jd_section_found=True,
                   jd_clipped=False, identity_basis="panel_id", salary="面议")
        decision = {"decision": "APPROVE", "sub": {"direction": {"verdict": "PASS", "evidence": duties}},
                    "part_time_evidence": {"direction": core, "core": duties}}
        self.assertEqual("", approval_reject_reason(job, profile, job, decision))
        for evidence in ({"direction": "搜索企业", "core": duties}, {"direction": core, "core": "not in the job"}):
            self.assertTrue(approval_reject_reason(job, profile, job, dict(decision, part_time_evidence=evidence)))
        self.assertTrue(approval_reject_reason(job, profile, dict(job, company_age="1年"), decision))

    def test_part_time_employer_age_cannot_come_from_a_customer(self):
        duty = "负责协调物料流转和库位安排。"
        profile = normalize_profile({"part_time_policy": {"min_company_years": 2}, "location_mode": "any"})
        job = dict(jobId="one", title="岗位样例", company="样例集团", jd_text="本岗位兼职。"+duty,
                   ready=True, has_more=False, jd_section_found=True, jd_clipped=False,
                   identity_basis="panel_id", salary="面议")
        customer = "合作客户成立于2001年"
        decision = {"decision": "APPROVE", "part_time_evidence": {"age": "成立于2001年"}}
        for evidence in (customer, f"本公司成立于{date.today().year}年，"+customer):
            self.assertIn("成立满 2 年", approval_reject_reason(job, profile,
                          dict(job, jd_text=job["jd_text"]+evidence), decision))
        self.assertEqual("", approval_reject_reason(job, profile,
                         dict(job, jd_text=job["jd_text"]+"样例集团成立于2001年。"), decision))

    def test_part_time_thresholds_come_from_profile_and_keep_explicit_legacy_rules(self):
        template = json.loads((Path(__file__).resolve().parents[1] / "user_profile.example.json").read_text("utf-8"))
        self.assertEqual({"allowed": True}, template["part_time_policy"])
        job = dict(jobId="example", title="仓配兼职", company="样例雇主", jd_text="本岗位兼职。负责库位调整。",
                   salary="12K", company_age="3年", scale="40-90人", ready=True, has_more=False,
                   jd_section_found=True, jd_clipped=False, identity_basis="panel_id")
        def apply(profile, details=None):
            return approval_reject_reason(job, normalize_profile(profile), dict(job, **(details or {})),
                                          {"decision": "APPROVE"})
        self.assertEqual("", apply(template, {"company_age": "", "scale": ""}))
        current = dict(allowed=True, min_company_years=3, min_employees=40)
        self.assertEqual("", apply({"part_time_policy": current}))
        self.assertIn("41 人", apply({"part_time_policy": dict(current, min_employees=41)}, {"stage": "A轮"}))
        self.assertIn("4 年", apply({"part_time_policy": dict(current, min_company_years=4)}))
        self.assertIn("企业背景", apply({"part_time_policy": dict(current, require_background=True)}))
        self.assertEqual("", apply({"part_time_policy": dict(current, require_background=True)}, {"stage": "A轮"}))
        legacy = {"allowed": True, "requirements": ["核心方向明确相符", "雇主已成立至少五年", "雇主有可信的企业性质、融资或百人规模依据"]}
        saved = {"part_time_policy": legacy, "core_prefer": ["库位调整"]}
        self.assertEqual(legacy, normalize_profile(saved)["part_time_policy"])
        self.assertIn("5 年", apply(saved))
        self.assertIn("企业背景", apply(saved, {"company_age": "7年"}))
        self.assertEqual("", apply(saved, {"company_age": "7年", "scale": "100-199人"}))
        self.assertIn("专门方向", apply(dict(saved, core_prefer=[])))
        self.assertIn("画像黑名单", apply(dict(template, black_title=["兼职"])))
        self.assertIn("标题硬排除", apply(template, {"title": "要求兼职经历", "jd_text": "负责库位调整。"}))
        self.assertIn("画像排除兼职", apply({"part_time_policy": {"allowed": False}}))
        self.assertIn("非月薪", apply(template, {"salary": "30元/时"}))
        for invalid in ({"min_employees": True}, {"min_company_years": -1}, {"require_core": "yes"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_profile({"part_time_policy": invalid})

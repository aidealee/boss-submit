"""Exercise daily-pay screening with fictional jobs and a local browser substitute."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from browser import Browser
from policy import decision_override, normalize_profile
from scripts import deliver_engine, job_filter
from scripts.serial_loop import parser
from storage import write_json
from workflow import Workflow, digest, fresh_state


CARD = {"jobId": "fixture-modeling", "title": "模型评估工程师", "company": "示例计算研究中心",
        "salary": "260-310元/天"}
DUTIES = "负责模型评估工具开发和实验结果分析。"
BENEFIT = "实习补贴：日薪 260–310 元。"
PROFILE = {"location_mode": "any", "core_prefer": ["模型"], "daily_target": 8,
           "part_time_policy": {"allowed": False}}


def fake_browser(body):
    driver = Mock(spec=Browser)
    driver.align_card.side_effect = lambda job, **kwargs: dict(job, **CARD)
    driver.read.return_value = {"jobId": CARD["jobId"], "job_title": CARD["title"],
                                "company": CARD["company"], "salary_decrypted": CARD["salary"],
                                "jd_text": body}
    # A call records passage through the final gate without contacting anyone.
    driver.deliver.return_value = {"status": "skip", "detail": "离线浏览器记录了调用"}
    return driver


class InternshipScreening(unittest.TestCase):
    def setUp(self):
        self.profile = normalize_profile(PROFILE)

    def test_unmarked_daily_card_waits_for_jd(self):
        self.assertEqual("REVIEW", job_filter.rule_screen(CARD, self.profile)["verdict"])

    def test_first_jd_line_can_name_the_internship(self):
        for heading in ("ML / Model Evaluation 实习生", "模型评估实习生", "职位名称：数据产品实习岗"):
            body = "\n  " + heading + "\r\n" + DUTIES
            job = dict(CARD, jd_text=body)
            with self.subTest(heading=heading):
                self.assertEqual("PASS", job_filter.rule_screen(job, self.profile)["verdict"])
                self.assertEqual("", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_heading_requires_a_role_and_only_the_first_nonempty_line_is_eligible(self):
        for body in ("曾任模型实习生\n" + DUTIES, "负责带教模型实习生\n" + DUTIES,
                     "本次不考虑模型实习生\n" + DUTIES,
                     "2020/07-2021/03 ML Research 实习生\n" + DUTIES,
                     "应聘者须有 ML Research 实习生经历\n" + DUTIES,
                     "要求：有模型实习经历\n" + DUTIES, "日薪 260 元\n" + DUTIES,
                     "过去的项目成员\nML / Model Evaluation 实习生\n" + DUTIES):
            with self.subTest(body=body):
                self.assertEqual("非月薪", job_filter.rule_screen(dict(CARD, jd_text=body), self.profile)["rule"])

    def test_part_time_declaration_overrides_an_internship_heading(self):
        for body in ("ML / Model Evaluation 实习生\n岗位性质：兼职。", "模型兼职实习生\n" + DUTIES,
                     "模型实习生（兼职）\n" + BENEFIT, "模型研究实习生\n本岗位兼职，按天结算。",
                     "ML Research 实习生\n兼职岗。按天结算。"):
            job = dict(CARD, jd_text=body)
            with self.subTest(body=body):
                self.assertEqual("REJECT", job_filter.rule_screen(job, self.profile)["verdict"])
                self.assertIn("兼职", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_positive_evidence_from_title_or_role_description(self):
        for title, body in ((CARD["title"], DUTIES + BENEFIT + "表现优秀者可转全职。"),
                            (CARD["title"], "岗位性质：实习。" + DUTIES),
                            (CARD["title"], "本岗位为算法实习生。实习结束后可转全职。" + DUTIES),
                            (CARD["title"], "实习岗位职责：" + DUTIES),
                            ("模型研究实习生", DUTIES)):
            with self.subTest(title=title, jd=body):
                job = dict(CARD, title=title, jd_text=body)
                result = job_filter.rule_screen(job, self.profile)
                self.assertNotEqual("REJECT", result["verdict"], result["reason"])
                self.assertEqual("", decision_override(job, self.profile, body, {"decision":"APPROVE"}))

    def test_daily_rate_and_incidental_mentions_do_not_establish_an_internship(self):
        for body in (DUTIES, "日薪按出勤天数计算。", "要求有相关实习经验。", "负责指导实习生。",
                     "负责制定实习补贴发放制度。", "招聘实习生培训经验优先。",
                     "本岗位不招实习生，只招全职员工。", "岗位性质：非实习。" + BENEFIT):
            with self.subTest(jd=body):
                result = job_filter.rule_screen(dict(CARD, jd_text=body), self.profile)
                self.assertEqual(("REJECT", "非月薪"), (result["verdict"], result["rule"]))

    def test_explicit_part_time_takes_precedence(self):
        for title, body in ((CARD["title"], "岗位性质：兼职。" + BENEFIT),
                            (CARD["title"], "本岗位只招兼职人员。" + BENEFIT),
                            ("模型研究兼职", DUTIES + BENEFIT)):
            with self.subTest(title=title, jd=body):
                job = dict(CARD, title=title, jd_text=body)
                self.assertEqual("REJECT", job_filter.rule_screen(job, self.profile)["verdict"])
                self.assertIn("兼职", decision_override(job, self.profile, body, {"decision": "APPROVE"}))

    def test_page_context_cannot_override_the_verified_job_description(self):
        job = dict(CARD, jd_text=DUTIES, full_text=DUTIES + "。其他职位：" + BENEFIT)
        self.assertEqual("非月薪", job_filter.rule_screen(job, self.profile)["rule"])

    def test_textual_daily_rate_alone_keeps_the_part_time_check(self):
        job = dict(CARD, salary="日薪 260–310 元", jd_text=DUTIES)
        self.assertIn("兼职", decision_override(job, self.profile, DUTIES, {"decision": "APPROVE"}))

    def test_other_hard_filters_apply_when_employment_type_is_pending_or_confirmed(self):
        profile = normalize_profile(dict(PROFILE, black_title=[CARD["title"]]))
        for job in (CARD, dict(CARD, jd_text=DUTIES + BENEFIT)):
            with self.subTest(has_jd="jd_text" in job):
                result = job_filter.rule_screen(job, profile)
                self.assertEqual(("REJECT", "画像黑名单"), (result["verdict"], result["rule"]))


class InternshipWorkflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile_file = self.root / "user_profile.json"
        write_json(self.profile_file, PROFILE)

    def serial_queue(self):
        args = parser().parse_args(["--step", "build-queue", "--profile", str(self.profile_file)])
        flow = Workflow(self.root, args)
        profile = flow.load_config()
        flow.s.update(fresh_state(profile, digest(profile), {}))
        flow.s.update(phase="build", window=[dict(CARD)])
        flow.build_queue()
        return flow

    def approve(self, flow, salary_quote):
        flow.args.decision = "APPROVE"
        flow.args.reason = "模型评估符合画像"
        flow.args.sub_json = json.dumps({
            "function": {"verdict": "PASS", "evidence": DUTIES},
            "direction": {"verdict": "PASS", "evidence": DUTIES},
            "salary": {"verdict": "PASS", "evidence": salary_quote},
        }, ensure_ascii=False)
        flow.write_decision()

    def test_serial_queue_read_and_final_approval_use_the_same_jd(self):
        flow = self.serial_queue()
        driver = fake_browser(DUTIES + BENEFIT)
        with patch.object(flow, "browser", return_value=driver):
            flow.read()
            self.assertEqual("judgment", flow.s["phase"])
            self.approve(flow, BENEFIT)
            flow.decide()
        driver.deliver.assert_called_once()
        self.assertEqual(DUTIES + BENEFIT, driver.deliver.call_args.args[1]["jd_text"])

    def test_existing_unprocessed_salary_skip_is_rechecked_but_logged_operation_is_not(self):
        flow = self.serial_queue()
        flow.s["queue"][0].update(skip=True, rule_name="非月薪", rule_verdict="REJECT",
                                  rule_reason="非月薪（260-310元/天）")
        flow.save()
        args = parser().parse_args(["--step", "read", "--profile", str(self.profile_file)])
        resumed = Workflow(self.root, args)
        driver = fake_browser(DUTIES + BENEFIT)
        with patch.object(resumed, "browser", return_value=driver):
            resumed.run()
            self.assertEqual("judgment", resumed.s["phase"])
            driver.read.assert_called_once()
            resumed.ledger.record(resumed.s["session_id"], CARD, "unknown", "APPROVE", "回执待核对",
                                  operation_id=resumed.operation_id())
            resumed.s.update(phase="queue")
            resumed.read()
            driver.read.assert_called_once()
            driver.deliver.assert_not_called()

    def test_serial_daily_pay_still_blocks_approval_without_internship_evidence(self):
        flow = self.serial_queue()
        salary_quote = "日薪按出勤天数计算。"
        driver = fake_browser(DUTIES + salary_quote)
        with patch.object(flow, "browser", return_value=driver):
            flow.read()
            driver.read.assert_called_once()
            if flow.s["phase"] == "judgment":
                self.approve(flow, salary_quote)
            result = flow.decide()
        self.assertEqual("rejected", result["status"])
        self.assertIn("非月薪", result["detail"])
        driver.deliver.assert_not_called()

    def test_legacy_pending_automatic_rejection_returns_to_jd_review(self):
        flow = self.serial_queue()
        reason = "非月薪（260-310元/天）"
        job = flow.s["queue"][0]
        job.update(skip=True, rule_name="非月薪", rule_verdict="REJECT", rule_reason=reason)
        decision = {"jobId": job["jobId"], "decision": "REJECT", "automatic": True, "reason": "规则排除：" + reason}
        flow.s.update(phase="decide", current_jd=dict(job), decision=decision)
        flow.save()
        args = parser().parse_args(["--step", "decide", "--profile", str(self.profile_file)])
        resumed = Workflow(self.root, args)
        driver = fake_browser(DUTIES + BENEFIT)
        with patch.object(resumed, "browser", return_value=driver):
            result = resumed.run()
        self.assertEqual("judgment", resumed.s["phase"])
        self.assertIsNone(result["decision"])
        driver.read.assert_called_once()
        driver.deliver.assert_not_called()

    def test_legacy_queue_does_not_reopen_a_reviewers_rejection(self):
        flow = self.serial_queue()
        reason = "非月薪（260-310元/天）"
        job = flow.s["queue"][0]
        job.update(skip=True, rule_name="非月薪", rule_verdict="REJECT", rule_reason=reason)
        decision = {"jobId": job["jobId"], "decision": "REJECT", "reason": "规则排除：" + reason}
        flow.s.update(phase="decide", current_jd=dict(job), decision=decision)
        with patch.object(flow, "browser", side_effect=AssertionError("人工拒绝不应触发读取或发送")):
            result = flow.decide()
        self.assertEqual("rejected", result["status"])
        self.assertEqual(decision["reason"], result["detail"])

    def test_batch_final_gate_uses_verified_jd_and_keeps_ambiguous_jobs_blocked(self):
        for label, body, allowed in (("intern", DUTIES + BENEFIT, True),
                                     ("intern-heading", "ML / Model Evaluation 实习生\n" + DUTIES, True),
                                     ("unspecified", DUTIES + "日薪按出勤天数计算。", False),
                                     ("part-time", "岗位性质：兼职。" + BENEFIT, False)):
            with self.subTest(case=label):
                root = self.root / label
                approvals = root / "approved.json"
                write_json(approvals, [dict(CARD, decision="APPROVE", reason="符合模型评估方向")])
                args = SimpleNamespace(profile=self.profile_file, jobs_file=approvals, max=1,
                                       ack_risk=False, progress=None)
                driver = fake_browser(body)
                with patch.object(deliver_engine.cli, "page", return_value=(driver, {})):
                    result = deliver_engine.run_batch(args, root)
                self.assertTrue(result["ok"])
                driver.read.assert_called_once()
                if allowed:
                    driver.deliver.assert_called_once()
                else:
                    driver.deliver.assert_not_called()
                    self.assertEqual(1, result["skip"])


if __name__ == "__main__":
    unittest.main()

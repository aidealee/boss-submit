"""Offline regressions for distinguishing BOSS intent from job work location."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from browser import Browser, BrowserError, load_local_plan, search_url
from policy import approval_reject_reason, decision_prompt, location_mode, normalize_profile, rule_screen, rules, validate_decision


class WorkLocationTests(unittest.TestCase):
    def test_unrestricted_profiles_drop_old_code_from_search(self):
        profiles = [
            {"target_city": "", "city_code": "101010100"},
            {"target_city": "", "city_code": ""},
            {"target_city": "全国", "city_code": "101020100"},
            {"location_mode": "any", "target_city": "上海", "city_code": "101020100"},
        ]
        plan, _ = load_local_plan()
        keyword = "算法+平台 &实习"
        for raw in profiles:
            with self.subTest(raw=raw):
                profile = normalize_profile(raw)
                self.assertEqual(location_mode(profile), "any")
                query = parse_qs(urlsplit(search_url(plan, profile, keyword)).query, keep_blank_values=True)
                self.assertEqual(query, {"query": [keyword]})
                prompt = decision_prompt(profile)
                self.assertIn("本轮工作地点不限", prompt)
                self.assertNotIn('"target_city": "上海"', prompt)

    def test_explicit_work_city_keeps_route_and_rejects_invalid_configuration(self):
        profile = normalize_profile({"target_city": "上海", "city_code": "101020100"})
        self.assertEqual(location_mode(profile), "target_city")
        url = search_url(load_local_plan()[0], profile, "算法")
        self.assertEqual(parse_qs(urlsplit(url).query), {"query": ["算法"], "city": ["101020100"]})
        for invalid in [{"location_mode": "target_city", "target_city": ""},
                        {"location_mode": "incorrect"}, {"target_city": "上海", "city_code": "000"}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_profile(invalid)

    def test_card_workplace_and_explicit_onsite_requirement(self):
        any_city = normalize_profile({"target_city": "", "city_code": "101010100"})
        shanghai = normalize_profile({"target_city": "上海"})
        job = {"jobId": "fixture", "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
               "identity_basis": "panel_id", "jd_text": "负责活动策划。", "title": "活动策划实习生（北京项目）", "company": "示例文旅集团", "salary": "180元/天"}
        self.assertNotEqual(rule_screen(dict(job, city="上海"), shanghai)["rule"], "城市不符")
        self.assertEqual(rule_screen(dict(job, city="北京"), shanghai)["rule"], "城市不符")
        self.assertEqual(rule_screen(job, shanghai)["rule"], "地点未取证")
        onsite = dict(job, title="活动策划实习生（常驻北京）", city="上海")
        self.assertEqual(rule_screen(onsite, shanghai)["rule"], "城市不符")
        for card in (job, dict(job, city="北京"), onsite):
            self.assertNotIn(rule_screen(card, any_city)["rule"], {"地点未取证", "城市不符", "非月薪"})

    def test_extra_workplaces_must_be_declared_and_can_override_local_rule_file(self):
        job = {"jobId": "fixture", "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
               "identity_basis": "panel_id", "title": "工程师", "company": "示例公司", "jd_text": "负责示例任务。",
               "city": "香港", "salary": "15-20K"}
        single = normalize_profile({"target_city": "上海"})
        self.assertNotIn("location_allow", single)
        self.assertEqual("城市不符", rule_screen(job, single)["rule"])
        self.assertNotIn("香港", decision_prompt(single))
        extra = normalize_profile(dict(single, location_allow=[" 香港 ", "香港"]))
        self.assertEqual(["香港"], extra["location_allow"])
        self.assertNotEqual("城市不符", rule_screen(job, extra)["rule"])
        self.assertIn("上海、香港", decision_prompt(extra))
        with patch("policy.rules", return_value={**rules(), "location_allow": ["香港"]}):
            self.assertNotEqual("城市不符", rule_screen(job, single)["rule"])
            self.assertEqual("城市不符", rule_screen(job, dict(single, location_allow=[]))["rule"])
        for invalid in ("上海", [""], [None], None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_profile(dict(single, location_allow=invalid))

    def test_title_does_not_waive_missing_workplace_evidence(self):
        profile = normalize_profile({"target_city": "上海"})
        job = {"jobId": "fixture", "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
               "identity_basis": "panel_id", "title": "工程师（驻外）", "jd_text": "负责示例任务，工作地点为上海。",
               "company": "示例公司", "salary": "15-20K"}
        self.assertEqual("地点未取证", rule_screen(job, profile)["rule"])
        decision = {"decision": "APPROVE", "sub": {"location": {"verdict": "PASS", "evidence": "工程师（驻外）"}}}
        self.assertIn("工作地点尚未取证", approval_reject_reason(job, profile, job, decision))
        decision["sub"]["location"]["evidence"] = "工作地点为上海"
        self.assertEqual("", approval_reject_reason(job, profile, job, decision))

    def test_contrary_workplace_or_unrelated_duties_cannot_certify_a_missing_city(self):
        profile = normalize_profile({"location_mode": "target_city", "target_city": "示例甲城"})
        duties = "负责样本的核验与登记。"
        job = {"jobId": "fixture", "ready": True, "has_more": False, "jd_section_found": True, "jd_clipped": False,
               "identity_basis": "panel_id", "title": "样本核验员", "jd_text": duties + "工作地点：示例乙城。"}
        for quote in (duties, "工作地点：示例乙城"):
            decision = {"decision": "APPROVE", "sub": {"location": {"verdict":"PASS", "evidence":quote}}}
            with self.subTest(quote=quote):
                self.assertIn("工作地点尚未取证", approval_reject_reason(job, profile, job, decision))
        job["location"] = "示例甲城·样例街道"
        decision["sub"]["location"]["evidence"] = "样例街道"
        self.assertEqual("", approval_reject_reason(job, profile, job, decision))

    def test_verified_short_city_field_satisfies_active_place_gate(self):
        profile = {"location_mode":"target_city", "target_city":"甲城"}
        duties = "负责库位样本的核验以及登记。"
        job = {"jobId":"sample", "city":"甲城", "salary":"3K", "jd_text":duties, "identity_basis":"panel_id",
               "ready":True, "has_more":False, "jd_section_found":True, "jd_clipped":False}
        fields = {k: {"verdict":"PASS", "evidence":duties} for k in ("function","direction")}
        fields.update(location={"verdict":"PASS","evidence":"甲城"}, salary={"verdict":"PASS","evidence":"3K"})
        result = validate_decision({"decision":"APPROVE","sub":fields}, duties, "enforce", profile=profile, job=job)
        self.assertTrue(result["ok"], result)

    def test_only_active_evidence_criteria_are_required(self):
        parts = {"function": "负责算法模型设计以及工程验证工作", "salary": "岗位实习日薪二百元",
                 "direction": "围绕算法平台开发独立维护训练工具"}
        jd = "。".join(parts.values())
        sub = {k: {"verdict": "PASS", "evidence": v} for k, v in parts.items()}
        def check(profile, fields):
            return validate_decision({"decision": "APPROVE", "sub": fields}, jd, "enforce", profile=profile)
        result = check({"location_mode": "any", "target_city": "上海"}, sub)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["sub_report"]["location"]["applicable"])
        self.assertFalse(check({"target_city": "上海"}, sub)["ok"])
        card = {"city": "上海", "location": "上海·浦东新区", "title": "产品经理（北京）"}
        full = dict(sub, location={"verdict": "PASS", "evidence": card["location"]})
        def check_card(fields):
            return validate_decision({"decision": "APPROVE", "sub": fields}, jd, "enforce",
                                     profile={"target_city": "上海"}, job=card)["ok"]
        self.assertTrue(check_card(full))
        self.assertFalse(check_card(dict(full, location={"verdict": "PASS", "evidence": card["title"]})))
        self.assertFalse(check_card(dict(full, salary={"verdict": "PASS", "evidence": card["location"]})))
        for field in parts:
            with self.subTest(field=field):
                self.assertFalse(check({"target_city": ""}, {k: v for k, v in sub.items() if k != field})["ok"])


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        self.driver = Browser()
        self.url = "https://www.zhipin.com/web/geek/jobs?city=101010100&experience=intern"
        self.profile = {"user_name": "示例用户", "target_city": "上海", "city_code": "101020100"}
        self.page = {"tabId": 7, "url": self.url, "target_url": self.driver._page_key(self.url),
                     "title": "活动策划（上海）", "city": "北京", "city_code": "101010100",
                     "rows": 1, "empty": False, "user": "示例用户"}

    def test_route_check_never_confuses_account_and_intent(self):
        page = self.driver.check_profile(self.page.copy(), self.profile)
        self.assertFalse(page["city_verified"])
        self.assertFalse(self.driver.check_profile(self.page.copy(), {"target_city": ""}, search=True)["city_verified"])
        with self.assertRaises(BrowserError) as wrong_route:
            self.driver.check_profile(self.page.copy(), self.profile, search=True)
        self.assertEqual(wrong_route.exception.code, "city_mismatch")
        with self.assertRaises(BrowserError) as missing_route:
            self.driver.check_profile(dict(self.page, city_code=""), self.profile, search=True)
        self.assertEqual(missing_route.exception.code, "city_mismatch")
        for user, error in (("其他用户", "account_mismatch"), ("", "account_unverified")):
            with self.subTest(user=user), self.assertRaises(BrowserError) as wrong_account:
                self.driver.check_profile(dict(self.page, user=user), {"target_city": ""})
            self.assertEqual(wrong_account.exception.code, error)
        matched = self.driver.check_profile(dict(self.page, city_code="101020100"), self.profile, search=True)
        self.assertTrue(matched["city_verified"])

    def test_init_reuses_selected_recommendation_preserving_filters_and_ownership(self):
        tab = {"tabId": 7, "url": self.url, "active": True, "borrowed": True}
        replies = {"list_tabs": {"tabs": []}, "list_browser_tabs": {"tabs": [tab]}, "attach_tab": tab}
        self.driver._command = Mock(side_effect=lambda op, *args: replies[op])
        self.driver._verified_page = Mock(return_value=self.page.copy())
        result = self.driver.open(self.profile)
        self.assertTrue(result["borrowed"])
        self.assertEqual(self.driver.expected_url, self.driver._page_key(self.url))
        self.assertEqual([call.args[0] for call in self.driver._command.call_args_list],
                         ["list_tabs", "list_browser_tabs", "attach_tab"])
        self.driver.identified = self.driver.lifecycle = True
        self.assertEqual(self.driver.finish()["closed"], 0)

        # Switching keywords must leave the user's selected list in its own tab.
        self.driver._command = Mock(return_value={"tabId": 8})
        self.driver._owned_tab = Mock()
        self.driver._op = Mock(return_value=self.page.copy())
        self.driver.open({"target_city": ""}, "实习")
        action, args = self.driver._command.call_args.args
        self.assertEqual(action, "navigate")
        self.assertTrue(args["newTab"])
        self.assertNotIn("city", parse_qs(urlsplit(args["url"]).query, keep_blank_values=True))
        self.assertIsNone(self.driver.borrowed_tab)

    def test_active_matching_user_list_precedes_previous_owned_tab(self):
        base = "https://www.zhipin.com/web/geek/jobs?"
        filters = "jobType=1902&experience=108&degree=203&scale=304"
        self.driver.plan["urls"]["recommend"] = base + filters + "&ka=header-jobs"
        active = {"tabId": 9, "active": True, "url": base + filters + "&intent=algorithm"}
        owned = {"tabId": 7, "active": False, "url": base + filters}
        self.driver.tab_id = owned["tabId"]
        self.driver.expected_url = self.driver._page_key(owned["url"])
        first = dict(self.page, **owned, target_url=self.driver._page_key(owned["url"]))
        second = dict(self.page, **active, target_url=self.driver._page_key(active["url"]))
        self.driver._verified_page = Mock(side_effect=[first, second])
        replies = {"list_browser_tabs": {"tabs": [owned, active]}, "attach_tab": dict(active, borrowed=True)}
        self.driver._command = Mock(side_effect=lambda op, *args: replies[op])
        result = self.driver.open(self.profile)
        self.assertEqual(result["tabId"], 9)
        self.assertEqual(self.driver.expected_url, self.driver._page_key(active["url"]))
        self.assertTrue(result["borrowed"])
        self.assertEqual([c.args[0] for c in self.driver._command.call_args_list], ["list_browser_tabs", "attach_tab"])

    def test_custom_recommendation_filters_must_all_match_to_borrow(self):
        path = "https://www.zhipin.com/web/geek/jobs?"
        filters = "jobType=1902&experience=108&degree=203&scale=304"
        wanted = path + filters + "&ka=header-jobs"
        for mismatched in (path + "jobType=1902", path + filters.replace("degree=203", "degree=202"),
                           path + filters + "&scale=305"):
            with self.subTest(url=mismatched):
                driver = Browser()
                driver.plan["urls"]["recommend"] = wanted
                self.assertTrue(driver._is_recommendation(path + filters + "&intent=local"))
                self.assertFalse(driver._is_recommendation(mismatched))
                current = {"tabId": 7, "url": mismatched, "active": True}
                replies = {"list_tabs": {"tabs": []}, "list_browser_tabs": {"tabs": [current]}, "navigate": {"tabId": 8}}
                driver._command = Mock(side_effect=lambda op, *args: replies[op])
                driver._owned_tab = Mock()
                driver._op = Mock(return_value=dict(self.page, tabId=8, url=wanted, target_url=driver._page_key(wanted)))
                driver.open(self.profile)
                commands = driver._command.call_args_list
                self.assertEqual([c.args[0] for c in commands], ["list_tabs", "list_browser_tabs", "navigate"])
                self.assertEqual(commands[-1].args[1]["url"], wanted)
                self.assertTrue(commands[-1].args[1]["newTab"])

    def test_unique_candidate_without_active_metadata_and_ambiguous_windows(self):
        tab = dict(tabId=7, url=self.url)
        self.driver._command = Mock(side_effect=[{"tabs": [tab]}, dict(tab, borrowed=True)])
        self.driver._attach_recommendation(self.driver._navigation_tabs())
        self.assertEqual(self.driver.borrowed_tab, 7)
        both_active = [dict(tab, active=True), dict(tab, tabId=8, active=True)]
        self.driver._command = Mock(return_value={"tabs": both_active})
        with self.assertRaises(BrowserError) as ambiguous:
            self.driver._attach_recommendation(self.driver._navigation_tabs())
        self.assertEqual(ambiguous.exception.code, "stale_page")

    def test_active_security_or_login_page_stops_before_opening_another_list(self):
        for blocked_url, code in [("https://www.zhipin.com/web/common/security", "risk_control"),
                                  ("https://login.zhipin.com/login", "auth_fail")]:
            for options in ({}, {"keyword": "实习"}, {"prefer_current": False}):
                with self.subTest(url=blocked_url, mode=options):
                    tabs = [{"tabId": 7, "url": self.url, "active": False},
                            {"tabId": 8, "url": blocked_url, "active": True}]
                    self.driver._command = Mock(side_effect=lambda op, *args: {"tabs": [] if op == "list_tabs" else tabs})
                    with self.assertRaises(BrowserError) as stopped:
                        self.driver.open(self.profile, **options)
                    self.assertEqual(stopped.exception.code, code)
                    self.assertEqual([call.args[0] for call in self.driver._command.call_args_list],
                                     ["list_tabs", "list_browser_tabs"])


if __name__ == "__main__":
    unittest.main()

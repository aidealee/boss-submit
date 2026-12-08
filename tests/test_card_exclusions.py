"""Round-only card evidence, audited separately from full-description judgments."""
import unittest
from unittest.mock import patch

import test_round_workflow as fixture
from full_jd import card_match
from ledger import Ledger
from reporting import write_report
from round_plan import validate_round_plan
from storage import write_json
from test_full_jd_browser import ReviewTab, card


class CardExclusions(unittest.TestCase):
    setUp = fixture.RoundWorkflow.setUp
    step = fixture.RoundWorkflow.step
    state = fixture.RoundWorkflow.state

    def start(self, pages, fields, rules):
        self.site.pages = pages
        self.fields = fields
        original = fixture.OfflineDriver.collect

        def augment(page, job):
            live = fields.get((page["keyword"], job["jobId"]), {})
            employer = live.get("company", job["company"])
            return dict(job, **(dict(live) | {"card_evidence": {"company": employer, **live}}))

        def collect(driver, *args, **options):
            window = original(driver, *args, **options)
            rows = [augment(driver.resume(), row) for row in window["jobs"]]
            return dict(window, jobs=rows, new_jobs=rows)

        def align(driver, job):
            return augment(driver.resume(), job)

        for stub in (patch.object(fixture.OfflineDriver, "collect", collect),
                     patch.object(fixture.OfflineDriver, "align_card", align, create=True)):
            stub.start()
            self.addCleanup(stub.stop)
        self.plan["cross_page_priority"].update(keywords=list(pages), include_recommendation=False, source_strategy="adaptive")
        self.plan["card_exclusions"] = rules
        write_json(self.criteria, self.plan)
        self.step("init", "--round-plan", str(self.criteria), "--additional", "3")
        self.step("next-batch")
        self.step("build-queue")

    @staticmethod
    def firm_rule():
        return {"reason": "Exclude the specified displayed employer.", "equals_any": {"company": ["Fixture A"]}}

    def test_only_exact_visible_facts_skip_jd_and_other_employers_are_reviewed(self):
        source = "search for another employer"
        self.start({source: ["skip", "synonym"]}, {(source, "skip"): {"company": "Fixture A"},
                   (source, "synonym"): {"company": "Fixture AB", "title": "Semantic alternate"}},
                   [self.firm_rule()])
        self.assertFalse(self.state.get("card_exclusions"))  # Building the queue evaluates no jobs.
        result = self.step("read")
        self.assertEqual(("card_excluded", False, {"company": "Fixture A"}),
                         (result["status"], result["jd_read"], result["evidence"]))
        self.assertFalse(self.state.get("jd_reviews"))
        self.assertEqual(0, Ledger(self.root).stats()["cumulative"]["total"])
        report = write_report(self.root).read_text(encoding="utf8")
        self.assertIn("名片明确排除，未读 JD（1）", report)
        self.assertIn("company = Fixture A", report)
        counts = self.step("status")["cross_page_priority"]["source_results"][0]
        self.assertEqual((0, 1), (counts["reviewed"], counts["card_excluded"]))
        self.step("resume")
        job = self.step("read")["job"]
        self.assertEqual(("synonym", "Fixture AB", fixture.DUTIES + " " + fixture.PAY),
                         (job["jobId"], job["company"], job["jd_text"]))
        self.assertEqual(["synonym"], [k for action,k,_ in self.site.events if action == "read"])

    def test_same_id_in_another_source_reopens_when_the_exclusion_fact_changes(self):
        rule = {"reason": "Sample stages explicitly excluded.", "equals_any": {"stage": ["A", "B"]}}
        self.start({"one": ["shared"], "two": ["shared"]}, {("one","shared"): {"stage":"A"},
                   ("two","shared"): {"stage":"B"}}, [rule])
        self.assertEqual("card_excluded", self.step("read")["status"])
        self.step("next-batch")
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.assertEqual("shared", self.step("read")["job"]["jobId"])
        self.assertFalse(self.state["card_exclusions"])

    def test_changed_actual_employer_is_a_conflict_and_cannot_inherit_exclusion(self):
        self.start({"one": ["shared"], "two": ["shared"]}, {("one","shared"): {"company":"Fixture A"},
                   ("two","shared"): {"company":"Fixture B"}}, [self.firm_rule()])
        self.step("read")
        self.step("next-batch")
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.assertIn("shared", self.state["cross_page"]["conflicts"])
        self.assertEqual("incomplete", self.state["jd_reviews"]["shared"]["status"])
        self.assertFalse(self.state["card_exclusions"])

    def test_evidence_changed_between_collection_and_card_review_falls_back_to_full_jd(self):
        self.start({"one": ["id"]}, {("one","id"): {"stage":"A"}}, [
            {"reason":"Sample stage excluded.", "equals_any":{"stage":["A"]}}])
        self.fields["one","id"] = {"stage":"B"}
        self.assertIn("jd_text", self.step("read")["job"])
        self.assertFalse(self.state.get("card_exclusions"))

    def test_scoped_exact_conjunction_and_explicit_monthly_threshold(self):
        rule = {"reason":"Caller excludes this exact combination.", "equals_any":{"company":["Fixture A"],"city":["X"]},
                "monthly_max_below_k":10}
        for pay, hit in (("月薪 4–9.5K",True), ("4500-9000元/月",True), ("9–10K/月",False),
                         ("4–9K",False), ("500元/天",False), ("月薪10K以上",False), ("月薪8K·16薪",False)):
            with self.subTest(pay=pay):
                facts = {"company":"Fixture A","city":"X","salary":pay}
                job = dict(jobId="s",title="A role",card_evidence=facts,**facts)
                self.assertEqual(hit, bool(card_match(job, [rule])))
                self.assertIsNone(card_match(dict(job,city="Y"),[rule]))
                self.assertIsNone(card_match(dict(job,card_evidence={}),[rule]))
        for unsupported in ({"equals_any":{"keyword":["x"]}}, {"equals_any":{"title":["x"]}},
                            {"equals_any":{"company":[]}}, {"monthly_max_below_k":True}, {}):
            with self.subTest(unsupported=unsupported), self.assertRaises(ValueError):
                validate_round_plan({"card_exclusions":[dict(unsupported, reason="fixture")]})

    def test_reobserved_card_reenters_an_already_seen_window_on_evidence_change(self):
        row = dict(card("seen"), stage="B")
        row["card_evidence"] = {"company":row["company"],"stage":"B"}
        driver = ReviewTab([{"jobs":[row]}])
        driver.card_exclusions = {"seen":dict(row, evidence={"stage":"A"})}
        window = driver.collect({"seen"}, {}, loaded_only=True)
        self.assertEqual([], window["new_jobs"])
        self.assertEqual(["seen"], [item["jobId"] for item in window["changed_cards"]])

    def test_mid_window_switch_counts_card_decisions_once_and_preserves_untouched_jobs(self):
        jobs = ["a", "b", "not-checked"]
        self.plan["cross_page_priority"].update(switch_after_no_new_top=2, switch_count_basis="screened")
        self.site.more_pages.add("one")
        fields = {("one", key): {"company":"Fixture A"} for key in jobs}
        fields["two", "a"] = {"company":"Fixture A"}
        self.start({"one":jobs, "two":["a", "new"]}, fields, [self.firm_rule()])
        for key in ("a", "b"):
            self.assertEqual(key, self.step("read")["jobId"])
        plan = self.state["cross_page"]
        saved = plan["parked_sources"]["one"]["progress"]
        self.assertEqual("not-checked", saved["queue"][saved["next_index"] - 1]["jobId"])
        self.assertEqual((2, 0), (plan["condition_counts"]["one"]["card"], plan["condition_counts"]["one"]["full_jd"]))
        self.assertNotIn("one", plan["finished_pages"])
        self.step("evolve")
        self.step("next-batch")
        self.step("build-queue")
        self.assertEqual("card_excluded", self.step("read")["status"])
        self.assertEqual("new", self.step("read")["job"]["jobId"])
        self.assertEqual({"a", "b"}, set(self.state["card_exclusions"]))

    def test_qualification_card_rules_always_defer_to_the_job_description(self):
        rules = [{"reason": "Example only", "equals_any": {"degree": ["Example degree"], "experience": ["Example level"]}}]
        self.start({"one": ["example"]}, {("one", "example"): {"degree": "Example degree", "experience": "Example level"}}, rules)
        found = self.step("read")
        self.assertEqual("example", found["job"]["jobId"])
        self.assertTrue(found["job"]["jd_text"])
        self.assertFalse(self.state.get("card_exclusions"))

    def test_legacy_qualification_exclusion_is_reobserved_even_when_card_unchanged(self):
        row = dict(card("old"), degree="Example degree")
        row["card_evidence"] = {"company": row["company"], "degree": row["degree"]}
        driver = ReviewTab([{"jobs": [row]}])
        driver.card_exclusions = {"old": dict(row, evidence={"degree": row["degree"]})}
        window = driver.collect({"old"}, {}, loaded_only=True)
        self.assertEqual(["old"], [job["jobId"] for job in window["changed_cards"]])

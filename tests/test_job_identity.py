"""Offline card, detail and approval comparisons for the same BOSS vacancy."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from browser import Browser, BrowserError
from browser import approved_detail_matches


ROOT = Path(__file__).resolve().parents[1]
URL = "https://www.zhipin.com/web/geek/jobs"
CARD = {"jobId": "fictional-id", "title": "Agent  ML研发", "company": "示例科技", "source_url": URL, "page_order": 0}
APPROVED = dict(CARD, title="Agent ML 研发", company="示例 科技")


class JobIdentity(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the offline page instruction")
    def test_company_index_and_homepage_prove_identity_only_after_the_platform_gate(self):
        program = r"""
const fs = require("node:fs"), vm = require("node:vm");
const source = fs.readFileSync("page-ops.js", "utf8"), plan = JSON.parse(fs.readFileSync("plan.json", "utf8"));
const account = {innerText:"Current User", closest:()=>null, getClientRects:()=>[1]};
const nodes = new Map([[plan.selectors.user.split(",")[0].trim(), [account]]]);
const document = {body:{innerText:""}, querySelectorAll:key=>nodes.get(key)||[]};
const location = new URL("https://"+plan.urls.host+"/gongsi/");
const run = vm.runInNewContext(source, {document, location, URL, URLSearchParams, getComputedStyle:()=>({visibility:"visible"})});
const inspect = (op="inspect", user="Current User")=>run(plan,op,{identityOnly:true,expectedUser:user},"chrome",false);
const observed = inspect();
if (Object.keys(observed).sort().join(",") !== "target_url,url,user") throw Error("unexpected identity-only data");
const company = observed.user, wrong = inspect("inspect","Other User").error, cards = inspect("cards").error;
nodes.set(plan.selectors.security_frame, [account]); const captcha = inspect().error;
nodes.delete(plan.selectors.security_frame); location.pathname = "/"; const home = inspect().user;
location.pathname = "/unexpected"; const unknown = inspect().error;
console.log(JSON.stringify([company, wrong, cards, captcha, home, unknown]));
"""
        result = subprocess.check_output(["node", "-e", program], cwd=ROOT)
        self.assertEqual(["Current User", "account_mismatch", "wrong_landing", "risk_control",
                          "Current User", "wrong_landing"], json.loads(result))

    def test_first_profile_binding_requires_the_complete_displayed_account(self):
        driver = Browser()
        with self.assertRaises(BrowserError) as err:
            driver.check_profile({"user": "Example User Two"}, {"user_name": "Example User"})
        self.assertEqual("account_mismatch", err.exception.code)
        self.assertFalse(driver.expected_user)

    def align(self, job, *cards):
        driver = Browser()
        with patch.object(driver, "surface", return_value=list(cards)):
            return driver.align_card(job, allow_rebind=False)

    def test_card_formatting_keeps_actual_card_and_repositioned_index(self):
        card = dict(CARD, title=" Agent\u00a0\t ML研发 ", page_order=3)
        match = self.align(APPROVED, dict(CARD), card, dict(CARD, jobId="different"))
        self.assertEqual(CARD["jobId"], match["jobId"])
        match = self.align(dict(APPROVED, page_order=3), dict(CARD), card)
        self.assertEqual(card["title"], match["title"])
        self.assertEqual(4, match["page_index"])

    def test_real_or_ambiguous_card_conflicts_cannot_use_a_matching_title(self):
        for cards, expected_code in (
            ([dict(CARD, jobId="another")], "job_identity_unverified"),
            ([dict(CARD, company="示例科技集团")], "job_identity_unverified"),
            ([dict(CARD, title="Agent C++研发")], "job_identity_unverified"),
            ([dict(CARD, title="AgentML研发")], "job_identity_unverified"),
            ([CARD, dict(CARD, title="Agent ML运维")], "job_identity_unverified"),
            ([CARD, dict(CARD, company="另一家公司")], "job_identity_unverified"),
            ([dict(CARD, source_url=URL + "?query=X")], "wrong_landing"),
            ([], "stale_job"),
        ):
            with self.subTest(cards=cards), self.assertRaises(BrowserError) as err:
                self.align(APPROVED, *cards)
            self.assertEqual(expected_code, err.exception.code)

    def test_approval_tolerates_name_layout_only(self):
        prior = {"jobId": CARD["jobId"], "account_name": "Example User", "source_url": URL,
                 "jd_text": "Analyze ML systems.", "company": APPROVED["company"], "job_title": APPROVED["title"]}
        live = dict(prior, company=CARD["company"], job_title=CARD["title"])
        self.assertTrue(approved_detail_matches(prior, live))
        for field, value in (("job_title", "Agent ML运维"), ("job_title", "Agent ml研发"),
                             ("company", "示例科技集团"), ("jobId", "fictional-id-2"),
                             ("account_name", "Example  User"), ("source_url", URL+"?query=x"),
                             ("jd_text", "Analyze  ML systems."), ("company", None),
                             ("experience", "Changed condition"), ("degree", "Changed condition")):
            with self.subTest(field=field, value=value):
                self.assertFalse(approved_detail_matches(prior, dict(live, **{field: value})))

    def test_legacy_approval_ignores_only_the_closely_identified_recruiter_badge(self):
        def snapshot(presence, duties="在线"):
            return {"jobId": "fixture", "account_name": "User", "company": "Example",
                    "jd_text": f"{duties}\nExample recruiter\n{presence}\nExample · Recruiter",
                    "boss_name": f"Example recruiter\n{presence}"}
        prior = snapshot("在线")
        self.assertTrue(approved_detail_matches(prior, snapshot("刚刚活跃")))
        self.assertFalse(approved_detail_matches(prior, snapshot("刚刚活跃", duties="刚刚活跃")))
        self.assertFalse(approved_detail_matches(prior, dict(snapshot("刚刚活跃"), boss_name="Different recruiter")))

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the offline page instruction")
    def test_page_instruction_checks_card_and_detail_against_the_same_job(self):
        # No browser, extension or network. Execute the shipped detail instruction on a tiny DOM.
        fixture = r"""
const fs = require('node:fs'), vm = require('node:vm');
const plan = JSON.parse(fs.readFileSync('plan.json', 'utf8'));
const s = plan.selectors;
function element(innerText = '') {
  return {innerText, dataset: {}, children: new Map(),
    querySelectorAll(sel) { return this.children.get(sel) || []; },
    closest: () => null, contains(other) { return other === this; }, matches: () => false,
    getClientRects: () => [1]};
}
const job = JSON.parse(process.argv[1]), card = element(), panel = element(), document = element();
const title = element('Agent\u00a0 ML研发'), company = element('示例科技');
card.__vue__ = {$props: {data: {encryptJobId: job.jobId, jobName: title.innerText, brandName: company.innerText}}};
document.body = element();
document.children.set(s.cards, [card]);
document.children.set(s.panels, [panel]);
panel.children.set(s.panel_title, [title]);
panel.children.set(s.panel_company, [company]);
panel.children.set(s.body, [element('Fictional project description.')]);
const run = vm.runInNewContext(fs.readFileSync('page-ops.js', 'utf8'),
  {document, location: new URL(job.source_url), URL, URLSearchParams, getComputedStyle: () => ({visibility:'visible'})});
panel.dataset.jobId = job.jobId;
const detail = () => run(plan, 'detail', job, 'chrome', false);
const good = detail();
// A nested recruiter block can copy a transient badge into the description.
const description = panel.children.get(s.body)[0];
const originalDescription = description.innerText;
const recruiter = element(), byline = element();
panel.children.set(s.panel_boss, [recruiter]);
recruiter.children.set(s.panel_boss_name, [byline]);
for (const badge of ['在线','刚刚活跃']) {
  byline.innerText = 'Example recruiter\n' + badge;
  description.innerText = 'Duties\n在线\n' + byline.innerText + '\n' + company.innerText + ' · Recruiter';
  if (detail().jd_text !== 'Duties\n在线\nExample recruiter\n' + company.innerText + ' · Recruiter')
    throw Error('Recruiter presence changed the job description or the actual duty was removed');
}
description.innerText = originalDescription;
panel.children.delete(s.panel_boss);
title.innerText = 'AgentML研发';
const joinedTitle = detail();
title.innerText = 'Agent ml研发';
const differentCase = detail();
title.innerText = job.title;
// Both native action decisions see the field in the mounted card at click time.
const model = card.__vue__.$props.data, start = element(plan.words.start[0]);
const draft = element(plan.words.draft[0]), send = element(plan.words.send[0]);
const clicks = [];
start.click = () => clicks.push('begin');
send.click = () => clicks.push('send');
panel.children.set(s.start_chat, [start]);
draft.children.set(s.dialog_button, [send]);
model.brandIndustry = 'Fixture field at approval';
model.salaryDesc = '10-12K';
const approved = detail();
document.children.set(s.user.split(',')[0].trim(), [element('Account X')]);
const action = op => run(plan, op, {...job, expectedUser:'Account X', expectedJD:approved.jd_text,
  approvedFields:{industry:approved.industry, salary_decrypted:approved.salary_decrypted}}, 'chrome', false);
model.brandIndustry = 'Changed field';
const staleBegin = action('begin');
model.brandIndustry = approved.industry;
const validBegin = action('begin');
document.children.set(s.dialog, [draft]);
model.salaryDesc = '6-8K';
const staleSend = action('send');
model.salaryDesc = approved.salary_decrypted;
const validSend = action('send');
document.children.set(s.dialog, []);
document.children.set(s.user.split(',')[0].trim(), [element('Account X')]);
const wrongAccount = run(plan, 'begin', {...job, expectedUser:'AccountX'}, 'chrome', false);
document.scrollingElement = {scrollTop:0, clientHeight:80, scrollHeight:80};
card.children.set(s.card_employer, [company]);
card.children.set(s.card_salary, [element(model.salaryDesc)]);
card.children.set(s.card_city, [element('Fixture City')]);
model.cityName = 'Fixture City';
model.jobDegree = 'Visible degree';
card.children.set(s.card_tags, [element('Visible degree')]);
const facts = () => run(plan, 'cards', {...job, cardEvidence:true}, 'chrome', false).jobs[0].card_evidence;
const confirmed = facts();
model.brandName = 'Changed employer';
model.cityName = 'Unshown city';
card.children.set(s.card_salary, [element('Different')]);
const ambiguous = facts();
model.brandName = company.innerText;
panel.dataset.jobId = 'unrelated-id';
const wrongId = detail();
panel.dataset.jobId = job.jobId;
company.innerText = '其他公司';
const wrongCompany = detail();
company.innerText = '示例科技';
title.innerText = 'Agent ML运维';
const wrongTitle = detail();
card.__vue__.$props.data.jobName = 'Agent ML运维';
const wrongCard = detail();
const namesake = element(), unrelated = element();
namesake.__vue__ = {$props:{data:{encryptJobId:"namesake", jobName:job.title, brandName:"Other employer"}}};
unrelated.__vue__ = {$props:{data:{encryptJobId:"different", jobName:"Different role", brandName:"Third employer"}}};
document.children.set(s.cards, [unrelated, card, namesake]);
const focus = run(plan, "cards", {focusId:job.jobId, focusTitle:job.title}, "chrome", false);
if (focus.total_rows !== 3 || JSON.stringify(focus.jobs.map(x=>x.jobId)) !== JSON.stringify([job.jobId, "namesake"])
    || focus.jobs[1].page_order !== 2 || focus.jobs[1].company !== "Other employer") throw Error("Lost competing card");
console.log(JSON.stringify([good, wrongId, wrongCompany, wrongTitle, wrongCard,
  approved.industry, staleBegin, validBegin, staleSend, validSend, clicks, confirmed, ambiguous,
  joinedTitle, differentCase, wrongAccount]));
"""
        result = subprocess.run(["node", "-e", fixture, json.dumps(APPROVED)], cwd=ROOT, capture_output=True, check=True)
        (good, wrong_id, wrong_company, wrong_title, wrong_card, industry, stale_begin,
         valid_begin, stale_send, valid_send, clicks, confirmed, ambiguous, joined_title, different_case,
         wrong_account) = json.loads(result.stdout)
        self.assertTrue(good["ready"])
        self.assertEqual("panel_id", good["identity_basis"])
        for rejected in (wrong_id, wrong_company, wrong_title, joined_title, different_case):
            self.assertFalse(rejected["ready"])
        self.assertEqual("account_mismatch", wrong_account["error"])
        self.assertEqual("job_identity_unverified", wrong_card["error"])
        self.assertEqual("Fixture field at approval", industry)
        self.assertEqual(("stale_job", "stale_job"), (stale_begin["error"], stale_send["error"]))
        self.assertTrue(valid_begin["clicked"] and valid_send["clicked"])
        self.assertEqual(["begin", "send"], clicks)
        self.assertEqual({"company": CARD["company"], "salary": "10-12K", "degree": "Visible degree", "city": "Fixture City"}, confirmed)
        self.assertEqual({"degree": "Visible degree"}, ambiguous)

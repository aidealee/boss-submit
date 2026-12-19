"""Offline card, detail and approval comparisons for the same BOSS vacancy."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from browser import Browser, BrowserError
from browser import approved_detail_matches


ROOT = Path(__file__).resolve().parents[1]
URL = "https://www.zhipin.com/web/geek/jobs"
CARD = {"jobId": "fictional-id", "title": "Agent  ML研发", "company": "示例科技", "source_url": URL, "page_order": 0}
APPROVED = dict(CARD, title="Agent ML 研发", company="示例 科技")


class JobIdentity(unittest.TestCase):
    def test_detail_intent_survives_process_exit_before_navigation_returns(self):
        from scripts.serial_loop import parser
        from workflow import Workflow
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = parser().parse_args(["--step", "resume"])
            flow = Workflow(root, args)
            src = dict(tab_id=5, created_in_round="round", url=URL, session="session", borrowed=False)
            flow.s.update(round_id="round", bridge_session="session", account_name="Fixture User", source_tabs={"5": src})
            browser = Browser(tab_id=5, expected_url=URL)
            browser.expected_user = "Fixture User"
            browser.saved_detail_owned_tab = 5
            browser.checkpoint_saved_visit = flow.checkpoint_saved_visit
            job = dict(CARD, source_tab_id=5, href="/job_detail/fictional-id.html")
            job["recheck_detail_url"] = Browser.saved_detail_url(job)
            def interrupted(name, args):
                if name == "attach_tab":
                    return {"tabId": 5, "borrowed": False, "url": URL}
                self.assertEqual("navigate", name)
                raise SystemExit("fixture interruption")
            with patch.object(browser, "_verified_page", return_value={"user": browser.expected_user}), \
                    patch.object(browser, "_command", side_effect=interrupted), self.assertRaises(SystemExit):
                browser.read_saved_detail(job)
            resumed = Workflow(root, args)
            self.assertEqual(job["jobId"], resumed.saved_visit(5)["job"]["jobId"])
            self.assertFalse(resumed.saved_visit(5)["pending_receipt"])
            # A committed unknown prevents another send without reserving this list tab.
            resumed.ledger.record("session", job, "unknown", decision="APPROVE", operation_id="original", round_id="round")
            self.assertTrue(resumed.ledger.seen(job["jobId"]))
            self.assertFalse(resumed.saved_visit(5)["pending_receipt"])
            self.assertEqual(["original"], [r["operation_id"] for r in resumed.ledger.unresolved_attempts(job_id=job["jobId"])])
            resumed.s["inflight"] = {"jobId": job["jobId"]}
            self.assertTrue(resumed.saved_visit(5)["pending_receipt"])
            for update in ({"retained_tab_ids": [5]}, {"account_name": "Other"}, {"bridge_session": "new"},
                           {"round_id": "other"}, {"source_tabs": {"5": dict(src, url=URL + "?query=new")}}):
                with self.subTest(update=update), patch.dict(resumed.s, update):
                    self.assertIsNone(resumed.saved_visit(5))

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

    def test_archived_link_is_bound_to_the_original_card_id(self):
        path = "/job_detail/fixture.html"
        job = dict(jobId="fixture", href=path + "?tracking=discarded")
        canonical = "https://www.zhipin.com" + path
        self.assertEqual(Browser.saved_detail_url(job), canonical)
        for url in ("//www.zhipin.com.invalid" + path, "http://www.zhipin.com" + path,
                    canonical + "/../other", "/job_detail/other.html", "javascript:void(0)", None):
            with self.subTest(url=url):
                self.assertFalse(Browser.saved_detail_url(dict(job, href=url)))

    def test_native_opaque_suffix_requires_the_exact_official_card_link(self):
        key = "fixture_123-A~"
        url = "https://www.zhipin.com/job_detail/"+key+".html"
        job = dict(jobId=key,href=url+"?tracking=discarded")
        self.assertEqual(url,Browser.saved_detail_url(job))
        self.assertTrue(Browser.can_route_job_id(job))
        for href in ("", None, url.replace("zhipin.com","zhipin.com.invalid"),
                     url.replace(key,key[:-1]),url.replace("~","%7E"),
                     url.replace("https:","http:"),url.replace("/job_detail/","/other/")):
            with self.subTest(href=href):
                self.assertFalse(Browser.saved_detail_url(dict(job,href=href)))
                self.assertFalse(Browser.can_route_job_id(dict(job,href=href)))
        for malformed in ("a~~","a~b","a/b","../a","a%7E","a?x","a#x","a;run","-a~","a~\n","~","a～"):
            with self.subTest(malformed=malformed):
                row = dict(jobId=malformed,href=f"/job_detail/{malformed}.html")
                self.assertFalse(Browser.saved_detail_url(row))
                self.assertFalse(Browser.can_route_job_id(row))
        self.assertTrue(Browser.can_route_job_id({"jobId":"legacy-plain_1"}))

    def test_saved_detail_visit_never_navigates_a_borrowed_or_unowned_tab(self):
        browser = Browser(tab_id=5)
        path = "/job_detail/fixture.html"
        job = dict(jobId="fixture", href=path, recheck_detail_url="https://www.zhipin.com"+path)
        for marker, borrowed in ((None, None), (6, None), (5, 5)):
            browser.saved_detail_owned_tab, browser.borrowed_tab = marker, borrowed
            with self.subTest(marker=marker, borrowed=borrowed), patch.object(browser, "_command") as command:
                with self.assertRaises(BrowserError) as caught:
                    browser.read_saved_detail(job)
                self.assertEqual(caught.exception.code, "stale_job")
                command.assert_not_called()

    def test_saved_detail_keeps_receipt_if_source_restore_fails(self):
        browser = Browser(tab_id=5, expected_url=URL)
        browser.expected_user = "Fixture User"
        browser.saved_detail_owned_tab = 5
        job = dict(jobId="fixture", href="/job_detail/fixture.html", source_url=URL, source_tab_id=5)
        link = job["recheck_detail_url"] = Browser.saved_detail_url(job)
        approved = dict(detail_url=link, identity_basis="saved_link_id_title_company")
        receipt = dict(status="success", evidence_kind="delivery_notice")
        ops = []
        def command(name,args):
            ops.append((name,args.get("url")))
            if name == "attach_tab":
                return dict(tabId=5, borrowed=False, url=URL if len(ops)==1 else link)
            return dict(tabId=5)
        platform = BrowserError("risk_control","fixture")
        live = dict(approved, ready=True, account_name="Fixture User", jd_text="Duties", full_text="Duties",
                    jobId="fixture", jd_section_found=True, has_more=False, jd_clipped=False)
        with patch.object(browser,"_op") as action, patch.object(browser,"_command",side_effect=command), \
                patch.object(browser,"_wait_detail",side_effect=[dict(live,has_more=True),live]), \
                patch.object(browser,"_verified_page",side_effect=[{"user":"Fixture User"},platform]), \
                patch.object(browser,"_deliver",return_value=receipt):
            outcome = browser.deliver(job,approved)
        action.assert_called_once_with("expand",job)
        self.assertEqual(outcome["status"], "success")
        self.assertEqual(outcome["source_restore_error"]["code"], "risk_control")
        self.assertEqual(ops, [("attach_tab", None),("navigate",link),("attach_tab", None),("navigate",URL)])

    def test_interrupted_owned_detail_trip_rechecks_identity_then_restores_bound_filters(self):
        browser = Browser(tab_id=5, expected_url=URL)
        browser.expected_user = "Fixture User"
        job = dict(CARD, source_tab_id=5, href="/job_detail/fictional-id.html")
        link = job["recheck_detail_url"] = Browser.saved_detail_url(job)
        visit = dict(job=job, account=browser.expected_user, pending_receipt=False)
        browser.saved_visit = lambda tid: visit if tid == 5 else None
        browser.checkpoint_saved_visit = Mock()
        visible = dict(tabId=5, url=link, borrowed=False)
        live = dict(ready=True, account_name=browser.expected_user, detail_url=link, jobId=job["jobId"],
                    identity_basis="saved_link_id_title_company")
        filters = [{"group": "example group", "value": "example value"}]
        with patch.object(browser, "_navigation_tabs", return_value=[visible]), \
                patch.object(browser, "_command", return_value=visible) as cmd, \
                patch.object(browser, "_op", return_value=live) as observe, \
                patch.object(browser, "restore_filters", return_value={"target_url": URL, "user": browser.expected_user}) as restore:
            for flag, value, code in (("pending_receipt", True, "stale_job"), ("borrowed", True, "wrong_landing"),
                                       ("url", link + "?different=1", "wrong_landing"),
                                       ("account_name", "other", "account_mismatch"), ("jobId", "other", "job_identity_unverified")):
                obj = visit if flag in visit else visible if flag in visible else live
                with self.subTest(flag=flag), patch.dict(obj, {flag: value}):
                    with self.assertRaises(BrowserError) as caught:
                        browser.return_to_source({}, None, URL, 5, filters)
                    self.assertEqual(code, caught.exception.code)
                    self.assertNotIn("navigate", [c.args[0] for c in cmd.call_args_list])
                    browser.checkpoint_saved_visit.assert_not_called()
                    cmd.reset_mock()
            with patch.object(browser, "_op", side_effect=BrowserError("risk_control", "Fixture gate")):
                with self.assertRaises(BrowserError) as caught:
                    browser.return_to_source({}, None, URL, 5, filters)
                self.assertEqual("risk_control", caught.exception.code)
                self.assertNotIn("navigate", [c.args[0] for c in cmd.call_args_list])
            cmd.reset_mock()
            page = browser.return_to_source({}, None, URL, 5, filters)
            self.assertEqual(URL, page["target_url"])
            self.assertEqual(["attach_tab", "navigate"], [c.args[0] for c in cmd.call_args_list])
            self.assertEqual({"tabId": 5, "url": URL}, cmd.call_args.args[1])
            observe.assert_called_with("detail", job)
            restore.assert_called_once_with({}, None, filters, source_url=URL)
            browser.checkpoint_saved_visit.assert_called_once_with(job, False)

    def test_receipt_page_is_verified_and_left_intact_when_switching_to_available_source(self):
        browser = Browser(tab_id=5, expected_url=URL)
        browser.expected_user = "Fixture User"
        job = dict(CARD, source_tab_id=5, href="/job_detail/fictional-id.html")
        link = job["recheck_detail_url"] = Browser.saved_detail_url(job)
        visit = dict(job=job, account=browser.expected_user, pending_receipt=True)
        browser.saved_visit = lambda tid: visit if tid == 5 else None
        browser.checkpoint_saved_visit = Mock()
        pages = {5: dict(tabId=5, url=link, borrowed=False), 6: dict(tabId=6, url=URL, borrowed=False)}
        def attach(name, args):
            self.assertEqual("attach_tab", name)
            return pages[args["tabId"]]
        live = dict(ready=True, account_name=browser.expected_user, detail_url=link, jobId=job["jobId"],
                    identity_basis="saved_link_id_title_company")
        with patch.object(browser, "_navigation_tabs", return_value=list(pages.values())), \
                patch.object(browser, "_op", return_value=live), patch.object(browser, "_command", side_effect=attach), \
                patch.object(browser, "_verified_page", return_value={"user": browser.expected_user, "target_url": URL}), \
                patch.object(browser, "check_profile"):
            browser.return_to_source({}, None, URL, 6)
        self.assertEqual(6, browser.tab_id)
        browser.checkpoint_saved_visit.assert_not_called()
        browser.tab_id = 5
        with patch.object(browser, "_navigation_tabs", return_value=[pages[6]]), \
                patch.object(browser, "_command", side_effect=attach), \
                patch.object(browser, "_verified_page", return_value={"user": browser.expected_user, "target_url": URL}), \
                patch.object(browser, "check_profile"):
            browser.return_to_source({}, None, URL, 6)
        self.assertEqual(6, browser.tab_id)
        browser.checkpoint_saved_visit.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js executes the shipped page operation offline")
    def test_archived_detail_requires_current_account_id_employer_title_and_complete_body(self):
        fixture = r"""
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const plan = JSON.parse(fs.readFileSync("plan.json")), s = plan.selectors, script = fs.readFileSync("page-ops.js","utf8");
function el(innerText="") {
  return {innerText, children:new Map(), querySelectorAll(sel){return this.children.get(sel)||[]},
          closest:()=>null, matches:()=>false, getClientRects:()=>[1], getAttribute:()=>null};
}
const document=el(); document.body=el(); const banner=el(), section=el(), employer=el(), desc=el("Perform work."),
      heading=el("职位描述"), account=el("Fixture User"), start=el(plan.words.start[0]);
const employerLink=el("Example"), title=el("Engineer");
let clicks=0; start.click=()=>{clicks++};
document.children.set(s.user.split(",")[0].trim(),[account]);
document.children.set(".job-banner",[banner]); document.children.set(".sider-company",[employer]);
document.children.set(".job-detail .job-detail-section",[section]);
banner.children.set("h1",[title]); banner.children.set(".btn-startchat",[start]);
employer.children.set(".company-info a",[employerLink]); section.children.set("h3",[heading]);
section.children.set(".job-sec-text",[desc]);
const savedDetailUrl="https://www.zhipin.com/job_detail/fixture.html";
const location=new URL(savedDetailUrl), run=vm.runInNewContext(script,{location,URL,URLSearchParams,
  getComputedStyle:node=>({visibility:"visible",overflowY:node.overflow||"visible"}),document});
const job={savedDetailUrl,jobId:"fixture",title:"Engineer",company:"Example",expectedUser:"Fixture User",
           source_url:"https://www.zhipin.com/web/geek/jobs"};
const read=(op,patch={})=>run(plan,op,{...job,...patch},"chrome",false);
assert.equal(read("detail").jd_text,desc.innerText);
assert.equal(read("locate").error,"wrong_landing");
assert.equal(read("detail",{jobId:"other"}).error,"wrong_landing");
assert.equal(read("detail",{expectedUser:"Different"}).error,"account_mismatch");
assert.equal(read("detail",{company:"Other"}).ready,false);
assert.equal(read("detail",{title:"Manager"}).ready,false);
assert.equal(read("begin",{expectedJD:"Prior duties"}).error,"stale_job");
heading.innerText="公司介绍"; assert.equal(read("detail").ready,false);
heading.innerText="职位描述";desc.overflow="hidden";desc.scrollHeight=25;desc.clientHeight=10;
assert.equal(read("begin").error,"incomplete_jd"); assert.equal(clicks,0);
desc.overflow="visible"; assert.equal(read("begin",{expectedJD:desc.innerText}).clicked,true); assert.equal(clicks,1);
"""
        subprocess.run(["node", "-e", fixture], cwd=ROOT, check=True, capture_output=True, encoding="utf-8")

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
const departed = run(plan, "cards", {focusId:"departed", focusTitle:job.title}, "chrome", false);
if (focus.mounted_ids || JSON.stringify(departed.mounted_ids)!==JSON.stringify(["different",job.jobId,"namesake"]))
  throw Error("Missing or unscoped current-window ID evidence");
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

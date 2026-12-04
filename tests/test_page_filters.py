"""Synthetic filter widgets, Chrome tabs and source URLs. No browser is contacted."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from browser import Browser, BrowserError
from test_full_jd_browser import ReviewTab, card


ROOT = Path(__file__).resolve().parents[1]
RECOMMEND = "https://www.zhipin.com/web/geek/jobs"
SEARCH = "https://www.zhipin.com/web/geek/job?query=keywordA"
PROFILE = {"location_mode": "any", "screening_mode": "full_jd_first"}
CHOICE = {"group": "Group A", "value": "Option A"}


class FilterTabs(Browser):
    def __init__(self):
        super().__init__(tab_id=10, expected_url=RECOMMEND)
        self.borrowed_tab = 10
        self.expected_user = "fixture"
        self.known_keep_metadata = False
        self.tabs = {10: self.tab(10, RECOMMEND, True)}
        self.trace = []
        self.delta = {"option": "a"}
        self.option_key = ""
        self.user = "fixture"
        self.risk = None
        self.timing = dict(self.timing, panel_poll_seconds=0, locate_wait_seconds=0, page_ready_seconds=.05)

    @staticmethod
    def tab(tid, url, borrowed):
        return {"tabId": tid, "url": url, "selected": False, "borrowed": borrowed}

    def _command(self, action, args=None, **kwargs):
        if action in {"list_tabs", "list_browser_tabs"}:
            return {"tabs": list(self.tabs.values())}
        if action == "navigate":
            tid = max(self.tabs) + 1 if args.get("newTab") else args["tabId"]
            self.tabs[tid] = self.tab(tid, args["url"], False)
            return {"tabId": tid, "url": args["url"]}
        if action == "attach_tab":
            return self.tabs[args["tabId"]]
        raise AssertionError(action)

    def _op(self, name, arg=None):
        arg = arg or {}
        self.trace.append(name)
        if self.risk:
            raise BrowserError(self.risk, "fixture")
        tab = self.tabs[self.tab_id]
        url = self._page_key(tab["url"])
        page = {"url": tab["url"], "target_url": url, "city_code": "", "user": self.user}
        if name == "filter_state":
            return dict(page, states=[{"state": "selected" if tab["selected"] else "available", "key":self.option_key}])
        if name == "filter_choose":
            assert self.expected_user == self.user and arg["source_url"] == url
            tab["selected"] = True
            parts = urlsplit(url)
            tab["url"] = parts._replace(query=urlencode(dict(parse_qsl(parts.query)) | self.delta)).geturl()
            return {"acted": True}
        if self.expected_url and self.expected_url != url:
            raise BrowserError("wrong_landing", "fixture URL drift")
        if self.page_filters and not tab["selected"]:
            raise BrowserError("page_filter_unverified", "fixture selection drift")
        if name == "inspect":
            return dict(page, rows=1, empty=False)
        if name == "cards":
            return {"jobs": [{"jobId":"row", "title":"Fixture", "company":"Fixture Co",
                              "page_order":0, "source_url":url}]}
        if name == "detail":
            return {"jobId":"row", "job_title":"Fixture", "jd_text":"Fixture description",
                    "full_text":"Fixture description", "source_url":url, "account_name":self.user,
                    "identity_basis":"panel_id", "jd_section_found":True, "has_more":False,
                    "jd_clipped":False, "ready":True}
        if name in {"select","expand","locate"}:
            return {}
        raise AssertionError(name)


class FilteredPages(unittest.TestCase):
    def test_search_is_bound_after_filters_and_full_jd_is_read(self):
        browser = FilterTabs()
        marks = []
        browser.on_filter_pending = marks.append
        page = browser.open(PROFILE, "keywordA", page_filters=[CHOICE])
        self.assertEqual(SEARCH + "&option=a", browser.tabs[page["tabId"]]["url"])
        self.assertEqual("option", page["applied_filters"][0]["query_key"])
        self.assertTrue(all(m["base_url"] == SEARCH for m in marks))
        self.assertEqual(("fixture", SEARCH), (marks[-1]["account_name"], marks[-1]["base_url"]))
        self.assertIsNone(browser.pending_filter_page)
        detail = browser.read_complete(dict(browser.surface()[0], source_tab_id=page["tabId"]))
        self.assertEqual(("row", browser.expected_url), (detail["jobId"], detail["source_url"]))
        self.assertLess(browser.trace.index("filter_choose"), browser.trace.index("detail"))

    def test_restore_missing_selection_and_accept_preselected_registered_change(self):
        browser = FilterTabs()
        spec = [dict(CHOICE, query_key="option")]
        page = browser.restore_filters(PROFILE, None, spec, source_url=RECOMMEND)
        browser.trace.clear()
        browser.restore_filters(PROFILE, None, spec, source_url=RECOMMEND)
        self.assertNotIn("filter_choose", browser.trace)
        browser.tabs[10].update(url=RECOMMEND, selected=False)
        restored = browser.restore_filters(PROFILE, None, spec, source_url=page["target_url"])
        self.assertEqual(page["target_url"], restored["target_url"])
        self.assertIn("filter_choose", browser.trace)

    def test_other_query_deltas_wrong_keyword_account_and_challenge_block_the_batch(self):
        changes = [({"other": "value", "option": "a"}, "wrong_landing"),
                   ({"query": "different"}, "wrong_landing"), ({"city": "different"}, "wrong_landing")]
        for delta, expected in changes:
            with self.subTest(delta=delta):
                driver = FilterTabs()
                driver.delta = delta
                with self.assertRaises(BrowserError) as err:
                    driver.open(PROFILE, "keywordA", page_filters=[dict(CHOICE, query_key="option")])
                self.assertEqual(expected, err.exception.code)
        for user, risk, expected in [("changed",None,"account_mismatch"), ("fixture","risk_control","risk_control")]:
            driver = FilterTabs()
            driver.user, driver.risk = user, risk
            with self.assertRaises(BrowserError) as err:
                driver.restore_filters(PROFILE, None, [CHOICE], source_url=RECOMMEND)
            self.assertEqual(expected, err.exception.code)
            self.assertNotIn("filter_choose", driver.trace)

    def test_manually_selected_control_can_supply_its_observed_query_key(self):
        driver = FilterTabs()
        driver.option_key = "option"
        driver.tabs[10].update(url=RECOMMEND+"?option=a", selected=True)
        page = driver.restore_filters(PROFILE, None, [CHOICE], source_url=RECOMMEND)
        self.assertEqual("option",page["applied_filters"][0]["query_key"])
        self.assertNotIn("filter_choose",driver.trace)
        driver.tabs[10]["url"] += "&unrelated=altered"
        with self.assertRaises(BrowserError) as error:
            driver.restore_filters(PROFILE, None, [CHOICE], source_url=RECOMMEND)
        self.assertEqual("wrong_landing",error.exception.code)

    def test_only_scoped_page_end_or_empty_is_a_verified_exhaustion(self):
        for listed, scoped in [({"jobs":[card("sample")],"end":"fixture"},False),
                               ({"jobs":[card("sample")],"end":"fixture","list_end_verified":True},True),
                               ({"jobs":[],"empty":True,"list_empty_verified":True},True)]:
            tab = ReviewTab([listed])
            result = tab.collect([],{},full_jd_first=True)
            self.assertEqual(scoped,result["state"]["exhaust_verified"])
            final = tab.collect([],result["state"],full_jd_first=True,loaded_only=True)
            self.assertEqual(scoped,final["state"]["exhaust_verified"])
        tab = ReviewTab([{"jobs":[card("sample")]}])
        result = tab.collect([],{"total_scrolls":tab.timing["max_total_scrolls"]},full_jd_first=True)
        self.assertTrue(result["state"]["exhausted"])
        self.assertFalse(result["state"]["exhaust_verified"])

    def test_retained_sources_return_to_registered_tab_and_fail_closed_after_external_navigation(self):
        browser = FilterTabs()
        browser.retain_source_tabs = True
        recommendation = browser.open(PROFILE, page_filters=[CHOICE])
        first = browser.open(PROFILE, "keywordA", page_filters=[CHOICE])
        second = browser.open(PROFILE, "keywordB", page_filters=[CHOICE])
        self.assertEqual(3, len({p["tabId"] for p in [recommendation,first,second]}))
        for keyword, page in [(None,recommendation), ("keywordB",second), ("keywordA",first)]:
            actual = browser.return_to_source(PROFILE, keyword, page["target_url"], page["tabId"], page["applied_filters"])
            self.assertEqual((page["target_url"],page["tabId"]), (actual["target_url"],actual["tabId"]))
            self.assertEqual(keyword is None, actual["borrowed"])
        browser.tabs[second["tabId"]]["url"] += "&other=1"
        with self.assertRaises(BrowserError) as conflict:
            browser.return_to_source(PROFILE, "keywordB", second["target_url"], second["tabId"], second["applied_filters"])
        self.assertEqual("wrong_landing", conflict.exception.code)
        del browser.tabs[second["tabId"]]
        with self.assertRaises(BrowserError) as missing:
            browser.return_to_source(PROFILE, "keywordB", second["target_url"], second["tabId"], second["applied_filters"])
        self.assertEqual("stale_page", missing.exception.code)

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline DOM fixture")
    def test_real_page_operations_use_group_selection_and_bound_page_guards(self):
        program = """
const fs=require('node:fs'),vm=require('node:vm');
const plan=JSON.parse(fs.readFileSync('plan.json','utf8')),s=plan.selectors;
function node(innerText='',attrs={}) {
  return {innerText,tagName:'DIV',nodes:new Map(),getAttribute:k=>attrs[k]||null,
    getClientRects:()=>[1],querySelectorAll(k){return this.nodes.get(k)||[]},
    closest:()=>null,matches:()=>false,contains(x){return x===this}};
}
const doc=node(), group=node('',{'aria-label':'Group A'}), option=node('Option A');
const other=node('Option A'); other.click=()=>{throw Error('unscoped click')};
option.click=()=>{option.checked=true}; doc.body=node(); doc.getElementById=()=>null;
doc.nodes.set(s.filter_group+', select',[group]); group.nodes.set(s.filter_option,[option]);
doc.nodes.set(s.user.split(',')[0].trim(),[node('fixture')]); doc.nodes.set(s.filter_option,[other]);
const location=new URL('https://www.zhipin.com/web/geek/job?query=keywordA');
const run=vm.runInNewContext(fs.readFileSync('page-ops.js','utf8'),{
  document:doc,location,URL,URLSearchParams,getComputedStyle:()=>({visibility:'visible'})});
const filters=[{group:'Group A',value:'Option A'}];
const op=(name,more={})=>run(plan,name,{filters,expectedUser:'fixture',...more},'chrome',false);
const before=op('filter_state'), clicked=op('filter_choose',{source_url:location.href,index:0,action:'available'});
const after=op('filter_state'); option.checked=false;
const lost=op('inspect',{boundFilters:filters});
group.nodes.set(s.filter_option,[option,other]); const ambiguous=op('filter_state');
group.nodes.set(s.filter_option,[option]);
const anchor=node('Option A',{'href':'?query=keywordA&chosen=a'});
option.closest=sel=>sel==='a[href]'?anchor:null; option.checked=true;
location.searchParams.set('chosen','a');
const manual=op('filter_state',{filterBase:'https://www.zhipin.com/web/geek/job?query=keywordA'});
const extra=node('Different Choice'); extra.checked=true;
group.nodes.set(s.filter_option,[option,extra]); const overselected=op('filter_state');
doc.body.innerText=plan.words.end[0];
doc.scrollingElement={scrollTop:0,clientHeight:20,scrollHeight:20};
const footer=node(plan.words.end[0]), region=node();
region.contains=el=>el===footer;
doc.nodes.set(s.list_container,[region]); doc.nodes.set(s.list_status,[footer]);
footer.closest=sel=>sel===s.panels?region:null;
const detailMention=op('cards',{fullJdFirst:true});
footer.closest=()=>null; const realEnd=op('cards',{fullJdFirst:true});
console.log(JSON.stringify([before.states[0].state,clicked.acted,after.states[0].state,lost.error,ambiguous.states[0].state,
  manual.states[0].key,overselected.states[0].state,detailMention.list_end_verified,realEnd.list_end_verified]));
"""
        result = subprocess.check_output(["node","-e",program],cwd=ROOT)
        self.assertEqual(["available",True,"selected","page_filter_unverified","ambiguous",
                          "chosen","extra_selected",False,True],json.loads(result))

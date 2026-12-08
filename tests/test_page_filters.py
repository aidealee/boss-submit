"""Synthetic filter widgets, Chrome tabs and source URLs. No browser is contacted."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit
from unittest.mock import Mock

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
        self.hover_only = False
        self.hovered = set()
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
        if action == "mouse_click" and self.hover_only:
            assert args["selector"] == ".fixture-current" and args["focus_emulation"]
            self.hovered.add(args["tabId"])
            self.trace.append(action)
            return {"success": True}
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
            state = "selected" if tab["selected"] else "available"
            if self.hover_only and not tab["selected"] and self.tab_id not in self.hovered:
                state = "closed"
            return dict(page, states=[{"state": state, "key": self.option_key}])
        if name == "filter_choose":
            assert self.expected_user == self.user and arg["source_url"] == url
            if self.hover_only and self.tab_id not in self.hovered:
                assert arg["action"] == "closed"
                return {"acted": False, "pointer": ".fixture-current"}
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
            return {"account_name":self.user, "source_url":url, "jobs": [{"jobId":"row", "title":"Fixture", "company":"Fixture Co",
                              "page_order":0, "source_url":url}]}
        if name == "detail":
            return {"jobId":"row", "job_title":"Fixture", "jd_text":"Fixture description",
                    "full_text":"Fixture description", "source_url":url, "account_name":self.user,
                    "identity_basis":"panel_id", "jd_section_found":True, "has_more":False,
                    "jd_clipped":False, "ready":True}
        if name in {"select","expand","locate"}:
            return {}
        raise AssertionError(name)


class CitySearchTab(FilterTabs):
    """A search facet exposes the existing UI city in the URL on selection."""
    city = "101999001"
    filtered_url = RECOMMEND + "?city=" + city + "&option=a&query=keywordA"

    def __init__(self):
        super().__init__()
        self.expected_url = SEARCH
        self.tabs[10].update(url=SEARCH)
        self.option_key = "option"
        self.before = {"city_code": self.city, "city_name": "示例地区", "keyword": "keywordA"}
        self.after = dict(self.before)
        self.destination = self.filtered_url
        self.clicked = False
        self.selection_applied = True

    def _op(self, name, arg=None):
        page = super()._op(name, arg)
        if name == "filter_choose" and (arg or {}).get("action") == "available":
            self.clicked = True
            self.tabs[self.tab_id].update(url=self.destination, selected=self.selection_applied)
        if name == "filter_state":
            page["filter_context"] = self.after if self.clicked else self.before
        return page


class FilteredPages(unittest.TestCase):
    def test_cold_source_adopts_its_own_lost_create_reply_only_once(self):
        from workflow import Workflow
        driver = FilterTabs()
        driver.tabs[10]["active"] = True
        with TemporaryDirectory() as directory:
            state = {"round_id": "round", "phase": "queue", "round_plan": {"parallel_pages": 1}}
            flow = SimpleNamespace(s=state, root=Path(directory), cp=Mock())
            driver.allocate_list_tab = lambda url, **kw: Workflow.allocate_list_tab(flow, driver, url, **kw)
            command = driver._command
            def lost_reply(name, args=None, **kwargs):
                result = command(name, args, **kwargs)
                if name == "navigate":
                    raise BrowserError("bridge_error", "Lost the creation reply")
                return result
            driver._command = lost_reply
            with self.assertRaisesRegex(BrowserError, "Lost the creation reply"):
                driver.recover_list_tab(70, SEARCH)
            self.assertEqual({10, 11}, set(driver.tabs))
            self.assertNotIn("tab_id", state["opening_source_tab"])
            with self.assertRaises(BrowserError) as other:
                driver.recover_list_tab(71, SEARCH)
            self.assertEqual("page_limit_reached", other.exception.code)
            driver.recover_list_tab(70, SEARCH)
            self.assertEqual(11, driver.tab_id)
            self.assertEqual({10, 11}, set(driver.tabs))
            self.assertEqual(RECOMMEND, driver.tabs[10]["url"])
            Workflow.adopt_allocation(flow, 11)
            self.assertNotIn("opening_source_tab", state)

    def test_retained_tab_fills_serial_cap_without_touching_user_page(self):
        from workflow import Workflow
        driver = FilterTabs()
        with TemporaryDirectory() as directory:
            state = {"round_id": "round", "retained_tab_ids": [10], "round_plan": {"parallel_pages": 1}}
            flow = SimpleNamespace(s=state, root=Path(directory), cp=Mock())
            driver.allocate_list_tab = lambda url, **kw: Workflow.allocate_list_tab(flow, driver, url, **kw)
            with self.assertRaises(BrowserError) as error:
                driver.open(PROFILE, "keywordA", page_filters=[CHOICE])
            self.assertEqual("page_limit_reached", error.exception.code)
            self.assertNotIn("opening_source_tab", state)
            self.assertEqual([10], list(driver.tabs))

    def test_departing_source_can_lose_its_facet_but_not_its_route_or_account(self):
        for change in ("selection", "facet_url", "keyword", "other_param", "account", "risk"):
            with self.subTest(change=change):
                driver = FilterTabs()
                first = driver.open(PROFILE, "keywordA", page_filters=[CHOICE])
                tab = driver.tabs[first["tabId"]]
                tab["selected"] = False
                if change == "facet_url":
                    tab["url"] = SEARCH
                elif change == "keyword":
                    tab["url"] = tab["url"].replace("keywordA", "other")
                elif change == "other_param":
                    tab["url"] += "&unrelated=1"
                elif change == "account":
                    driver.user = "other"
                elif change == "risk":
                    driver.risk = "risk_control"
                if change in {"selection", "facet_url"}:
                    next_page = driver.open(PROFILE, "keywordB", page_filters=[dict(CHOICE, group="Next group")])
                    self.assertIn("query=keywordB", next_page["url"])
                    self.assertEqual("Next group", next_page["applied_filters"][0]["group"])
                    self.assertTrue(driver.tabs[next_page["tabId"]]["selected"])
                else:
                    with self.assertRaises(BrowserError) as err:
                        driver.open(PROFILE, "keywordB", page_filters=[CHOICE])
                    self.assertEqual({"account":"account_mismatch", "risk":"risk_control"}.get(change, "wrong_landing"),
                                     err.exception.code)
                    self.assertEqual(0, sum("query=keywordB" in t["url"] for t in driver.tabs.values()))

    def test_round_facets_can_replace_a_recommendation_entry_facet(self):
        driver = FilterTabs()
        driver.plan["urls"]["recommend"] = RECOMMEND + "?option=old"
        driver.option_key = "option"
        page = driver.open(PROFILE, page_filters=[dict(CHOICE, query_key="option")])
        self.assertEqual(10, page["tabId"])
        self.assertEqual(RECOMMEND + "?option=a", page["target_url"])
        self.assertTrue(driver.tabs[10]["selected"])

    def test_owned_new_search_can_land_with_its_requested_facet_already_applied(self):
        driver = CitySearchTab()
        driver.borrowed_tab, driver.created_tab_id = None, 10
        driver.tabs[10].update(url=driver.filtered_url, selected=True, borrowed=False)
        page = driver.restore_filters(PROFILE, "keywordA", [dict(CHOICE, query_key="option")], source_url=SEARCH)
        self.assertEqual(driver._page_key(driver.filtered_url), page["target_url"])
        self.assertNotIn("filter_choose", driver.trace)

    def test_detached_pending_tab_is_reattached_and_still_requires_its_actual_filter(self):
        required = [dict(CHOICE, query_key="option")]
        for selected in [True, False]:
            with self.subTest(selected=selected):
                driver = CitySearchTab()
                driver.tabs[10].update(url=driver.filtered_url, selected=selected)
                marker = dict(tabId=10, base_url=SEARCH, account_name="fixture", applied_filters=required)
                attached = []
                execute = driver._command
                def command(name, *args, **kwargs):
                    if name == "list_tabs" and not attached:
                        return {"tabs": []}
                    if name == "navigate":
                        self.fail("Recovery navigated a surviving tab")
                    if name == "attach_tab":
                        attached.append(args[0]["tabId"])
                    return execute(name, *args, **kwargs)
                driver._command = command
                driver.recover_list_tab(10, SEARCH, pending_filters=required, keyword="keywordA")
                driver.pending_filter_page = marker
                if selected:
                    self.assertEqual(10, driver.restore_filters(PROFILE, "keywordA", required, source_url=SEARCH)["tabId"])
                    self.assertNotIn("filter_choose", driver.trace)
                else:
                    with self.assertRaises(BrowserError) as caught:
                        driver.restore_filters(PROFILE, "keywordA", required, source_url=SEARCH)
                    self.assertEqual("wrong_landing", caught.exception.code)
                self.assertEqual([10], attached)

    def test_recovery_creates_a_new_list_only_after_both_inventories_prove_absence(self):
        driver = FilterTabs()
        driver.tabs[10]["active"] = True
        driver.recover_list_tab(70, SEARCH)
        self.assertEqual(11, driver.tab_id)
        self.assertEqual(SEARCH, driver.tabs[11]["url"])
        self.assertEqual(RECOMMEND, driver.tabs[10]["url"])
        driver.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=SEARCH)
        jd = driver.read_complete(dict(driver.surface()[0], source_tab_id=driver.tab_id))
        self.assertEqual(("row", 11), (jd["jobId"], jd["source_tab_id"]))
        for gate in ("risk_control", "account_mismatch", "wrong_landing", "bridge_error"):
            with self.subTest(gate=gate):
                driver = FilterTabs()
                driver.tabs[10]["active"] = True
                fn = driver._command
                def command(name, *args, **kwargs):
                    if gate == "wrong_landing" and name == "list_browser_tabs":
                        return {"tabs": [*driver.tabs.values(), dict(tabId=70, url="https://example.org/")]}
                    if gate == "bridge_error" and name == "list_browser_tabs":
                        return {}
                    return fn(name, *args, **kwargs)
                driver._command = command
                if gate == "risk_control":
                    driver.risk = gate
                elif gate == "account_mismatch":
                    driver.user = "other"
                with self.assertRaises(BrowserError) as error:
                    driver.recover_list_tab(70, SEARCH)
                self.assertEqual(gate, error.exception.code)
                self.assertEqual([10], list(driver.tabs))

    def test_search_facet_pins_the_existing_ui_city_then_revisits_exact_source(self):
        driver = CitySearchTab()
        page = driver.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=SEARCH)
        self.assertEqual(driver._page_key(driver.filtered_url), page["target_url"])
        self.assertEqual("option", page["applied_filters"][0]["query_key"])
        visited = driver.return_to_source(PROFILE, "keywordA", page["target_url"], 10, page["applied_filters"])
        self.assertEqual(page["target_url"], visited["target_url"])
        driver.tabs[10]["url"] = driver.filtered_url.replace(driver.city, "101999002")
        with self.assertRaises(BrowserError) as err:
            driver.return_to_source(PROFILE, "keywordA", page["target_url"], 10, page["applied_filters"])
        self.assertEqual("wrong_landing", err.exception.code)

    def test_search_click_may_identify_one_new_field_alongside_the_corroborated_city(self):
        driver = CitySearchTab()
        driver.option_key = ""
        page = driver.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=SEARCH)
        self.assertEqual(driver._page_key(driver.filtered_url), page["target_url"])
        self.assertEqual("option", page["applied_filters"][0]["query_key"])

    def test_filter_url_and_selection_may_settle_in_separate_observations(self):
        driver = CitySearchTab()
        observed = []
        observe = driver._op
        def rerender(name, arg=None):
            page = observe(name, arg)
            if name == "filter_state" and driver.clicked and not observed:
                page["states"][0]["state"] = "missing"
                observed.append(True)
            return page
        driver._op = rerender
        page = driver.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=SEARCH)
        self.assertEqual([True], observed)
        self.assertEqual(driver._page_key(driver.filtered_url), page["target_url"])
        self.assertEqual(1, driver.trace.count("filter_choose"))

    def test_pending_search_accepts_live_selection_only_on_registered_tab_and_account(self):
        original = CitySearchTab()
        marks = []
        original.on_filter_pending = marks.append
        original.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=SEARCH)
        confirmed = next(mark for mark in marks if mark.get("city_transition", {}).get("acted"))
        for change in ["none", "not_acted", "no_click_receipt", "wrong_tab", "wrong_account", "changed_context"]:
            with self.subTest(change=change):
                driver = CitySearchTab()
                driver.tabs[10].update(url=driver.filtered_url, selected=True)
                marker = json.loads(json.dumps(confirmed))
                if change == "not_acted":
                    marker["city_transition"]["acted"] = False
                elif change == "no_click_receipt":
                    del marker["city_transition"]
                elif change == "changed_context":
                    marker["city_transition"]["context"]["city_name"] = "Different"
                elif change == "wrong_tab":
                    marker["tabId"] += 1
                elif change == "wrong_account":
                    marker["account_name"] = "different"
                driver.pending_filter_page = marker
                if change in {"none", "not_acted", "no_click_receipt"}:
                    page = driver.restore_filters(PROFILE, "keywordA", marker["applied_filters"], source_url=SEARCH)
                    self.assertEqual(driver._page_key(driver.filtered_url), page["target_url"])
                    jd = driver.read_complete(dict(driver.surface()[0], source_tab_id=10))
                    self.assertEqual("row", jd["jobId"])
                else:
                    with self.assertRaises(BrowserError) as err:
                        driver.restore_filters(PROFILE, "keywordA", marker["applied_filters"], source_url=SEARCH)
                    self.assertEqual("wrong_landing", err.exception.code)
                self.assertNotIn("filter_choose", driver.trace)

    def test_search_can_infer_one_filter_key_if_the_city_stays_implicit(self):
        driver = CitySearchTab()
        driver.option_key = ""
        driver.destination = SEARCH + "&option=a"
        page = driver.open(PROFILE, "keywordA", page_filters=[CHOICE])
        self.assertEqual("option", page["applied_filters"][0]["query_key"])
        self.assertEqual(driver._page_key(driver.destination), page["target_url"])

    def test_search_facet_blocks_unproven_city_or_keyword_changes(self):
        for case in ["missing_before", "missing_after", "different_ui_city", "different_ui_label",
                     "different_ui_keyword", "different_url_city", "different_url_keyword",
                     "previous_url_city", "not_selected", "external_navigation"]:
            with self.subTest(case=case):
                driver = CitySearchTab()
                source = SEARCH
                if case == "missing_before":
                    driver.before = {}
                elif case == "missing_after":
                    driver.after = {}
                elif case == "different_ui_city":
                    driver.after["city_code"] = "101999002"
                elif case == "different_ui_label":
                    driver.after["city_name"] = "其他地区"
                elif case == "different_ui_keyword":
                    driver.after["keyword"] = "keywordB"
                elif case == "different_url_city":
                    driver.destination = driver.filtered_url.replace(driver.city, "101999002")
                elif case == "different_url_keyword":
                    driver.destination = driver.filtered_url.replace("keywordA", "keywordB")
                elif case == "previous_url_city":
                    source += "&city=101999002"
                    driver.tabs[10]["url"] = source
                elif case == "not_selected":
                    driver.selection_applied = False
                elif case == "external_navigation":
                    driver.tabs[10].update(url=driver.filtered_url, selected=True)
                with self.assertRaises(BrowserError) as err:
                    driver.restore_filters(PROFILE, "keywordA", [CHOICE], source_url=source)
                self.assertIn(err.exception.code, {"wrong_landing", "page_filter_unverified"})
                self.assertNotIn("detail", driver.trace)

    def test_rechecks_hover_only_search_filter_before_binding(self):
        browser = FilterTabs()
        browser.hover_only = True
        page = browser.open(PROFILE, "keywordA", page_filters=[CHOICE])
        start = browser.trace.index("mouse_click")
        self.assertEqual(["filter_state","filter_choose","filter_state"], browser.trace[start+1:start+4])
        self.assertEqual({page["tabId"]}, browser.hovered)
        self.assertEqual({"query":"keywordA","option":"a"}, dict(parse_qsl(urlsplit(page["target_url"]).query)))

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

    def test_search_then_external_recommendation_binds_the_recommendation_controls(self):
        browser = FilterTabs()
        browser.retain_source_tabs = True
        search = browser.open(PROFILE, "keywordA", page_filters=[CHOICE])
        recommendation = {"group": "Group B", "value": "Option B", "query_key": "recOption"}
        browser.option_key = "recOption"
        browser.delta = {"recOption": "b"}
        browser.trace.clear()
        page = browser.open(PROFILE, page_filters=[recommendation])
        self.assertEqual((10, True, RECOMMEND + "?recOption=b"), (page["tabId"], page["borrowed"], page["target_url"]))
        self.assertIn("filter_choose", browser.trace)
        self.assertEqual([recommendation], page["applied_filters"])
        self.assertTrue(browser.tabs[search["tabId"]]["selected"])
        browser.tabs[10]["selected"] = False
        with self.assertRaises(BrowserError) as err:
            browser.surface()
        self.assertEqual("page_filter_unverified", err.exception.code)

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
            result = tab.collect([],{})
            self.assertEqual(scoped,result["state"]["exhaust_verified"])
            final = tab.collect([],result["state"],loaded_only=True)
            self.assertEqual(scoped,final["state"]["exhaust_verified"])
        tab = ReviewTab([{"jobs":[card("sample")]}])
        result = tab.collect([],{"total_scrolls":tab.timing["max_total_scrolls"]})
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
    def test_recommendation_widgets_require_selection_in_the_requested_control(self):
        # The two widgets use different markup. Keep their class names and DOM
        # relationships as observed, with synthetic labels and URL values.
        program = r"""
const fs=require("node:fs"), vm=require("node:vm");
const plan=JSON.parse(fs.readFileSync("plan.json","utf8"));
function node(parent, tag, classes="", label="") {
  const el={parentElement:parent, children:[], tagName:tag.toUpperCase(), className:classes,
    label, dataset:{}, hidden:false, attributes:{},
    get innerText(){return [this.label,...this.children.map(c=>c.innerText)].filter(Boolean).join(" ")},
    get textContent(){return this.innerText},
    get classList(){return {contains:c=>this.className.split(/\s+/).includes(c)}},
    getAttribute(k){return k==="class" ? this.className : this.attributes[k] ?? null},
    hasAttribute(k){return this.getAttribute(k)!==null},
    getClientRects(){return this.hidden || this.parentElement && !this.parentElement.getClientRects().length ? [] : [1]},
    contains(n){return !!n && (this===n || this.contains(n.parentElement))},
    matches(sel){return sel.split(",").some(s=>match(this,s.trim()))},
    closest(sel){for(let n=this;n;n=n.parentElement) if(n.matches(sel)) return n; return null},
    querySelectorAll(sel){return this.children.flatMap(c=>[...(c.matches(sel)?[c]:[]),...c.querySelectorAll(sel)])},
    querySelector(sel){return this.querySelectorAll(sel)[0] || null},
  };
  if(parent) parent.children.push(el);
  return el;
}
// Only the tag and class selectors present on this fixture can match. Native
// ARIA, input and data-attribute controls are exercised in the other fixture.
function match(el,selector) {
  const hover=selector.match(/^(.+):has\((.+)\)\s*>\s*(\.[\w-]+)$/);
  if(hover) return match(el,hover[3]) && !!el.parentElement && match(el.parentElement,hover[1])
    && !!el.parentElement.querySelector(hover[2]);
  const pieces=selector.split(/\s+/); let compound=pieces.pop();
  const ka=compound.match(/^(li)\[ka="([^"]+)"\]$/);
  if(ka) {if(el.getAttribute("ka")!==ka[2]) return false; compound=ka[1];}
  if(compound==="a[href]") return el.tagName==="A" && el.hasAttribute("href") && !pieces.length;
  if(!/^(?:[\w-]+)?(?:\.[\w-]+)*$/.test(compound) || !compound) return false;
  const [tag,...classes]=compound.split(".");
  if(tag && tag.toUpperCase()!==el.tagName || classes.some(c=>!el.classList.contains(c))) return false;
  if(!pieces.length) return true;
  if(pieces.at(-1)===">") {pieces.pop(); return !!el.parentElement && match(el.parentElement,pieces.join(" "));}
  for(let p=el.parentElement;p;p=p.parentElement) if(match(p,pieces.join(" "))) return true;
  return false;
}
const doc=node(null,"html"), body=doc.body=node(doc,"body"); doc.getElementById=()=>null;
node(body,"span","user-avatar-text","fixture");
const intent=node(body,"div","c-expect-select");
const allIntents=node(intent,"a","synthesis active","综合");
const list=node(intent,"div","expect-list");
const tab=node(list,"a","expect-item expect-sharking has-tooltip");
tab.attributes.href="javascript:;";
tab.click=()=>{tab.className+=" active"; allIntents.className="synthesis"};
node(tab,"span","text-content","示例意向（甲地）");
const bar=node(body,"div","c-filter-condition");
function facet(group,value,active) {
  const box=node(bar,"div","condition-filter-select is-select");
  const trigger=node(box,"div","current-select");
  node(trigger,"span","placeholder-text",group); node(trigger,"span","","(1)");
  const menu=node(box,"div","filter-select-dropdown"), ul=node(menu,"ul");
  const option=node(ul,"li",active?"active":"",value); menu.hidden=true;
  option.attributes.ka="sel-job-rec-fixtureFlag-"+box.parentElement.children.length;
  trigger.click=()=>{menu.hidden=false};
  option.click=()=>{option.className="active"; box.className="condition-filter-select is-select"; menu.hidden=true};
  return option;
}
const target=facet("示例分组","示例选项",true);
facet("其他分组","示例选项",true);
const decoy=node(body,"div","job-card-box");
node(decoy,"li","active","示例选项");
const location=new URL("https://www.zhipin.com/web/geek/jobs?jobType=fixture");
const run=vm.runInNewContext(fs.readFileSync("page-ops.js","utf8"),{
  document:doc,location,URL,URLSearchParams,getComputedStyle:()=>({visibility:"visible"})
});
const filters=[{group:"求职意向",value:"示例意向(甲地)"},{group:"示例分组",value:"示例选项"}];
const op=(name,args)=>run(plan,name,{filters,expectedUser:"fixture",...args},"chrome",false);
const states=()=>op("filter_state").states.map(x=>x.state);
const before=states();
const click=op("filter_choose",{index:0,action:"available",source_url:location.href});
const selected=states();
target.className="";
const otherGroup=states(), bound=op("inspect",{boundFilters:filters});
location.pathname="/web/geek/job"; location.search="?query=fixture";
bar.__vue__={$data:{formData:{city:"101999001"}}};
const city=node(bar,"div","city-label active");
node(city,"span","cur-city-label","示例地区");
const searchBox=node(body,"div","c-search-input");
const searchInput=node(searchBox,"input","input"); searchInput.value="fixture";
const facetOnly={filters:[filters[1]]};
const context=op("filter_state",facetOnly).filter_context;
searchInput.value="other";
const staleContext=op("filter_state",facetOnly).filter_context;
searchInput.value="fixture";
const expanded=op("filter_choose",{...facetOnly,index:0,action:"closed",source_url:location.href});
const pointer=expanded.pointer && doc.querySelector(expanded.pointer);
if(pointer) pointer.click();
const atomicClick={...facetOnly,index:0,action:"available",source_url:location.href,filterContext:context};
searchInput.value="other";
const staleClick=op("filter_choose",atomicClick);
searchInput.value="fixture";
const chosen=op("filter_choose",atomicClick);
const search=op("filter_state",facetOnly);
const box=target.closest(".condition-filter-select"), caption=box.querySelector(".placeholder-text");
caption.label="已选择的值";
target.attributes.ka="sel-job-search-confirmedField-option1";
const scoped={filters:[{...filters[1],query_key:"confirmedField"}]};
const searchWithSummary=op("filter_state",scoped);
target.className="";
const lost=op("filter_state",scoped);
console.log(JSON.stringify({before,acted:click.acted,selected,otherGroup,bound:bound.error,
  context, staleContext:!!staleContext, staleClick:staleClick.error,
  summary:searchWithSummary.states[0],lost:lost.states[0].state,
  search:[!!pointer,chosen.acted,search.states[0].state,new URL(search.url).searchParams.get("query")]}));
"""
        result = json.loads(subprocess.check_output(["node", "-e", program], cwd=ROOT))
        self.assertEqual(["available", "selected"], result["before"])
        self.assertTrue(result["acted"])
        self.assertEqual(["selected", "selected"], result["selected"])
        self.assertEqual({"state":"selected","key":"confirmedField"}, result["summary"])
        self.assertNotEqual("selected", result["lost"])
        self.assertNotEqual("selected", result["otherGroup"][1])
        self.assertEqual("page_filter_unverified", result["bound"])
        self.assertEqual([True, True, "selected", "fixture"], result["search"])
        self.assertEqual({"city_code":"101999001","city_name":"示例地区","keyword":"fixture"}, result["context"])
        self.assertFalse(result["staleContext"])
        self.assertEqual("wrong_landing", result["staleClick"])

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
const detailMention=op('cards',{});
footer.closest=()=>null; const realEnd=op('cards',{});
console.log(JSON.stringify([before.states[0].state,clicked.acted,after.states[0].state,lost.error,ambiguous.states[0].state,
  manual.states[0].key,overselected.states[0].state,detailMention.list_end_verified,realEnd.list_end_verified]));
"""
        result = subprocess.check_output(["node","-e",program],cwd=ROOT)
        self.assertEqual(["available",True,"selected","page_filter_unverified","ambiguous",
                          "chosen","extra_selected",False,True],json.loads(result))

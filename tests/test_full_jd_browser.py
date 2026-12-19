"""Offline browser observations for full-description review and contact verification."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from browser import Browser, BrowserError


ROOT = Path(__file__).resolve().parents[1]
URL = "https://www.zhipin.com/web/geek/jobs"


def card(key):
    return dict(jobId=key, title="Fixture " + key, company="Fixture Company", source_url=URL, page_order=0)


class ReviewTab(Browser):
    def __init__(self, windows):
        super().__init__(tab_id=42, expected_url=URL)
        self.expected_user = "fixture"
        self.windows = windows
        self.position = 0
        self.actions = []
        self.timing = dict(self.timing, locate_wait_seconds=0, scroll_wait_seconds=0, landing_poll_seconds=0,
                           render_wait_seconds=0, panel_wait_seconds=0)
        self.detail_changes = {}

    def _owned_tab(self, tidy=False):
        return {"tabId":self.tab_id}

    def _op(self, name, arg=None):
        self.actions.append(name)
        window = self.windows[self.position]
        if name == "inspect":
            return {"target_url":URL, "user":self.expected_user, "rows":len(window["jobs"]), "empty":False}
        if name == "cards":
            return dict(account_name=self.expected_user, source_url=URL, position=self.position,
                        at_end=self.position == len(self.windows)-1) | window
        if name == "scroll":
            self.position = min(self.position + 1, len(self.windows)-1)
            return {}
        if name == "restore_list":
            self.position = arg["position"]
            return {}
        if name == "detail":
            result = dict(jobId=arg["jobId"], job_title=arg["title"], ready=True, has_more=False,
                          identity_basis="panel_id", account_name="fixture", source_url=URL,
                          jd_section_found=True, jd_clipped=False, jd_text="Verified full duties.",
                          full_text="Role heading and verified full duties.")
            return result | self.detail_changes
        if name in {"locate","select","expand"}:
            return {}
        raise AssertionError("Unexpected site action " + name)


class FullJdBrowserTests(unittest.TestCase):
    def test_bottom_of_loaded_list_with_end_words_in_jd_can_load_another_card(self):
        tab = ReviewTab([{"jobs": [card("seen")], "end": "没有更多", "at_end": True, "list_end_verified": False},
                         {"jobs": [card("new")]}])
        batch = tab.collect(["seen"], {})
        self.assertEqual(["new"], [job["jobId"] for job in batch["new_jobs"]])
        self.assertEqual(["cards", "scroll", "cards"], tab.actions)
        self.assertFalse(batch["state"]["exhausted"])

    def test_revisiting_after_scroll_budget_is_spent_reaches_new_jobs(self):
        from tiers import resume_coverage
        tab = ReviewTab([{"jobs": [card("seen")]}, {"jobs": [card("new")]}])
        tab.timing["max_total_scrolls"] = 2
        held = tab.collect(["seen"], {"total_scrolls": 2})["state"]
        self.assertEqual("达到单页滚动上限", held["exhaust_reason"])
        self.assertEqual(["cards"], tab.actions)
        state = {"batch": held, "page": {"page_type": "search"}}
        resume_coverage(state)
        second = tab.collect(["seen"], state["batch"])
        self.assertEqual(["new"], [job["jobId"] for job in second["new_jobs"]])
        self.assertEqual(3, second["state"]["total_scrolls"])
        self.assertFalse(second["state"]["exhausted"])

    def test_repeated_scroll_on_same_jobs_has_no_verified_end_until_marker_appears(self):
        tab = ReviewTab([{"jobs": [card("seen")]}])
        tab.timing.update(stable_threshold=3, max_total_scrolls=10)
        batch = tab.collect(["seen"], {})["state"]
        self.assertEqual(3, tab.actions.count("scroll"))
        self.assertEqual("连续滚动没有新增", batch["exhaust_reason"])
        self.assertFalse(batch["exhaust_verified"])

        tab.windows[0].update(end="Fixture end marker", list_end_verified=True)
        observed = tab.collect(["seen"], batch)["state"]
        self.assertTrue(observed["exhaust_verified"])
        self.assertEqual("Fixture end marker", observed["exhaust_reason"])

    def test_wait_for_same_job_confirmation_before_counting_a_contact(self):
        base = dict(verified=True, button="立刻沟通", dialog=False, draft=False, stay=False, remaining=None, used=None)
        for observations, expected, kind in [
                ([{"snippet": "context"}, {"snippet": "confirmed", "delivery_notice": "confirmed"}],
                 "success", "delivery_notice"),
                ([{"snippet": "context"}], "unknown", "contextual_notice"),
                ([{"stay": True, "dialog": True}], "unknown", "stay_dialog"),
                ([{"button": "继续沟通"}], "unknown", "contact_transition"),
                ([{"button": "继续沟通"}, {"snippet": "message sent", "delivery_notice": "message sent"}],
                 "success", "delivery_notice"),
                ([{"draft": True}], "unknown", "send_button")]:
            with self.subTest(kind=kind):
                job = dict(card("fixture"), source_tab_id=42)
                tab = ReviewTab([{"jobs": [job]}])
                jd = tab.read_complete(job)
                answers = iter([base] + [dict(base, **item) for item in observations])
                tab.timing.update(delivery_wait_seconds=1 if len(observations)>1 else 0, delivery_poll_seconds=0)
                original = tab._op
                interactions = []
                def observe(name, arg=None):
                    if name == "inspect_delivery":
                        return next(answers)
                    if name in {"begin", "send"}:
                        interactions.append(name)
                        return {"clicked":True, "explicit_send":name=="send"}
                    if name == "stay":
                        interactions.append(name)
                        return {"clicked": True}
                    return original(name, arg)
                with patch.object(tab, "_op", side_effect=observe):
                    receipt = tab.deliver(job, jd)
                self.assertEqual((expected, kind), (receipt["status"], receipt["evidence_kind"]))
                expected_actions = {"send_button": ["begin", "send"], "stay_dialog": ["begin", "stay"]}
                self.assertEqual(expected_actions.get(kind, ["begin"]), interactions)

    def test_soft_quota_acknowledges_same_tab_once_and_rereads_before_continuing(self):
        job = dict(card("fixture"), source_tab_id=42)
        tab = ReviewTab([{"jobs":[job]}])
        tab.expected_user = "fixture"
        tab.expected_url = "https://www.zhipin.com/web/geek/jobs"
        witness = dict(used=120,remaining=30,url=tab.expected_url)
        tab._delivery_ack_quota = True
        for cleared in (True,False):
            with self.subTest(cleared=cleared):
                page = {"user":"fixture"} if cleared else {"quota_advisory":witness}
                with patch.object(tab, "_owned_tab", return_value={"borrowed":False}) as owned, patch.object(tab, "_observe",
                     side_effect=[{"quota_advisory":witness},{"quota_acknowledged":True},page]) as observed:
                    if cleared:
                        self.assertEqual(page,Browser._op(tab,"inspect"))
                    else:
                        with self.assertRaises(BrowserError) as got:
                            Browser._op(tab,"inspect")
                        self.assertEqual("comm_limit",got.exception.code)
                    owned.assert_called_once()
                    self.assertEqual(["inspect","dismiss","inspect"],[x.args[0] for x in observed.call_args_list])
                    self.assertEqual(witness,observed.call_args_list[1].args[1]["quotaAdvisory"])
        tab._delivery_ack_quota = False
        with patch.object(tab, "_observe", return_value={"quota_advisory":witness}) as readonly:
            with self.assertRaises(BrowserError):
                Browser._op(tab,"inspect")
            self.assertEqual(["inspect"],[x.args[0] for x in readonly.call_args_list])

    def test_confirmed_notice_survives_popup_cleanup_error(self):
        for action in ("stay", "dismiss"):
            with self.subTest(action=action):
                job = dict(card("fixture"), source_tab_id=42, receiptTarget={"jobId": "older", "bossId": "other"})
                tab = ReviewTab([{"jobs": [job]}])
                jd = tab.read_complete(job)
                start = dict(verified=True, button="立即沟通", dialog=False, remaining=None, used=None)
                noticed = dict(start, button="继续沟通", dialog=True, stay=action == "stay",
                               snippet="已向BOSS发送消息", delivery_notice="已向BOSS发送消息")
                polls = iter([start, noticed])
                original = tab._op
                clicked_target = {"jobId": job["jobId"], "bossId": "fixture-recipient"}
                def observe(name, args=None):
                    if name == "inspect_delivery":
                        snapshot = next(polls)
                        self.assertEqual(clicked_target if snapshot is noticed else None, args.get("receiptTarget"))
                        return snapshot
                    if name == "begin":
                        self.assertNotIn("receiptTarget", args)
                        return {"clicked": True, "receiptTarget": clicked_target}
                    if name == action:
                        self.assertEqual(clicked_target, args.get("receiptTarget"))
                        raise BrowserError("risk_control", "fixture platform check")
                    return original(name, args)
                with patch.object(tab, "_op", side_effect=observe) as commands:
                    receipt = tab.deliver(job, jd)
                self.assertEqual(("success", "delivery_notice", noticed["snippet"]),
                                 (receipt["status"], receipt["evidence_kind"], receipt["evidence"]))
                self.assertEqual("risk_control", receipt["popup_cleanup_error"]["code"])
                self.assertEqual(["inspect", "detail", "inspect_delivery", "begin", "inspect_delivery", action],
                                 [call.args[0] for call in commands.call_args_list])

    def test_existing_contact_at_preflight_or_atomic_begin_never_clicks_send(self):
        for contact_at in ("inspect_delivery", "begin"):
            with self.subTest(contact_at=contact_at):
                job = dict(card("prior"), source_tab_id=42)
                tab = ReviewTab([{"jobs": [job]}])
                jd = tab.read_complete(job)
                original = tab._op
                def current(name, arg=None):
                    if name == "inspect_delivery":
                        return {"verified": True, "button": "继续沟通" if contact_at == name else "立即沟通"}
                    if name == "begin":
                        return {"skipped": True, "detail": "已沟通过"}
                    return original(name, arg)
                with patch.object(tab, "_op", side_effect=current) as commands:
                    result = tab.deliver(job, jd)
                ops = [call.args[0] for call in commands.call_args_list]
                self.assertNotIn("send", ops)
                self.assertEqual(int(contact_at == "begin"), ops.count("begin"))
                self.assertEqual(("skip", "preexisting_contact"), (result["status"], result["evidence_kind"]))
                self.assertFalse(tab.attempted)

    def test_first_batch_includes_all_observed_ids_even_above_batch_size(self):
        first = [card(str(i)) for i in range(60)]
        tab = ReviewTab([{"jobs":first + [first[0]], "end":"end", "virtual":True},
                         {"jobs":[first[-1], card("last")], "end":"end", "list_end_verified":True, "virtual":True}])
        batch = tab.collect({"5"}, {"total_extracted":500})
        self.assertEqual(59, len(batch["jobs"]))
        self.assertEqual(["cards"], tab.actions)
        self.assertFalse(batch["state"]["exhausted"])
        self.assertTrue(all(row["source_tab_id"] == 42 and row["source_position"] == 0 for row in batch["jobs"]))
        second = tab.collect({row["jobId"] for row in first}, batch["state"])
        self.assertEqual(["last"], [r["jobId"] for r in second["jobs"]])
        self.assertTrue(second["state"]["exhausted"])

    def test_unidentified_observations_are_reported_once_without_made_up_ids(self):
        unknown = {"title":"Unknown", "company":"Fixture", "reason":"missing id","source_url":URL}
        tab = ReviewTab([{"jobs":[], "unidentified":[unknown, unknown], "virtual":True},
                         {"jobs":[card("verified")], "unidentified":[unknown], "end":"end", "virtual":True}])
        result = tab.collect([], {})
        self.assertEqual(["verified"], [j["jobId"] for j in result["new_jobs"]])
        self.assertEqual(2, len(result["unidentified"]))
        self.assertEqual(2, len({x["observation_key"] for x in result["unidentified"]}))
        self.assertTrue(all("jobId" not in row and row["reason"] == "missing id" for row in result["unidentified"]))

    def test_restore_a_virtual_card_on_its_original_list_before_reading(self):
        tab = ReviewTab([{"jobs":[card("first")]}, {"jobs":[dict(card("second"),title="Fixture first")]}])
        job = dict(card("first"), source_tab_id=42, source_position=0)
        tab.position = 1
        detail = tab.read_complete(job)
        self.assertEqual(("first",42), (detail["jobId"], detail["source_tab_id"]))
        self.assertEqual(1, tab.actions.count("restore_list"))
        self.assertNotIn("expand", tab.actions)
        with self.assertRaises(BrowserError) as exc:
            tab.read_complete(dict(job, source_tab_id=7))
        self.assertEqual("wrong_landing", exc.exception.code)
        tab.windows[1]["jobs"] = [dict(card("first"),company="Different employer")]
        tab.position = 1
        with self.assertRaises(BrowserError) as conflict:
            tab.read_complete(job)
        self.assertEqual("job_identity_unverified", conflict.exception.code)
        self.assertEqual(1, tab.actions.count("restore_list"))

    def test_newly_visible_jobs_on_displaced_window_before_restoring_collection_cursor(self):
        tab = ReviewTab([{"jobs":[card("a")]}, {"jobs":[card("b")]},
                         {"jobs":[card("c")], "end":"end", "list_end_verified":True}])
        first = tab.collect([], {})
        second = tab.collect(["a"], first["state"])
        self.assertEqual(1, second["state"]["review_position"])
        tab.read_complete(first["jobs"][0])
        tab.windows[0]["jobs"].append(card("new"))
        displaced = tab.collect(["a","b"], second["state"])
        self.assertEqual(["new"], [j["jobId"] for j in displaced["jobs"]])
        self.assertEqual(1, displaced["state"]["review_position"])
        self.assertFalse(displaced["state"]["exhausted"])
        end = tab.collect(["a","b","new"], displaced["state"])
        self.assertEqual(["c"], [j["jobId"] for j in end["jobs"]])
        self.assertEqual(2, end["state"]["total_scrolls"])
        self.assertTrue(end["state"]["exhausted"])

    def test_final_loaded_window_check_picks_up_late_arrivals_without_moving_or_reopening_the_page(self):
        tab = ReviewTab([{"jobs":[card("first")]}, {"jobs":[card("last")], "end":"end", "list_end_verified":True}])
        first = tab.collect([], {})
        end = tab.collect(["first"], first["state"])
        tab.read_complete(first["jobs"][0])
        tab.windows[0]["jobs"].append(card("late"))
        tab.windows[0]["unidentified"] = [{"title":"Late unidentified", "reason":"ambiguous id", "source_url":URL}]
        tab.actions.clear()
        late = tab.collect(["first","last"], end["state"], loaded_only=True)
        self.assertEqual(["late"], [item["jobId"] for item in late["new_jobs"]])
        self.assertEqual("ambiguous id", late["unidentified"][0]["reason"])
        self.assertEqual(0, late["jobs"][0]["source_position"])
        for field in ("exhausted", "exhaust_reason", "review_position", "total_scrolls", "stable"):
            self.assertEqual(end["state"][field], late["state"][field])
        quiet = tab.collect(["first","last","late"], late["state"], loaded_only=True)
        self.assertEqual([], quiet["jobs"] + quiet["unidentified"])
        self.assertEqual(["cards","cards"], tab.actions)

    def test_all_cards_gone_is_incomplete_only_on_the_verified_account_and_source(self):
        job = dict(card("removed"), source_tab_id=42, source_position=0)
        tab = ReviewTab([{"jobs":[]}])
        with self.assertRaises(BrowserError) as missing:
            tab.read_complete(job)
        self.assertEqual("incomplete_jd", missing.exception.code)
        for page, code in [(dict(user="other",target_url=URL,tabId=42), "account_mismatch"),
                           (dict(user="fixture",target_url=URL,tabId=9), "wrong_landing")]:
            with self.subTest(code=code), patch.object(tab, "align_card", side_effect=BrowserError("empty_list","empty")), \
                 patch.object(tab, "_verified_page", return_value=page), self.assertRaises(BrowserError) as caught:
                tab.read_complete(job)
            self.assertEqual(code, caught.exception.code)

    def test_collapsed_jd_at_last_check_cannot_start_contact(self):
        job = dict(card("first"), source_tab_id=42)
        tab = ReviewTab([{"jobs":[job]}])
        jd = tab.read_complete(job)
        tab.detail_changes = {"has_more":True}
        with self.assertRaises(BrowserError) as caught:
            tab.deliver(job, jd)
        self.assertEqual("incomplete_jd", caught.exception.code)
        self.assertNotIn("begin", tab.actions)

    def test_incomplete_and_conflicting_evidence_never_count_as_a_complete_read(self):
        job = dict(card("first"), source_tab_id=42)
        for changes, expected in (({"has_more":True}, "incomplete_jd"),
                                  ({"jd_section_found":False}, "incomplete_jd"),
                                  ({"jd_clipped":True}, "incomplete_jd"),
                                  ({"jd_text":"  "}, "incomplete_jd"),
                                  ({"full_text":""}, "incomplete_jd"),
                                  ({"identity_basis":""}, "job_identity_unverified"),
                                  ({"jobId":"different"}, "job_identity_unverified"),
                                  ({"source_url": URL+"?query=changed"}, "wrong_landing"),
                                  ({"account_name":"other user"}, "account_mismatch"),
                                  ({"account_name":""}, "account_unverified")):
            with self.subTest(changes=changes):
                tab = ReviewTab([{"jobs":[job]}])
                tab.detail_changes = changes
                with self.assertRaises(BrowserError) as exc:
                    tab.read_complete(job)
                self.assertEqual(expected, exc.exception.code)

    def test_platform_stop_during_read_is_preserved(self):
        tab = ReviewTab([{"jobs":[card("first")]}])
        with patch.object(tab, "_open_detail", side_effect=BrowserError("risk_control","security challenge")):
            with self.assertRaises(BrowserError) as exc:
                tab.read_complete(dict(card("first"), source_tab_id=42))
            self.assertEqual("risk_control", exc.exception.code)

    def test_only_unidentified_rows_can_open_and_resume_with_default_settings(self):
        tab = Browser(tab_id=42, expected_url=URL)
        tab.identified = True
        tab.timing = dict(tab.timing, landing_poll_seconds=0)
        def bridge(name, arg, **kw):
            self.assertEqual("evaluate", name)
            self.assertTrue(kw["read_only"])
            return {"value":dict(url=URL, target_url=URL, user="fixture", rows=1,
                                 identified_rows=0, unidentified_rows=1, empty=False)}
        with patch.object(tab, "_command", side_effect=bridge), patch.object(tab, "_owned_tab", return_value={"tabId":42}), \
                patch.object(tab, "_navigation_tabs", return_value=[]):
            page = tab.open({})
            self.assertEqual((0,1), (page["identified_rows"],page["unidentified_rows"]))
            self.assertEqual(1, tab.resume()["unidentified_rows"])

    @unittest.skipUnless(shutil.which("node"), "Node.js executes the shipped page instruction offline")
    def test_real_page_instruction_reports_missing_id_and_clipped_or_unscoped_body(self):
        fixture = r"""
const fs = require('node:fs'), vm = require('node:vm');
const plan = JSON.parse(fs.readFileSync('plan.json','utf8')), s = plan.selectors;
function el(innerText='') {
  return {innerText, dataset:{}, children:new Map(), scrollHeight:20, clientHeight:20,
    querySelectorAll(key){return this.children.get(key)||[]}, querySelector(key){return this.querySelectorAll(key)[0]},
    closest:()=>null, matches:()=>false, contains(node){return node===this}, getClientRects:()=>[1]};
}
const doc=el(), card=el(), unknown=el(), panel=el('Job and duties'), desc=el('Detailed responsibilities.');
doc.body=el(); doc.scrollingElement={scrollHeight:100,clientHeight:100,scrollTop:0};
doc.children.set(s.cards,[card,unknown]); doc.children.set(s.panels,[panel]);
card.__vue__={$props:{data:{encryptJobId:'J',jobName:'Fixture',brandName:'Co'}}};
unknown.__vue__={$props:{data:{jobName:'Unidentified',brandName:'Co'}}};
panel.dataset.jobId='J'; panel.children.set(s.panel_title,[el('Fixture')]);
panel.children.set(s.panel_company,[el('Co')]); panel.children.set(s.body,[desc]); desc.parentElement=panel;
const run=vm.runInNewContext(fs.readFileSync('page-ops.js','utf8'),{document:doc,
  location:new URL('https://www.zhipin.com/web/geek/jobs'),URL,URLSearchParams,
  getComputedStyle:n=>({visibility:'visible',overflowY:n.overflow||'visible'})});
const call=(op,flags={})=>run(plan,op,{jobId:'J',title:'Fixture',company:'Co',...flags},'chrome',false);
const strict=call('cards');
desc.overflow='hidden'; desc.clientHeight=5;
const clipped=call('detail');
panel.children.set(s.body,[]); panel.innerText='Fixture\nCompany footer only';
const noSection=call('detail');
desc.overflow='visible';
const req=el('Required qualifications.');
panel.children.set(s.body,[desc,req]); panel.innerText='Fixture\nDetailed responsibilities.\nRequired qualifications.';
const segmented=call('detail');
panel.children.set(s.body,[]);
panel.innerText='Fixture\n岗位职责\nCore work\n任职要求\nQualifications\n公司介绍\nIrrelevant company work';
const scoped=call('detail');
panel.innerText='Fixture\n职位描述\n公司介绍\nOur company\n工作地址\nOffice\n岗位职责\nCore work\n任职要求\nExperience\n工商信息\nFooter';
const nestedFooter=call('detail');
panel.innerText='Fixture\n职位描述\nPrimary work\n相似职位\nOther employer\n岗位职责\nUnrelated work';
const related=call('detail');
panel.innerText='Fixture\n相似职位\nOther employer\n岗位职责\nUnrelated work';
panel.children.set(s.body,[el('Unrelated work')]);
const onlyRelated=call('detail');
doc.children.set(s.cards,[unknown]);
const gate=call('inspect');
console.log(JSON.stringify([strict,clipped,noSection,segmented,scoped,gate,nestedFooter,related,onlyRelated]));
"""
        result = subprocess.run(["node","-e",fixture], cwd=ROOT, capture_output=True, check=True)
        strict, clipped, no_section, segmented, scoped, gate, nested_footer, related, only_related = json.loads(result.stdout)
        self.assertEqual(["J"], [j["jobId"] for j in strict["jobs"]])
        self.assertEqual("Unidentified", strict["unidentified"][0]["title"])
        self.assertTrue(clipped["jd_clipped"])
        self.assertTrue(clipped["jd_section_found"])
        self.assertFalse(no_section["jd_section_found"])
        self.assertEqual("Detailed responsibilities.\nRequired qualifications.", segmented["jd_text"])
        self.assertEqual("Core work\n任职要求\nQualifications", scoped["jd_text"])
        self.assertEqual("Primary work", related["jd_text"])
        self.assertEqual("Fixture\n职位描述\nPrimary work", related["full_text"])
        self.assertFalse(only_related["jd_section_found"])
        self.assertEqual("公司介绍\nOur company\n工作地址\nOffice\n岗位职责\nCore work\n任职要求\nExperience",
                         nested_footer["jd_text"])
        self.assertEqual((1,1,0), (gate["rows"],gate["unidentified_rows"],gate["identified_rows"]))


if __name__ == "__main__":
    unittest.main()

"""Exercise approval source selection using local tab and page observations only."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from browser import Browser, BrowserError
from ledger import Ledger
from scripts import deliver_engine, jd_reader
from storage import write_json


FIRST = "https://www.zhipin.com/web/geek/job?query=first"
SECOND = "https://www.zhipin.com/web/geek/job?query=second"


class TabFixture(Browser):
    def __init__(self):
        super().__init__()
        self.tabs = [{"tabId": 11, "active": False, "url": FIRST, "borrowed": True},
                     {"tabId": 22, "active": True, "url": SECOND, "borrowed": True}]
        self.cards = {11: ["one", "two"], 22: ["three"]}
        self.bound = []
        self.observations = []
        self.timing = dict(self.timing, locate_wait_seconds=0)

    def _command(self, name, args=None, **kwargs):
        if name in {"list_browser_tabs", "list_tabs"}:
            return {"tabs": self.tabs}
        if name == "attach_tab":
            tid = args["tabId"]
            self.bound.append(tid)
            return next(tab for tab in self.tabs if tab["tabId"] == tid)
        raise AssertionError(f"Unexpected bridge command: {name}")

    def _op(self, name, job=None):
        self.observations.append((self.tab_id, name))
        url = next(t["url"] for t in self.tabs if t["tabId"] == self.tab_id)
        if name == "inspect":
            return dict(url=url, target_url=url, rows=1, empty=False, user="fixture")
        if name == "cards":
            return {"jobs": [dict(jobId=key, title=key, company="Fixture Lab", salary="18K",
                                  source_url=url, page_order=i) for i, key in enumerate(self.cards[self.tab_id])]}
        if name == "detail":
            return dict(ready=True, jobId=job["jobId"], job_title=job["title"], company=job["company"],
                        has_more=False, jd_text="Example role and duties.", account_name="fixture", source_url=url,
                        jd_section_found=True, jd_clipped=False, full_text="Full example role and duties.",
                        identity_basis="panel_id")
        if name in {"locate", "select", "expand"}:
            return {}
        if name == "inspect_delivery":
            return dict(verified=True, button=self.plan["words"]["contacted"][0], unavailable="")
        raise AssertionError(f"Unexpected page action: {name}")


class SourceTabTests(unittest.TestCase):
    def test_legacy_approval_selects_unique_source_even_when_other_tab_is_active(self):
        browser = TabFixture()
        page = browser.attach_source(FIRST + "&ka=tracking")
        self.assertEqual(11, page["tabId"])
        self.assertEqual(FIRST, browser.expected_url)
        card = browser.align_card({"jobId":"one", "source_url":FIRST})
        jd = browser.read(card)
        self.assertEqual((11, FIRST), (jd["source_tab_id"], jd["source_url"]))

    def test_identical_lists_require_original_tab_or_stop(self):
        browser = TabFixture()
        browser.tabs[1]["url"] = FIRST
        with self.assertRaises(BrowserError):
            browser.attach_source(FIRST)
        self.assertEqual([], browser.bound)
        self.assertEqual(11, browser.attach_source(FIRST, 11)["tabId"])

    def test_older_approval_without_source_needs_one_unambiguous_list(self):
        browser = TabFixture()
        with self.assertRaises(BrowserError) as caught:
            browser.attach_source(None)
        self.assertEqual("wrong_landing", caught.exception.code)
        self.assertEqual([], browser.bound)
        browser.tabs.pop()
        self.assertEqual(11, browser.attach_source(None)["tabId"])

    def test_jd_reader_keeps_exported_cards_bound_to_their_original_tab(self):
        browser = TabFixture()
        browser.attach_source(FIRST, 11)
        cards = browser.surface()
        self.assertTrue(all(card["source_tab_id"] == 11 for card in cards))
        browser.bound.clear()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "cards.json"
            write_json(path, cards)
            args = SimpleNamespace(jobId="one", cards_file=path, profile=None, output=None,
                                   plan_status=False, daemon_url=None, work_dir=root)
            write_json(root / "user_profile.json", {"location_mode":"any", "daily_target":3})
            with patch.object(jd_reader.cli, "Browser", return_value=browser):
                result = jd_reader.read(args, root)
        self.assertEqual([11], browser.bound)
        self.assertEqual((11, "one"), (result["jd"]["source_tab_id"], result["jd"]["jobId"]))

    def test_full_jd_reader_preserves_exported_source_position_and_verifies_account(self):
        browser = TabFixture()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "cards.json"
            write_json(root / "user_profile.json", {"location_mode": "any", "screening_mode": "full_jd_first"})
            job = {"jobId": "one", "source_url": FIRST, "source_tab_id": 11,
                   "source_position": 784, "account_name": "fixture"}
            write_json(path, [job])
            args = SimpleNamespace(jobId="one", cards_file=path, profile=None, output=None,
                                   plan_status=False, daemon_url=None)
            with patch.object(jd_reader.cli, "Browser", return_value=browser), \
                    patch.object(browser, "read_complete", wraps=browser.read_complete) as strict_read:
                result = jd_reader.read(args, root)
                strict_read.assert_called_once_with(job)
                self.assertEqual(("one", 11, "fixture"),
                                 tuple(result["jd"][field] for field in ("jobId", "source_tab_id", "account_name")))
                self.assertEqual("fixture", browser.expected_user)
                write_json(path, [dict(job, account_name="different-account")])
                with self.assertRaises(BrowserError) as account:
                    jd_reader.read(args, root)
                self.assertEqual("account_mismatch", account.exception.code)
                self.assertEqual(1, strict_read.call_count)

    def test_full_jd_reader_binds_a_bare_id_to_the_verified_current_page(self):
        browser = TabFixture()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json(root / "user_profile.json", {"location_mode": "any", "screening_mode": "full_jd_first"})
            args = SimpleNamespace(jobId="three", profile=None, output=None, plan_status=False, daemon_url=None)
            with patch.object(jd_reader.cli, "Browser", return_value=browser), \
                    patch.object(browser, "read_complete", wraps=browser.read_complete) as strict_read:
                result = jd_reader.read(args, root)
            strict_read.assert_called_once_with({"jobId": "three", "source_url": SECOND, "source_tab_id": 22})
            self.assertEqual("three", result["jd"]["jobId"])

    def test_closed_or_repurposed_tab_is_never_replaced_by_another_list(self):
        for tabs in ([{"tabId":22,"url":FIRST,"active":True}],
                     [{"tabId":11,"url":SECOND,"active":True}, {"tabId":22,"url":FIRST,"active":False}]):
            with self.subTest(tabs=tabs):
                browser = TabFixture()
                browser.tabs = tabs
                with self.assertRaises(BrowserError):
                    browser.attach_source(FIRST, 11)
                self.assertEqual([], browser.bound)

    def test_foreground_platform_challenge_or_login_stops_source_binding(self):
        for url, code in (("https://www.zhipin.com/web/common/security", "risk_control"),
                          ("https://login.zhipin.com/", "auth_fail")):
            with self.subTest(code=code):
                browser = TabFixture()
                browser.tabs[1]["url"] = url
                with self.assertRaises(BrowserError) as caught:
                    browser.attach_source(FIRST, 11)
                self.assertEqual(code, caught.exception.code)
                self.assertEqual([], browser.bound)

    def test_batch_reuses_one_source_and_switches_for_the_next_approval(self):
        browser = TabFixture()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "user_profile.json"
            jobs = root / "approvals.json"
            write_json(profile, {"location_mode":"any","daily_target":10})
            approvals = []
            for key, url, tid in (("one", FIRST, 11), ("gone", FIRST, 11), ("three", SECOND, 22)):
                approvals.append({"jobId":key, "decision":"APPROVE", "title":key, "company":"Fixture Lab",
                                  "source_url":url, "jd":{"source_url":url,"source_tab_id":tid,
                                                         "account_name":"fixture","jobId":key}})
            write_json(jobs, approvals)
            args = SimpleNamespace(jobs_file=jobs, profile=profile, max=0, ack_risk=False, progress=None, daemon_url=None)
            with patch.object(deliver_engine.cli, "Browser", return_value=browser), \
                    patch.object(deliver_engine.cli, "page", wraps=deliver_engine.cli.page) as page:
                result = deliver_engine.run_batch(args, root)
            self.assertTrue(result["ok"], result)
            selections = [(c.kwargs["source_url"], c.kwargs["source_tab_id"], c.kwargs["expected_user"])
                          for c in page.call_args_list]
            self.assertEqual([(FIRST, 11, "fixture"), (SECOND, 22, "fixture")], selections)
            self.assertEqual(3, result["skip"])
            ledger = Ledger(root, readonly=True)
            self.assertTrue(ledger.seen("one"))
            self.assertTrue(ledger.seen("three"))
            self.assertFalse(ledger.seen("gone"))
            self.assertEqual([11, 22], [tid for tid, op in browser.observations if op == "inspect_delivery"])


if __name__ == "__main__":
    unittest.main()

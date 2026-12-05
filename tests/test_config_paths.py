"""Run configuration, independent readers and scoped recovery without a browser connection."""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from browser import Browser, BrowserError
from ledger import Ledger
from scripts import env_check, keyword_evolver, recommend_loader, standalone
from storage import (clear_location_stop, is_location_stop, load_run_profile, profile_source,
                     read_json, work_dir, write_json)


@contextmanager
def cwd(directory):
    previous = Path.cwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


class ConfigPaths(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / ".boss-submit"
        self.shared = self.root / "user_profile.json"
        self.batch = self.root / "round" / "profile.json"
        self.other = self.home / "elsewhere" / "profile.json"
        self.marker = self.root / "batch_delivery_stop.json"
        self.city_stop = dict(code="account_mismatch", detail="页面未显示画像的目标城市 上海")
        write_json(self.shared, dict(target_city="上海", city_code="101020100", search_keywords=["工程师"]))
        write_json(self.batch, dict(target_city="", city_code="101010100"))
        write_json(self.other, dict(target_city="北京", city_code="101010100"))
        for setup in (patch.dict(os.environ, {"BOSS_WORK_DIR":"", "BOSS_SUBMIT_DATA_DIR":"", "BOSS_SUBMIT_PROFILE":""}),
                      patch.object(Path, "home", return_value=self.home)):
            setup.start()
            self.addCleanup(setup.stop)

    def load(self, *args, **kwargs):
        source = profile_source(self.root, *args, **kwargs)
        profile = load_run_profile(source)
        return source, profile

    def invoke(self, entry, *options):
        args = ["tool", "--work-dir", str(self.root), *map(str, options)]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as output:
            code = standalone.run(standalone.parser("test"), "env-check", entry)
        return code, json.loads(output.getvalue())

    def test_batch_cwd_shares_ledger_and_explicit_roots_win(self):
        with cwd(self.batch.parent):
            self.assertEqual(self.root, work_dir())
            binding, _ = self.load(use_checkpoint=False)
            self.assertEqual((str(self.batch), "run_directory", "any"),
                             (binding["profile_path"], binding["profile_source"], binding["location_mode"]))
            self.assertEqual(self.other.parent, work_dir(self.other.parent))
            elsewhere = profile_source(self.other.parent)
            self.assertEqual(str(self.other), elsewhere["profile_path"])
            with patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE":str(self.shared)}):
                self.assertEqual("BOSS_SUBMIT_PROFILE", self.load()[0]["profile_source"])
                self.assertEqual(str(self.batch), self.load("profile.json")[0]["profile_path"])

    def test_bound_file_is_read_again_and_raw_and_effective_hashes_are_distinct(self):
        first, _ = self.load(self.other)
        original = self.other.read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(), first["profile_sha256"])
        self.other.write_bytes(original + b"  ")
        second, _ = self.load(state={"phase":"read", "profile_binding":first})
        self.assertEqual(("checkpoint", first["profile_hash"]), (second["profile_source"], second["profile_hash"]))
        self.assertNotEqual(first["profile_sha256"], second["profile_sha256"])
        self.other.unlink()
        with self.assertRaisesRegex(ValueError, "profile.json"):
            load_run_profile(second)
        self.assertFalse(second["profile_loaded"])
        self.assertNotIn("profile_hash", second)
        self.assertFalse(self.other.exists())

    def test_nearest_independent_ledger_wins_and_a_profile_only_batch_shares_it(self):
        nested = self.root / "ledger"
        run = nested / "round"
        runner = run / "runner"
        runner.mkdir(parents=True)
        Ledger(nested)
        write_json(run / "profile.json", dict(location_mode="any"))
        (runner / "job_records.sqlite3").write_bytes(b"unfinished")
        with cwd(runner):
            self.assertEqual(nested, work_dir())
            source = profile_source(work_dir())
            self.assertEqual(str(run / "profile.json"), source["profile_path"])
            with patch.dict(os.environ, {"BOSS_SUBMIT_DATA_DIR":str(self.root)}):
                self.assertEqual(self.root, work_dir())
                self.assertEqual(self.other.parent, work_dir(self.other.parent))

    def test_pending_recovery_reloads_attempted_config_and_current_workspace_starts_a_new_run(self):
        old, _ = self.load(self.shared)
        attempt, _ = self.load(self.other)
        state = {"phase":"halted", "profile_binding":old, "stop_config":attempt}
        with cwd(self.home):
            self.assertEqual("stop_config", self.load(state=state)[0]["profile_source"])
            state["stop_config"] = dict(attempt, profile_loaded=False)
            self.assertEqual(str(self.shared), self.load(state=state)[0]["profile_path"])

    def test_new_nested_workspace_supersedes_old_checkpoint_and_finished_init_returns_to_shared(self):
        old, _ = self.load(self.other)
        state = {"phase":"halted", "profile_binding":old}
        runner = self.batch.parent / "runner"
        runner.mkdir()
        with cwd(runner):
            for resume in (True, False):
                self.assertEqual(str(self.batch), self.load(state=state, use_checkpoint=resume)[0]["profile_path"])
            chosen, _ = self.load(self.other, state=state)
            state["profile_binding"] = chosen
            self.assertEqual(str(self.other), self.load(state=state)[0]["profile_path"])
        state["phase"] = "finished"
        with cwd(self.home):
            self.assertEqual(str(self.shared), self.load(state=state, use_checkpoint=False)[0]["profile_path"])
            self.assertEqual(str(self.other), self.load(state=state)[0]["profile_path"])

    def test_standalone_continues_same_override_until_profile_is_reselected_or_edited(self):
        original = self.other.read_bytes()
        first, _ = self.load(self.other, location_mode="any")
        standalone.remember_profile(self.root, "env-check", first)
        continued, _ = self.load(independent=True)
        self.assertEqual((str(self.other), "standalone_binding", "any"),
                         (continued["profile_path"], continued["profile_source"], continued["location_mode"]))
        self.assertEqual(original, self.other.read_bytes())
        self.assertEqual("target_city", self.load(self.other, use_checkpoint=False)[0]["location_mode"])
        self.assertEqual("target_city", self.load(self.shared, independent=True)[0]["location_mode"])
        write_json(self.other, dict(target_city="新城市", city_code="123456789"))
        self.assertEqual("target_city", self.load(independent=True)[0]["location_mode"])
        with cwd(self.batch.parent):
            self.assertEqual(str(self.batch), self.load(independent=True)[0]["profile_path"])

    def test_env_check_invalid_explicit_profile_is_reported_before_the_old_marker(self):
        write_json(self.marker, self.city_stop)
        with patch.object(standalone, "Browser", side_effect=AssertionError("browser called")):
            missing = self.batch.with_name("missing.json")
            code, result = self.invoke(env_check.check, "--profile", missing)
        self.assertNotEqual(0, code)
        self.assertEqual(str(missing), result["profile_binding"]["profile_path"])
        self.assertFalse(result["profile_binding"]["profile_loaded"])
        event = json.loads((self.root / "run.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(("profile_load_failed", result["profile_binding"]), (event["event"], event["profile_binding"]))
        self.assertFalse((self.root / "standalone_profile_binding.json").exists())
        self.assertEqual(self.city_stop, read_json(self.marker))
        self.assertFalse(missing.exists())

    def test_independent_check_rechecks_location_and_replaces_it_if_account_changed(self):
        write_json(self.marker, self.city_stop)
        driver = Mock(expected_user="", plan={"plan_version":"example"})
        driver.attach_current.return_value = driver.list_page.return_value = {
            "user":"fixture", "url":"https://www.zhipin.com/web/geek/jobs", "city_code":"",
            "rows":1, "empty":False, "target_url":"https://www.zhipin.com/web/geek/jobs"}
        driver.check_profile.side_effect = lambda page, p, **kw: Browser.check_profile(driver, page, p, **kw)
        driver.check.return_value = {}
        def entry(args, root):
            args.repair = args.snapshot = args.screenshot = False
            return env_check.check(args, root)
        with patch.object(standalone, "Browser", return_value=driver):
            code, result = self.invoke(entry, "--profile", self.batch)
            self.assertEqual((0, "unrestricted", "any"), (code, result["city_match"], result["profile_binding"]["location_mode"]))
            self.assertFalse(self.marker.exists())
            write_json(self.other, dict(target_city="广州", city_code=""))
            code, result = self.invoke(entry, "--profile", self.other)
            self.assertEqual((0, "unknown", "target_city", "广州"),
                             (code, result["city_match"], result["location_mode"], result["work_city"]))
            write_json(self.marker, self.city_stop)
            write_json(self.batch, dict(user_name="different"))
            code, result = self.invoke(entry, "--profile", self.batch)
        self.assertNotEqual(0, code)
        stopped = read_json(self.marker)
        self.assertEqual("account_mismatch", stopped["code"])
        self.assertFalse(is_location_stop(stopped["code"], stopped["detail"]))
        self.assertEqual(result["profile_binding"], stopped["profile_binding"])
        clear_location_stop(self.root, self.city_stop)
        self.assertEqual(stopped, read_json(self.marker))
        with self.assertRaises(BrowserError):
            standalone.check_stop(self.root)

    def test_standalone_reader_requires_the_active_task_page_filters(self):
        from storage import Checkpoint
        from workflow import Workflow

        binding, _ = self.load(self.batch)
        target = {"url": "https://www.zhipin.com/web/geek/job-recommend", "tab_id": 17,
                  "applied_filters": [{"group": "Group", "value": "Option"}]}
        write_json(Checkpoint(self.root).path,
                   dict(phase="read", tab_id=17, browser_kind="chrome", profile_hash=binding["profile_hash"],
                        target_page=target, account_name="fixture"))
        args = SimpleNamespace(profile=self.batch, step="status", daemon_url=None)
        driver = Mock()
        driver.restore_filters.side_effect = BrowserError("page_filter_unverified", "unverified control")
        with patch.object(Workflow, "browser", return_value=driver):
            with self.assertRaises(BrowserError) as error:
                standalone.page(args, self.root)
        self.assertEqual("page_filter_unverified", error.exception.code)
        driver.restore_filters.assert_called_once()
        driver.resume.assert_not_called()

    def test_exhausted_collector_with_legacy_city_stop_checks_the_bound_account_before_returning(self):
        write_json(self.marker, self.city_stop)
        binding, _ = self.load(self.batch)
        write_json(self.root / "recommend_progress.json",
                   dict(city_code="", tab_id=5, session="boss-submit-test", target_url="fixture", borrowed=True,
                        seen_ids=[], batch={"exhausted":True, "exhaust_verified":True}, account_name="kept", profile_binding=binding))
        driver = Mock(tab_id=5, borrowed_tab=None, expected_url="fixture")
        args = SimpleNamespace(profile=self.batch, batch_size=None, city="101010100", reset=False, daemon_url=None)
        with patch.object(standalone, "Browser", return_value=driver), patch.object(standalone, "Ledger"):
            result = recommend_loader.collect(args, self.root)
        self.assertTrue(result["exhausted"])
        self.assertEqual(("kept", 5), (driver.expected_user, driver.borrowed_tab))
        driver.check_profile.assert_called_once()
        driver.collect.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_keyword_evaluation_uses_run_profile(self):
        with cwd(self.batch.parent):
            args = SimpleNamespace(profile=None, action="evaluate")
            keyword_evolver.run(args, self.root)
        self.assertEqual("any", args.profile_binding["location_mode"])

    def test_recommend_loader_resumes_partial_batch_without_truncating_windows(self):
        driver = Mock(tab_id=7, borrowed_tab=None, expected_url="https://www.zhipin.com/web/geek/job-recommend",
                      session="fixture-collection")
        driver.open.return_value = driver.resume.return_value = {"user": "fixture"}
        def window(*keys, exhausted=False):
            jobs = [{"jobId": key} for key in keys]
            return {"new_jobs": jobs, "jobs": jobs, "state": {"exhausted": exhausted}}
        args = SimpleNamespace(profile=self.batch, batch_size=3, city=None, reset=False, daemon_url=None)
        with patch.object(standalone, "Browser", return_value=driver), patch.object(standalone, "Ledger"):
            driver.collect.side_effect = [window("a", "b"), KeyboardInterrupt]
            with self.assertRaises(KeyboardInterrupt):
                recommend_loader.collect(args, self.root)
            partial = read_json(self.root / "recommend_progress.json")
            self.assertEqual((0, 2), (partial["batch"]["batch_num"], partial["batch"]["open_batch_count"]))
            driver.collect.side_effect = [window("c", "d"), window(exhausted=True)]
            result = recommend_loader.collect(args, self.root)
            self.assertEqual((1, 4), (result["batch_num"], result["total_extracted"]))

    def test_auxiliary_recommendation_can_resume_after_unverified_page_end(self):
        driver = Mock(tab_id=7, expected_url="https://www.zhipin.com/web/geek/job-recommend",
                      session="fixture-collection", timing={"batch_size": 3})
        driver.open.return_value = driver.resume.return_value = {"user": "fixture"}

        def window(key, verified):
            jobs = [{"jobId": key}]
            return {"new_jobs": jobs, "jobs": jobs, "state": {"exhausted": True, "exhaust_verified": verified}}

        args = SimpleNamespace(profile=self.batch, city=None, batch_size=3, reset=False, daemon_url=None)
        with patch.object(standalone, "Browser", return_value=driver), patch.object(standalone, "Ledger"):
            driver.collect.side_effect = [window("first", False), window("later", True)]
            first = recommend_loader.collect(args, self.root)
            self.assertEqual(("unfinished", False), (first["source_status"], first["exhausted"]))
            final = recommend_loader.collect(args, self.root)
            self.assertTrue(final["exhaust_verified"])
            self.assertEqual({"first", "later"}, set(read_json(self.root / "recommend_progress.json")["seen_ids"]))
            self.assertEqual(2, driver.collect.call_count)

    def test_keyword_navigation_ignores_stale_cli_city_for_any_location_and_keeps_account_stop(self):
        write_json(self.marker, {"code":"account_mismatch", "detail":"账号不符"})
        args = SimpleNamespace(profile=self.batch, action="navigate", keyword="工程师", city="101020100")
        with patch("scripts.keyword_evolver.Browser", side_effect=AssertionError("browser called")):
            with self.assertRaises(BrowserError) as error:
                keyword_evolver.run(args, self.root)
        self.assertEqual("account_mismatch", error.exception.code)


if __name__ == "__main__":
    unittest.main()

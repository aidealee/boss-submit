"""Exercise the real workflow, checkpoint and ledger using a read-only page fixture."""
import hashlib
from contextlib import ExitStack
from io import BytesIO
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from browser import Browser, BrowserError, CHROME_EXTENSION
from scripts.serial_loop import parser
from storage import Checkpoint, now, read_json, write_json
from workflow import Workflow


class DetachedChromeWitness(unittest.TestCase):
    @staticmethod
    def missing(message):
        payload = json.dumps({"error": {"code": "tool_error", "message": message}}).encode()
        return HTTPError("http://localhost/command", 502, "fixture", {}, BytesIO(payload))

    def test_missing_bound_tab_can_use_independent_chrome_evidence_only_for_parent(self):
        b = Browser(tab_id=21, session="test-round")
        message = f'session "{b.session}" has no tab 21 — call list_tabs to see its tabs'
        for worker, detail, permits_recovery in [(None, message, True), (21, message, False),
                                                  (None, "an unrelated bridge error", False)]:
            with self.subTest(worker=worker, detail=detail):
                b.review_tab = worker
                with ExitStack() as checks:
                    error = self.missing(detail)
                    checks.callback(error.close)
                    checks.enter_context(patch.object(b, "_request", side_effect=error))
                    visible = checks.enter_context(patch.object(b, "_identity_command", return_value={"tabs": []}))
                    checks.enter_context(patch.object(b, "_native_witness", return_value=True))
                    if permits_recovery:
                        b._confirm_browser()
                        visible.assert_called_once()
                    else:
                        with self.assertRaises(HTTPError):
                            b._confirm_browser()
                        visible.assert_not_called()


    def test_identity_never_borrows_an_unrelated_page_or_protected_build(self):
        b=Browser(session="original-task")
        unrelated=[{"tabId":12,"url":"https://example.test/","active":True}]
        for version in ("2.0.40","2.0.43"):
            with self.subTest(version=version), ExitStack() as stack:
                b._check_extension({"extension_connected":True,"extension_id":CHROME_EXTENSION,
                     "tab_id_arg":True,"capabilities":{"tab_lifecycle":1},"extension_version":version})
                check=stack.enter_context(patch.object(b,"_native_witness",return_value=True))
                invoke=stack.enter_context(patch.object(b,"_identity_command",return_value={"tabs":unrelated}))
                b._confirm_browser()
                self.assertEqual("windows_peer",b.identity_source)
                check.assert_called_once()
                if version=="2.0.43":
                    invoke.assert_not_called()
                else:
                    invoke.assert_called_once_with("list_browser_tabs",{})


class ListPage:
    check_profile = Browser.check_profile
    user = "fixture-user"
    url = "https://www.zhipin.com/web/geek/jobs"

    def __init__(self, *, tab_id=None, expected_url=None, **kwargs):
        self.tab_id = tab_id
        self.expected_url = expected_url
        self.expected_user = ""
        self.borrowed_tab = self.work_id = None

    def check(self):
        return {}

    def resume(self):
        return dict(tabId=self.tab_id, user=self.user, city="算法工程师（上海）", rows=2,
                    url=self.url, target_url=self.url, city_code="")

    def open(self, profile, keyword=None):
        self.tab_id = 11
        return self.check_profile(self.resume(), profile)

    def finish(self, work_id, *, handoff=False):
        return {"handoff": handoff}


class StartupRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        environment = patch.dict(os.environ, {"BOSS_SUBMIT_PROFILE": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.browser = patch("workflow.Browser", ListPage)
        self.browser.start()
        self.addCleanup(self.browser.stop)
        self.shared = self.root / "user_profile.json"
        self.local = self.root / "round" / "profile.json"
        write_json(self.shared, {"target_city": "上海", "city_code": "101020100", "daily_target": 20})
        write_json(self.local, {"target_city": "", "city_code": "101010100", "daily_target": 20})
        self.marker = self.root / "batch_delivery_stop.json"

    def flow(self, step, *args):
        return Workflow(self.root, parser().parse_args(["--step", step, *map(str, args)]))

    def stop(self, code="account_mismatch", detail="页面未显示画像的目标城市 上海"):
        document = dict(code=code, detail=detail, at=now().isoformat())
        write_json(self.marker, document)
        return document

    def test_first_start_reads_actual_batch_before_old_stop(self):
        self.stop()
        flow = self.flow("init", "--profile", self.local)
        result = flow.run()
        self.assertEqual("confirm", result["next"])
        binding = Checkpoint(self.root).state["profile_binding"]
        self.assertEqual(str(self.local), binding["profile_path"])
        self.assertEqual(hashlib.sha256(self.local.read_bytes()).hexdigest(), binding["profile_sha256"])
        self.assertEqual("any", binding["location_mode"])
        self.assertFalse(self.marker.exists())
        repeat = self.flow("resume")
        self.assertEqual("confirm", repeat.run()["next"])
        self.assertEqual(binding["profile_sha256"], repeat.binding["profile_sha256"])

    def test_invalid_config_is_traced_and_does_not_release_stop(self):
        marker = self.stop()
        missing = self.root / "absent.json"
        flow = self.flow("init", "--profile", missing)
        with self.assertRaisesRegex(ValueError, "absent.json"):
            flow.run()
        last = json.loads((self.root / "run.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(str(missing), last["config"]["profile_path"])
        self.assertFalse(last["config"]["profile_loaded"])
        self.assertEqual(marker, read_json(self.marker))

    def test_resume_with_only_legacy_batch_stop_initializes_current_profile(self):
        self.stop()
        flow = self.flow("resume", "--profile", self.local)
        self.assertEqual("confirm", flow.run()["next"])
        self.assertEqual(str(self.local), flow.s["profile_binding"]["profile_path"])
        self.assertFalse(self.marker.exists())

    def test_reselected_list_rebuilds_old_queue_after_city_hold(self):
        flow = self.flow("init", "--profile", self.local)
        flow.run()
        flow.s.update(phase="halted", halted_from="decide", stop_reason="city_mismatch",
                      queue=[{"jobId":"old-list-item"}], decision={"decision":"APPROVE"})
        flow.save()
        original = ListPage.resume
        def changed_tab(driver):
            if driver.expected_url:
                raise BrowserError("wrong_landing", "列表筛选已更新")
            return original(driver)
        with patch.object(ListPage, "resume", changed_tab):
            restart = self.flow("resume")
            self.assertEqual("confirm", restart.run()["next"])
        self.assertFalse(restart.s["queue"])
        self.assertIsNone(restart.s["decision"])

    def test_changed_profile_discards_old_approval_and_keeps_round_and_ledger(self):
        first = self.flow("init", "--profile", self.shared, "--additional", 3)
        first.run()
        round_id = first.s["round_id"]
        for job, status, kind in (("confirmed", "success", "delivery_notice"), ("uncertain", "unknown", "")):
            first.ledger.record(first.s["session_id"], {"jobId": job}, status, round_id=round_id,
                                receipt={"evidence_kind": kind})
        first.s.update(phase="decide", queue=[{"jobId":"previous-job"}], current_jd={"jobId":"previous-job"},
                       decision={"decision":"APPROVE", "jobId":"previous-job"})
        first.save()
        changed = self.flow("decide", "--profile", self.local)
        self.assertEqual("profile_changed", changed.run()["code"])
        self.assertEqual(str(self.local), changed.s["stop_config"]["profile_path"])
        self.stop()
        resumed = self.flow("resume")
        result = resumed.run()
        self.assertEqual("confirm", result["next"])
        self.assertEqual((round_id, 1, 2), (result["round_id"], result["round_confirmed"], result["remaining"]))
        self.assertEqual(1, len(resumed.ledger.pending_round_contacts(round_id)))
        self.assertTrue(resumed.ledger.seen("confirmed"))
        self.assertEqual(str(self.local), resumed.s["profile_binding"]["profile_path"])
        self.assertIsNone(resumed.s["decision"])
        self.assertFalse(resumed.s["queue"])
        self.assertIsNone(read_json(self.root / "current_jd.json"))

    def test_old_serial_city_hold_rechecks_page_and_restores_its_phase(self):
        flow = self.flow("init", "--profile", self.local)
        flow.run()
        flow.s.update(phase="halted", halted_from="batch", stop_reason="account_mismatch", stop_manual=True,
                      stop_detail="当前页面城市代码与用户画像不一致")
        flow.save()
        self.stop()
        result = self.flow("resume").run()
        self.assertEqual("next-batch", result["next"])
        self.assertFalse(self.marker.exists())
        self.assertEqual("", Checkpoint(self.root).state["stop_reason"])

    def test_account_switch_during_city_recheck_stops_work(self):
        flow = self.flow("init", "--profile", self.local)
        flow.run()
        held = self.stop()
        with patch.object(ListPage, "user", "different-user"):
            result = self.flow("resume").run()
        self.assertEqual("account_mismatch", result["code"])
        self.assertIn("账号", result["detail"])
        self.assertTrue(Checkpoint(self.root).state["stop_manual"])
        self.assertEqual(held, read_json(self.marker))
        self.assertEqual("account_mismatch", self.flow("resume", "--location-mode", "any").run()["code"])

    def test_platform_and_identity_holds_remain_for_new_config_and_probe(self):
        for code in ("daily_limit", "comm_limit", "risk_control", "auth_fail", "account_mismatch"):
            with self.subTest(code=code):
                marker = self.stop(code, "真实账号或平台提示")
                for step in ("init", "resume", "probe-read"):
                    flow = self.flow(step, "--profile", self.local, "--location-mode", "any")
                    self.assertEqual(code, flow.run()["code"])
                    self.assertTrue(flow.binding["profile_loaded"])
                    self.assertEqual(marker, read_json(self.marker))

    def test_missing_new_profile_does_not_replay_inflight_contact(self):
        flow = self.flow("init", "--profile", self.local, "--additional", 2)
        flow.run()
        flow.s.update(phase="sending", queue=[{"jobId":"unconfirmed"}], inflight={"operation_id":"op", "index":1})
        flow.save()
        self.local.unlink()
        result = self.flow("resume").run()
        self.assertTrue(result["needs_user"])
        self.assertEqual("op", result["inflight"]["operation_id"])
        self.assertEqual(0, flow.ledger.confirmed_round_success(flow.s["round_id"]))


if __name__ == "__main__":
    unittest.main()

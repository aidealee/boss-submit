"""Command scope and reusable package checks at the actual Dot entry point."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import policy
from scripts import serial_loop


class CommandContract(unittest.TestCase):
    def test_misplaced_decision_cannot_run_a_saved_approval(self):
        with tempfile.TemporaryDirectory() as d:
            for flags in (["--decision", "REJECT"], ["--decision-file", "new.json"], ["--outcome", "failed"]):
                output = io.StringIO()
                args = ["serial_loop", "--work-dir", d, "--step", "decide", *flags]
                with self.subTest(flags=flags), patch.object(sys, "argv", args), redirect_stdout(output):
                    with patch.object(serial_loop, "Workflow", side_effect=AssertionError("must not run")):
                        self.assertEqual(serial_loop.main(), 2)
                    self.assertIn(flags[0], json.loads(output.getvalue())["error"]["message"])
            self.assertFalse(list(Path(d).iterdir()))

    def test_idle_status_does_not_report_its_own_export_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            args = ["serial_loop", "--work-dir", directory, "--step", "status"]
            with redirect_stdout(io.StringIO()) as output, patch.object(sys, "argv", args):
                self.assertEqual(serial_loop.main(), 0)
            self.assertFalse(json.loads(output.getvalue())["data"]["lock"]["active"])
            self.assertTrue((Path(directory) / "delivery_unified.json").is_file())

    def test_read_probe_cannot_open_a_page_while_the_coordinator_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            args = ["serial_loop", "--work-dir", directory, "--step", "probe-read"]
            with serial_loop.exclusive(directory, step="decide"), patch.object(sys, "argv", args):
                with redirect_stdout(io.StringIO()) as output, patch.object(serial_loop, "Workflow") as constructor:
                    self.assertEqual(serial_loop.main(), 2)
                    constructor.assert_not_called()
                self.assertEqual("run_locked", json.loads(output.getvalue())["error"]["code"])

    def test_content_cache_invalidates_when_source_changes_or_another_module_is_added(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            package, cache = root / "package", root / "data"
            package.mkdir()
            source = package / "runtime.py"
            source.write_text("import math", encoding="utf-8")
            with patch.object(policy, "ROOT", package), patch.object(policy, "_check_source", wraps=policy._check_source) as scan:
                self.assertEqual([], policy._check_package(cache))
                self.assertEqual([], policy._check_package(cache))
                self.assertEqual(1, scan.call_count)
                source.write_text("import eval", encoding="utf-8")  # same byte length
                self.assertTrue(policy._check_package(cache))
                source.write_text("import math", encoding="utf-8")
                (package / "second.py").write_text("import replay", encoding="utf-8")
                self.assertTrue(policy._check_package(cache))

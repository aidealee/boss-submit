"""Atomic publication while native workers inspect their tickets and checkpoint on Windows."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from storage import read_json, write_json


class ConcurrentCheckpoint(unittest.TestCase):
    def test_transient_share_denial_retries_only_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            write_json(path, {"seq": 1})
            rename = os.replace
            attempts = []

            def sharing_violation(source, dest):
                attempts.append(source)
                if len(attempts) == 1:
                    self.assertEqual({"seq": 1}, read_json(path))
                    error = PermissionError("reader still has the old handle")
                    error.winerror = 32
                    raise error
                return rename(source, dest)

            with patch("storage.os.replace", side_effect=sharing_violation):
                write_json(path, {"seq": 2})
            self.assertEqual(2, len(attempts))
            self.assertEqual(attempts[0], attempts[1])
            self.assertEqual({"seq": 2}, read_json(path))

    def test_reader_retries_share_conflict_without_treating_it_as_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            error = PermissionError("sharing violation")
            error.winerror = 5
            with patch.object(Path, "read_bytes", side_effect=[error, b'{"seq": 2}']):
                self.assertEqual({"seq": 2}, read_json(path))

    def test_persistent_share_denial_leaves_old_checkpoint_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            write_json(path, {"seq": 1})
            error = PermissionError("persistent conflict")
            error.winerror = 5
            with patch("storage.os.replace", side_effect=error), patch("storage.time.monotonic", side_effect=[0, 2]):
                with self.assertRaises(PermissionError):
                    write_json(path, {"seq": 2})
            self.assertEqual({"seq": 1}, read_json(path))
            self.assertEqual([path], list(path.parent.iterdir()))

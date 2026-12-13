"""Isolated sanitization and process observation decisions."""

import importlib.util
from pathlib import Path
import signal
import unittest
from unittest import mock


path = Path(__file__).resolve().parents[1] / "ship_checks.py"
spec = importlib.util.spec_from_file_location("ship_checks_unit", path)
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


class CheckUnitTests(unittest.TestCase):
    def test_redaction_controls_and_binary(self):
        raw = b'\x1b[31mpassword=abc token=def Bearer ghi mysql://user:pwd@host\x00\xff\n'
        text = checks.sanitize(raw)
        for secret in ("abc", "def", "ghi", "user:pwd", "\x1b", "\x00"):
            self.assertNotIn(secret, text)
        self.assertIn("REDACTED", text)
        self.assertEqual(checks.sanitize(b"secret-cut-line", truncated=True), "")

    def test_process_group_permission_error_is_uncertain_not_crash(self):
        with mock.patch.object(checks.os, "killpg", side_effect=PermissionError):
            self.assertTrue(checks.group_alive(123))
            self.assertFalse(checks.signal_group(123, signal.SIGTERM))

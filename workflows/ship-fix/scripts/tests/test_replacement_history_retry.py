"""Retry transient replacement publication without accepting changed history."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib/replacement_history.py"
spec = importlib.util.spec_from_file_location("test_replacement_history_retry_lib", path)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def require(condition, message):
    if not condition:
        raise ValueError(message)


class ReplacementHistoryRetryTests(unittest.TestCase):
    def verify(self, inspect, expected):
        with patch.object(history.time, "sleep"):
            history.verify_closed_setup_history(inspect, Path("/run/contract.json"), {}, expected, require=require)

    def test_disappearing_publication_temporary_retries_full_inspection(self):
        missing = FileNotFoundError(2, "No such file", ".setup-replacement-" + "a" * 32)
        expected = {"/run/contract.json": "sha256"}
        inspect = Mock(side_effect=[missing, expected])
        self.verify(inspect, expected)
        self.assertEqual(2, inspect.call_count)

    def test_publication_temporary_must_disappear_before_history_is_accepted(self):
        expected = {"/run/contract.json": "sha256"}
        extra = {**expected, "/run/.setup-replacement-" + "a" * 32: "temporary"}
        inspect = Mock(side_effect=[extra, expected])
        self.verify(inspect, expected)
        self.assertEqual(2, inspect.call_count)
        with self.assertRaisesRegex(ValueError, "Replaced setup artifacts changed"):
            self.verify(Mock(return_value=extra), expected)

    def test_missing_or_changed_evidence_is_not_accepted(self):
        missing = FileNotFoundError(2, "No such file", "contract.json")
        inspect = Mock(side_effect=missing)
        with self.assertRaises(FileNotFoundError):
            self.verify(inspect, {"/run/contract.json": "sha256"})
        self.assertEqual(1, inspect.call_count)
        with self.assertRaisesRegex(ValueError, "Replaced setup artifacts changed"):
            self.verify(Mock(return_value={"/run/contract.json": "changed"}),
                        {"/run/contract.json": "sha256"})

    def test_changed_directory_is_reinspected_and_permanent_change_fails(self):
        expected = {"/run/contract.json": "sha256"}
        inspect = Mock(side_effect=[ValueError("Setup directory changed during inspection"), expected])
        self.verify(inspect, expected)
        self.assertEqual(2, inspect.call_count)
        with self.assertRaisesRegex(ValueError, "Setup directory changed"):
            self.verify(Mock(side_effect=ValueError("Setup directory changed during inspection")), expected)

"""Capture stabilization decisions with independent synthetic observations."""

from pathlib import Path
import unittest
from unittest.mock import patch

from state_fixtures import state


class StateCaptureUnitTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path("/synthetic/repo")
        self.manifest = {"fingerprint": "original"}

    def test_unstable_capture_is_rejected(self):
        different = {**self.manifest, "fingerprint": "changed"}
        with patch.object(state, "capture_once", side_effect=[self.manifest, different, self.manifest, different, self.manifest]):
            with self.assertRaises(ValueError):
                state.capture(self.repo, ["source.txt"])

    def test_capture_recovers_after_a_transient_change_only_when_two_scans_match(self):
        different = {**self.manifest, "fingerprint": "changed"}
        with patch.object(state, "capture_once", side_effect=[self.manifest, different, different]) as scan:
            self.assertEqual(different, state.capture(self.repo, ["source.txt"]))
        self.assertEqual(3, scan.call_count)

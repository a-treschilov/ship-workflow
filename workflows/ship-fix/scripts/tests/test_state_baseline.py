"""Isolated workflow tests; set SHIP_TEST_TMPDIR to the session scratchpad."""

import copy
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch


from state_fixtures import SCRIPT, StateFixture, finding, state


class StateBaselineTests(StateFixture, unittest.TestCase):
    def test_new_deleted_and_renamed_paths(self):
        for path in ("source.txt", "renamed.txt", "new.txt"):
            state.baseline(self.repo, self.base, path)
        self.source.rename(self.repo / "renamed.txt")
        (self.repo / "new.txt").write_text("new\n")
        changes = {entry["path"]: entry for entry in
                   state.delta(self.repo, self.base, ["source.txt", "renamed.txt", "new.txt"])["changes"]}
        self.assertEqual("missing", changes["source.txt"]["after"]["kind"])
        self.assertEqual("missing", changes["renamed.txt"]["before"]["kind"])
        self.assertIn("+new", changes["new.txt"]["diff"])

    def test_created_then_removed_is_empty_delta(self):
        state.baseline(self.repo, self.base, "new.txt")
        new = self.repo / "new.txt"
        new.write_text("transient")
        new.unlink()
        self.assertEqual([], state.delta(self.repo, self.base, ["new.txt"])["changes"])

    def test_baseline_tampering_is_rejected(self):
        state.baseline(self.repo, self.base, "source.txt")
        (self.base / "source.txt").write_text("tampered")
        with self.assertRaises(ValueError):
            state.delta(self.repo, self.base, ["source.txt"])
        with self.assertRaises(ValueError):
            state.baseline(self.repo, self.base, "source.txt")

    def test_baseline_alias_uses_existing_first_touch_record(self):
        if not (self.repo / "SOURCE.TXT").exists():
            self.skipTest("filesystem distinguishes case")
        state.baseline(self.repo, self.base, "source.txt")
        state.baseline(self.repo, self.base, "SOURCE.TXT")
        self.source.write_text("changed\n")
        changes = state.delta(self.repo, self.base, ["SOURCE.TXT"])["changes"]
        self.assertEqual("SOURCE.TXT", changes[0]["path"])
        self.assertIn("+changed", changes[0]["diff"])
        (self.base / "source.txt").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "Baseline was modified"):
            state.baseline(self.repo, self.base, "SOURCE.TXT")

    def test_unrecorded_alias_baseline_is_rejected(self):
        if not (self.repo / "SOURCE.TXT").exists():
            self.skipTest("filesystem distinguishes case")
        self.base.mkdir()
        (self.base / "source.txt").write_text("unrecorded")
        with self.assertRaisesRegex(ValueError, "Unrecorded baseline"):
            state.baseline(self.repo, self.base, "SOURCE.TXT")

    def test_hard_links_keep_distinct_first_touch_records(self):
        os.link(self.source, self.repo / "other.txt")
        state.baseline(self.repo, self.base, "source.txt")
        with self.assertRaisesRegex(ValueError, "Missing first-touch record"):
            state.delta(self.repo, self.base, ["other.txt"])
        state.baseline(self.repo, self.base, "other.txt")
        self.assertTrue((self.base / ".ship-state" / (state.digest("other.txt") + ".json")).is_file())


if __name__ == "__main__":
    unittest.main()

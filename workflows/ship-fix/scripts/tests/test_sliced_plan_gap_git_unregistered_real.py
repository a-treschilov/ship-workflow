"""A Git plan-gap author cannot discard the pre-run ignored file baseline."""

import subprocess
import unittest
from pathlib import Path
from test_sliced_plan_gap_reproduction import SlicedPlanGapReproduction
from lifecycle_context import workflow


class SlicedPlanGapGitUnregisteredTests(SlicedPlanGapReproduction):
    def test_existing_ignored_file_is_reported_with_its_preserved_baseline(self):
        (self.repo / ".gitignore").write_text("a-new.txt\n")
        (self.repo / "a-new.txt").write_text("user work\n")
        for args in (("init", "-q"), ("config", "user.name", "Workflow Test"),
                     ("config", "user.email", "workflow@example.invalid"), ("add", "--all"),
                     ("commit", "-qm", "fixture")):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.unregistered_work = True
        self.test_sliced_plan_gap_currently_stops_after_checker()
        initial = workflow.history(self.run / "api")[0][2]
        self.assertEqual("user work\n", (Path(initial["baseline_dir"]) / "a-new.txt").read_text())
        self.assertTrue(initial.get("git_slice_baselines_path"))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedPlanGapGitUnregisteredTests("test_existing_ignored_file_is_reported_with_its_preserved_baseline")])

"""Git integration must not use the non-Git inventory despite the default policy."""

import json
from pathlib import Path
import subprocess
import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests
from test_slice_recovery import workflow


class SliceRepoGitPolicyRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        if getattr(self, "ignore_new", False):
            (self.repo / ".gitignore").write_text("a-new.txt\n")
        git("init", "-q")
        git("add", "--", "source.txt", "a.txt", "b.txt")
        if getattr(self, "ignore_new", False):
            git("add", "--", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        return super().prepare_run(**{**kwargs, "complete_inventory": True})

    def test_default_policy_repairs_git_slices_without_non_git_inventory(self):
        self.exercise_repo_recovery(automatic=True)
        value = workflow.contract(self.contract)
        self.assertTrue(value["telemetry_policy"]["non_git_inventory_required"])
        initial = workflow.history(self.run / "api")[0][2]
        self.assertNotIn("non_git_inventory_path", initial)
        self.assertIn("slice_source_scope_path", initial)
        proof = json.loads(Path(initial["slice_source_scope_path"]).read_text())
        self.assertEqual([], proof["additions"])
        starts = list((self.run / "telemetry").glob("auto-slice-repo-repair-*-start.json"))
        self.assertEqual(1, len(starts))
        self.assertNotIn("slice_integration_inventory", json.loads(starts[0].read_text()))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitPolicyRealTests(
        "test_default_policy_repairs_git_slices_without_non_git_inventory")])

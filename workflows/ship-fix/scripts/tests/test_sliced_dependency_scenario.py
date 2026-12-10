"""Ensure the end-to-end fixture fails only at the dependent recheck."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_sliced_dependency_gate_real import dependency_check_code


class DependencyScenarioTests(unittest.TestCase):
    def test_check_changes_after_predecessor_acceptance_and_then_repair(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            states = root / "states"
            repo.mkdir()
            states.mkdir()
            (repo / "a.txt").write_text("a2\n")
            (repo / "b.txt").write_text("b1\n")
            state = states / "state-1.json"
            def run():
                return subprocess.run([sys.executable, "-I", "-B", "-c", dependency_check_code(states)],
                                      cwd=repo, capture_output=True).returncode
            state.write_text(json.dumps({"status": "edited-unverified"}))
            self.assertEqual(0, run())
            state.write_text(json.dumps({"status": "accepted"}))
            self.assertNotEqual(0, run())
            (repo / "b.txt").write_text("b2\n")
            self.assertEqual(0, run())


if __name__ == "__main__":
    unittest.main()

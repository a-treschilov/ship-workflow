"""Do not replace source changed after an unstarted integration was retired."""

import hashlib
import json
import unittest
from unittest.mock import patch

from test_slice_repo_preintent_reproduction import SliceRepoPreintentTests, dispatch


class SliceRepoPreintentDriftTests(SliceRepoPreintentTests):
    def test_changed_full_source_after_retirement_is_preserved(self):
        implementation = dispatch.load("autonomous_implementation")
        preintent = dispatch.load("slice_repo_preintent")
        original_load = dispatch.load
        start = implementation.phase.agent_operation.start
        record = preintent.record
        retired, changed = [], []

        def intercept(directory, identifier):
            if not identifier.startswith("auto-slice-repo-repair-"):
                return start(directory, identifier)
            if retired:
                raise AssertionError("Replacement launched after source drift")
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("worker failed before intent")
            retired.append(identifier)
            return None

        def record_then_change(*args, **kwargs):
            result = record(*args, **kwargs)
            (self.repo / "b.txt").write_text("user work\n")
            changed.append(True)
            return result

        def load(name):
            if name == "autonomous_implementation":
                return implementation
            if name == "slice_repo_preintent":
                return preintent
            return original_load(name)

        with patch.object(dispatch, "load", side_effect=load), \
             patch.object(preintent, "record", side_effect=record_then_change), \
             patch.object(implementation.phase.agent_operation, "start", side_effect=intercept):
            with self.assertRaises((AssertionError, ValueError)):
                self.exercise_repo_recovery()
        self.assertTrue(changed, "Test did not reach retirement")
        self.assertEqual("user work\n", (self.repo / "b.txt").read_text())
        operations = self.run / "operations"
        self.assertTrue((operations / (retired[0] + "-slice-repo-retired.json")).exists())
        self.assertFalse(list(operations.glob(retired[0] + "-retry-*-task.json")))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoPreintentDriftTests("test_changed_full_source_after_retirement_is_preserved")])

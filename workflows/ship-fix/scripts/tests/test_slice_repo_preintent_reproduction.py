"""An unstarted slice repo-review repair must not relaunch the same operation."""

import hashlib
import json
import unittest
from unittest.mock import patch

from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests, dispatch, coordinator


class SliceRepoPreintentTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "complete_inventory": True})

    def test_failed_launch_uses_a_new_attempt(self):
        implementation = dispatch.load("autonomous_implementation")
        original_load = dispatch.load
        real_initial = implementation.phase.agent_operation.start
        real_rejoin = dispatch.agent.start
        failed = []
        def initial(directory, identifier):
            if not identifier.startswith("auto-slice-repo-repair-") or "-retry-" in identifier:
                return real_initial(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            target = getattr(self, "failed_slice", None)
            binding = json.loads(task["prompt"].splitlines()[0].split("=", 1)[1])
            if target is not None and binding["slice_id"] != target:
                return real_initial(directory, identifier)
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("slice repo repair failed before intent")
            failed.append(identifier)
            return None
        def rejoin(directory, identifier):
            if identifier in failed:
                raise RuntimeError("same failed slice repo operation relaunched")
            return real_rejoin(directory, identifier)
        with patch.object(dispatch, "load", side_effect=lambda name: implementation if name == "autonomous_implementation" else original_load(name)), \
             patch.object(coordinator, "dispatch", dispatch), \
             patch.object(implementation.phase.agent_operation, "start", side_effect=initial), \
             patch.object(dispatch.agent, "start", side_effect=rejoin):
            self.exercise_repo_recovery(automatic=getattr(self, "multiple", False),
                                        multiple=getattr(self, "multiple", False))
        self.assertTrue(failed)

    def test_final_author_retries_with_cross_slice_refresh(self):
        self.failed_slice = "b"
        self.multiple = True
        self.test_failed_launch_uses_a_new_attempt()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceRepoPreintentTests(name) for name in (
        "test_failed_launch_uses_a_new_attempt", "test_final_author_retries_with_cross_slice_refresh"))

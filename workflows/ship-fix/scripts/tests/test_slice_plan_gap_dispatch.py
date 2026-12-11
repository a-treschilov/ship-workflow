"""Authors receive the actual unmet criteria and their approved contributions."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_dispatch.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_author_dispatch", path)
dispatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dispatch)


class SlicePlanGapAuthorDispatchTests(unittest.TestCase):
    def test_artifact_task_preserves_original_baselines_and_slice_scope(self):
        value = {"run_id": "r"}
        digest = "a" * 64
        identifier = "auto-slice-plan-gap-" + digest
        original_path = "/run/tasks/original.json"
        original = {"contract": "/run/contract.json", "repo": "api", "slice_id": "a",
                    "write_scope": ["src/a/**"], "baseline_dir": "/run/baselines",
                    "touched": "/run/touched.json", "evidence_dir": "/run/old-evidence"}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_sha.side_effect = lambda path, _value: digest if str(path) == "/run/checkpoint" else "original-sha"
        workflow.guarded_load.return_value = original
        workflow.history.return_value = [(1, Path("/run/slice"), {"implementation_task_path": original_path,
                              "artifact_hashes": {original_path: "original-sha"}})]
        auth = {"write_scopes": {"a": ["src/a/**"]}}
        result = dispatch.task_for("/run/contract.json", value, "api", "a", identifier,
                                   "/run/checkpoint", digest, auth, workflow=workflow)
        self.assertEqual("/run/baselines", result["baseline_dir"])
        self.assertEqual("/run/touched.json", result["touched"])
        self.assertEqual(["src/a/**"], result["write_scope"])
        self.assertEqual(digest, result["integration_checkpoint_sha256"])
        auth["write_scopes"]["a"] = ["**"]
        with self.assertRaisesRegex(ValueError, "authorized scope"):
            dispatch.task_for("/run/contract.json", value, "api", "a", identifier,
                              "/run/checkpoint", digest, auth, workflow=workflow)

    def test_prompt_binds_only_real_assigned_criteria_and_the_approved_scope(self):
        value = {"repo_paths": {"api": "/repo"}}
        checkpoint = {"mode": "repair", "slice_id": "a", "authorization_path": "/run/auth",
                      "authorization_sha256": "auth-sha", "start_manifest": "/run/start",
                      "start_manifest_sha256": "start-sha", "author_agent_id": "author-a"}
        auth = {"schedule_path": "/run/schedule", "schedule_sha256": "schedule-sha",
                "write_scopes": {"a": ["src/a/**"]}, "criterion_slices": {"c1": ["a"], "c2": ["b"]},
                "assessment_path": "/run/assessment", "assessment_sha256": "assessment-sha"}
        assessment = {"criteria": [{"criterion_id": "c1", "reason": "incomplete"},
                                   {"criterion_id": "c2", "reason": "unverified"}]}
        schedule = {"slices": [{"id": "a", "write_scope": ["src/a/**"],
                                "contributions": [{"criterion_id": "c1", "part": "first part"}]}]}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.checked_slice_schedule.return_value = (schedule, {"schedule_sha256": "schedule-sha"})
        prompt = dispatch.bound_prompt(value, "api", "a", "/run/task", "/run/checkpoint", "checkpoint-sha", checkpoint,
                                       auth, assessment, workflow=workflow)
        context = json.loads(prompt.splitlines()[1])
        self.assertEqual([{"criterion_id": "c1", "reason": "incomplete"}], context["criteria"])
        self.assertEqual(["src/a/**"], context["write_scope"])
        self.assertEqual("assessment-sha", context["assessment"]["sha256"])
        schedule["slices"][0]["write_scope"] = ["**"]
        with self.assertRaisesRegex(ValueError, "scope changed"):
            dispatch.bound_prompt(value, "api", "a", "/run/task", "/run/checkpoint", "checkpoint-sha", checkpoint,
                                  auth, assessment, workflow=workflow)

    def test_prompt_distinguishes_an_approved_addition_from_a_scheduled_contribution(self):
        added = {"id": "new", "repos": ["api"], "requirement": "New behavior", "verification": "Exercise it"}
        value = {"repo_paths": {"api": "/repo"}, "_fix_amendments": [{"criteria": [added]}]}
        checkpoint = {"mode": "repair", "slice_id": "a", "authorization_path": "/run/auth",
                      "authorization_sha256": "auth-sha", "start_manifest": "/run/start",
                      "start_manifest_sha256": "start-sha", "author_agent_id": "author-a"}
        auth = {"schedule_path": "/run/schedule", "schedule_sha256": "schedule-sha",
                "write_scopes": {"a": ["src/a/**"]}, "criterion_slices": {"new": ["a"]},
                "assessment_path": "/run/assessment", "assessment_sha256": "assessment-sha"}
        assessment = {"criteria": [{"criterion_id": "new", "reason": "incomplete"}]}
        schedule = {"slices": [{"id": "a", "write_scope": ["src/a/**"], "contributions": []}]}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.checked_slice_schedule.return_value = (schedule, {"schedule_sha256": "schedule-sha"})
        def prompt():
            return dispatch.bound_prompt(value, "api", "a", "/run/task", "/run/checkpoint", "checkpoint-sha",
                                         checkpoint, auth, assessment, workflow=workflow)
        context = json.loads(prompt().splitlines()[1])
        self.assertEqual([], context["contributions"])
        self.assertEqual([added], context["approved_additions_without_slice_contribution"])
        self.assertIn("only your authorized write scope", context["assignment_instruction"])
        value["_fix_amendments"] = []
        with self.assertRaisesRegex(ValueError, "contributions changed"):
            prompt()


if __name__ == "__main__":
    unittest.main()

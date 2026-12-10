"""Bind integration handoffs to the exact repo findings and original author."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_slice_repo_repair_checkpoint import SliceRepoRepairCheckpointTests, checkpoint, workflow


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_dispatch.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_dispatch", path)
dispatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dispatch)


class SliceRepoRepairDispatchTests(SliceRepoRepairCheckpointTests):
    def test_handoff_binds_exact_finding_author_scope_and_checkpoint(self):
        prepared = checkpoint.publish(self.contract, "api", "a", workflow=workflow,
                                      journal=workflow._load_internal("operation_journal"))
        auth = self.authorization["record"]
        review = workflow.guarded_load(auth["review_path"], self.c)
        prompt = dispatch.bound_prompt(self.c, "api", "a", prepared["path"], prepared["sha256"],
                                       prepared["record"], auth, review, workflow=workflow)
        data = json.loads(prompt.removeprefix("SHIP_SLICE_REPO_REVIEW="))
        self.assertEqual("author-a", data["author_agent_id"])
        self.assertEqual(["a.txt"], data["allowed_paths"])
        self.assertEqual(["api-1"], [finding["id"] for finding in data["findings"]])
        self.assertEqual({"path": prepared["path"], "sha256": prepared["sha256"]}, data["checkpoint"])
        self.assertEqual(auth["review_sha256"], data["review"]["sha256"])
        with self.assertRaisesRegex(ValueError, "finding is missing"):
            dispatch.bound_prompt(self.c, "api", "a", prepared["path"], prepared["sha256"],
                                  prepared["record"], auth, {"findings": []}, workflow=workflow)
        with self.assertRaisesRegex(ValueError, "another slice"):
            dispatch.bound_prompt(self.c, "api", "b", prepared["path"], prepared["sha256"],
                                  prepared["record"], auth, review, workflow=workflow)
        with self.assertRaisesRegex(ValueError, "Invalid repository review finding"):
            dispatch.bound_prompt(self.c, "api", "a", prepared["path"], prepared["sha256"],
                                  prepared["record"], auth, {"findings": review["findings"] * 2}, workflow=workflow)

    def test_author_operation_is_required_and_partial_edits_are_not_redispatched(self):
        journal = workflow._load_internal("operation_journal")
        with self.assertRaisesRegex(ValueError, "original author operation is missing"):
            dispatch.prepare(self.contract, "api", "a", "codex", workflow=workflow, journal=journal)
        (self.repo / "a.txt").write_text("unobserved partial edit\n")
        result = dispatch.prepare(self.contract, "api", "a", "codex", workflow=workflow, journal=journal)
        self.assertEqual("pending-edits", result["status"])
        self.assertNotIn("prompt_prefix", result)

    def test_prepared_dispatch_requires_observed_original_session(self):
        journal = workflow._load_internal("operation_journal")
        prepared = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        self.save("telemetry/original-end.json", {"status": "passed", "agent_id": "author-a"})
        history = workflow.history

        def original_history(directory, value=None):
            events = history(directory, value)
            if Path(directory) == self.run / "api/slices/a":
                first = events[0]
                return [(first[0], first[1], {**first[2], "implementation_phase_id": "original"}), *events[1:]]
            return events

        observed = {"status": "result", "agent": {"status": "completed", "session_id": "author-a"}}
        task = {"role": "implementer", "host": "codex", "role_sha256": "original-role"}
        with patch.object(dispatch.checkpoint, "publish", return_value=prepared), \
             patch.object(dispatch.authorization, "verify_historical", return_value=self.authorization["record"]), \
             patch.object(workflow, "history", side_effect=original_history), \
             patch.object(dispatch.agent, "load_task", return_value=task), \
             patch.object(dispatch.agent, "inspect", return_value=observed):
            result = dispatch.prepare(self.contract, "api", "a", "codex", workflow=workflow, journal=journal)
            self.assertEqual("author-a", result["session_id"])
            self.assertEqual("original-role", result["role_sha256"])
            self.assertIn("api-1", result["prompt_prefix"])
            observed["agent"]["session_id"] = "foreign-author"
            with self.assertRaisesRegex(ValueError, "original author result is unavailable"):
                dispatch.prepare(self.contract, "api", "a", "codex", workflow=workflow, journal=journal)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SliceRepoRepairDispatchTests) for name in (
        "test_handoff_binds_exact_finding_author_scope_and_checkpoint",
        "test_author_operation_is_required_and_partial_edits_are_not_redispatched",
        "test_prepared_dispatch_requires_observed_original_session"))

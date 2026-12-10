"""Scope retries require a completed handoff and a reconciliation report."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_retry.py"
spec = importlib.util.spec_from_file_location("ship_test_repo_scope_retry", path)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


class SliceRepoScopeRetryCategoryTests(unittest.TestCase):
    def test_completed_handoff_needs_reconciliation_and_assigned_paths(self):
        evidence, rounds = Path("/run/evidence"), Path("/run/round")
        answer = {"status": "done", "applied": str(rounds / "round-1-applied.json"),
                  "capsule": str(evidence / "draft.json")}
        observed = {"agent": {"status": "completed", "result": json.dumps(answer)}}
        with patch.object(retry, "failure", return_value=None):
            classify = lambda report: retry.failure_category(observed, "/run/operations", "phase", report,
                                                              evidence, rounds, 1)
            self.assertIsNone(classify(None))
            self.assertEqual("scope-reconciliation", classify({"path": "report"}))
            answer["capsule"] = "/outside/draft.json"
            observed["agent"]["result"] = json.dumps(answer)
            self.assertIsNone(classify({"path": "report"}))

    def test_technical_failure_keeps_its_own_category(self):
        with patch.object(retry, "failure", return_value="invalid-handoff"):
            self.assertEqual("technical", retry.failure_category({}, "/run/operations", "phase", None,
                                                                   Path("/run/evidence"), Path("/run/round"), 1))

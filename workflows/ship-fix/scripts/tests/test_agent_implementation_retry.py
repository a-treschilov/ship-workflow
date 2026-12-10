"""Distinguish technical author failures from reported substantive blockers."""

import importlib.util
import json
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_implementation_retry.py"
spec = importlib.util.spec_from_file_location("implementation_retry", MODULE)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


class ImplementationRetryTests(unittest.TestCase):
    def test_completed_handoff_paths_are_classified_without_opening_them(self):
        evidence = Path("/tmp/run/author/evidence")
        def result(matrix, capsule):
            return {"status": "result", "agent": {"status": "completed", "result": json.dumps(
                {"status": "done", "matrix": matrix, "capsule": capsule})}}
        valid = result(str(evidence / "matrix/matrix.json"), str(evidence / "draft.json"))
        self.assertIsNone(retry.technical_failure(valid, evidence=evidence))
        old = result("/tmp/outside.json", str(evidence / "draft.json"))
        self.assertIsNone(retry.failure_for_decision(old, evidence, {"failure": "scope-reconciliation"}))
        self.assertEqual("invalid-handoff-path", retry.failure_for_decision(old, evidence, None))
        for matrix, capsule in (("/tmp/outside.json", str(evidence / "draft.json")),
                                (str(evidence / "matrix/matrix.json"), str(evidence / "../outside.json")),
                                (str(evidence / "matrix/matrix.json"), str(evidence)),
                                (str(evidence / "matrix/bad\x00.json"), str(evidence / "draft.json")),
                                (str(evidence / "matrix/matrix.txt"), str(evidence / "draft.json"))):
            self.assertEqual("invalid-handoff-path", retry.technical_failure(result(matrix, capsule), evidence=evidence))

    def test_only_technical_failures_are_classified_for_retry(self):
        for status in ("process-failed", "invalid-result", "incomplete-result"):
            self.assertEqual(status, retry.technical_failure({"status": status}))
        self.assertEqual("invalid-handoff", retry.technical_failure(
            {"status": "result", "agent": {"status": "completed", "result": "not json"}}))
        self.assertEqual("author-interrupted", retry.technical_failure(
            {"status": "result", "agent": {"status": "completed", "result": json.dumps(
                {"status": "interrupted", "reason": "partial work"})}}))
        for body in ({"status": "blocked", "reason": "missing permission"},
                     {"status": "done", "matrix": "/tmp/matrix.json", "capsule": "/tmp/capsule.json"}):
            with self.subTest(body=body):
                self.assertIsNone(retry.technical_failure(
                    {"status": "result", "agent": {"status": "completed", "result": json.dumps(body)}}))

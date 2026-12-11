"""Checker amendment inputs retain scope, seals and historical timing."""

import importlib.util
from datetime import datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[2] / "lib/agent_assessment_amendments.py"
spec = importlib.util.spec_from_file_location("assessment_amendments_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
response_spec = importlib.util.spec_from_file_location("assessment_result_test", path.with_name("agent_assessment_result.py"))
response = importlib.util.module_from_spec(response_spec)
response_spec.loader.exec_module(response)


class AssessmentAmendmentTests(unittest.TestCase):
    def setUp(self):
        self.workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        self.workflow.require.side_effect = require
        self.workflow.timestamp.side_effect = datetime.fromisoformat
        self.workflow.guarded_sha.side_effect = lambda path, value: {"/a": "hash-a", "/b": "hash-b", "/new-static": "hash-static"}[str(path)]
        self.value = {"_fix_amendments": [
            {"path": "/a", "sha256": "hash-a", "at": "2026-01-01T00:00:00+00:00",
             "criteria": [{"id": "a", "repos": ["api"], "mandatory": True}]},
            {"path": "/b", "sha256": "hash-b", "at": "2026-01-03T00:00:00+00:00",
             "criteria": [{"id": "b", "repos": ["api"], "mandatory": True},
                          {"id": "optional", "repos": ["api"], "mandatory": False},
                          {"id": "other", "repos": ["web"], "mandatory": True}]}]}

    def test_selects_sealed_applicable_amendments(self):
        self.assertEqual([{"path": "/a", "sha256": "hash-a", "criterion_ids": ["a"]},
                          {"path": "/b", "sha256": "hash-b", "criterion_ids": ["b"]}],
                         module.effective(self.value, "api", workflow=self.workflow))

    def test_historical_checker_does_not_acquire_later_amendments(self):
        records = module.effective(self.value, "api", workflow=self.workflow,
                                   at="2026-01-02T00:00:00+00:00")
        self.assertEqual(["a"], [record["criterion_ids"][0] for record in records])
        self.assertEqual([], module.effective(self.value, "web", workflow=self.workflow,
                                              at="2026-01-02T00:00:00+00:00"))

    def test_changed_amendment_is_rejected(self):
        self.value["_fix_amendments"][0]["sha256"] = "forged"
        with self.assertRaisesRegex(ValueError, "Fix amendment changed"):
            module.effective(self.value, "api", workflow=self.workflow)

    def test_returned_static_and_prior_sealed_evidence_have_distinct_bindings(self):
        self.workflow.absolute_file.side_effect = lambda path, value: Path(path)
        assessment = {"criteria": [{"evidence_paths": ["/a", "/new-static"]}]}
        start = {"fix_checker_evidence_hashes": {"/a": "hash-a"}}
        module.verify_evidence_handoff(assessment, start, ["/new-static"], self.value, workflow=self.workflow)
        start["fix_checker_evidence_hashes"]["/a"] = "forged"
        with self.assertRaisesRegex(ValueError, "did not inspect"):
            module.verify_evidence_handoff(assessment, start, ["/new-static"], self.value, workflow=self.workflow)
        start["fix_checker_evidence_hashes"]["/a"] = "hash-a"
        with self.assertRaisesRegex(ValueError, "did not inspect"):
            module.verify_evidence_handoff(assessment, start, [], self.value, workflow=self.workflow)

    def test_checker_cannot_substitute_amendment_or_phase(self):
        value = {"_contract_path": "/run/contract.json", "run_id": "r"}
        payload = {"criteria": []}
        amendments = [{"sha256": "hash-a"}]
        result = response.normalize(payload, value, "api", "checker-1", amendments=amendments)
        self.assertEqual(["hash-a"], result["fix_requirement_amendment_sha256s"])
        self.assertEqual("checker-1", result["checker_phase_id"])
        for field, forged in (("checker_phase_id", "checker-2"),
                              ("fix_requirement_amendment_sha256s", ["forged"])):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "binding differs"):
                response.normalize({**payload, field: forged}, value, "api", "checker-1", amendments=amendments)

    def test_evidence_candidates_come_from_recorded_gates_and_matrix(self):
        self.workflow.absolute_file.side_effect = lambda path, value: Path(path)
        self.workflow.guarded_load.return_value = {"criteria": [{"evidence_paths": ["/b", "/a"]}]}
        previous = {"gate_evidence_paths": ["/a"], "pre_review_evidence_paths": ["/b"], "matrix_path": "/matrix"}
        self.assertEqual(["/a", "/b"], module.evidence_candidates(self.value, previous, workflow=self.workflow))
        self.workflow.guarded_load.return_value = {"criteria": [{"evidence_paths": "bad"}]}
        with self.assertRaisesRegex(ValueError, "matrix row"):
            module.evidence_candidates(self.value, previous, workflow=self.workflow)


if __name__ == "__main__":
    unittest.main()

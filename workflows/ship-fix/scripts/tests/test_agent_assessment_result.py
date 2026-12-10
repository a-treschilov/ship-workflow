"""Checker response identity and strict JSON handling."""

import importlib.util
import json
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_assessment_result.py"
spec = importlib.util.spec_from_file_location("assessment_result", MODULE)
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)


class AssessmentResultTests(unittest.TestCase):
    def test_normalizes_only_identified_assessment(self):
        value = {"run_id": "run-1"}
        raw = {"criteria": [{"criterion_id": "ac-1", "implementation": "met", "evidence_paths": []}], "requirements_match": True}
        decoded = result.decode("```json\n" + json.dumps(raw) + "\n```")
        bound = result.normalize(decoded, value, "api", "checker-1")
        self.assertEqual((2, "run-1", "api", "checker", "checker-1"),
                         tuple(bound[key] for key in ("schema_version", "run_id", "repo", "producer", "agent_checker_phase_id")))
        self.assertNotIn("agent_checker_phase_id", raw)

    def test_rejects_ambiguous_or_self_bound_responses(self):
        for text in ('{"criteria": []} {"criteria": []}', '{"criteria": [], "agent_checker_phase_id": "fake"}',
                     '{"status": "done"}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                result.decode(text)
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            result.normalize({"criteria": [], "producer": "implementer"}, {"run_id": "r"}, "api", "p")

    def test_explicit_blocker_is_not_an_invalid_response(self):
        self.assertEqual("missing proof", result.decode('{"status":"blocked","reason":"missing proof"}')["reason"])
        self.assertEqual("failed", result.decode('{"status":"failed","reason":"requirement unmet"}')["status"])
        nested = {"assessment": {"status": "blocked", "reason": "missing proof", "criteria": []}, "static_evidence": []}
        self.assertEqual("blocked", result.decode(json.dumps(nested))["status"])
        with self.assertRaises(ValueError):
            result.normalize(nested, {"run_id": "r"}, "api", "p")
        with self.assertRaises(ValueError):
            result.decode('{"status":"blocked","reason":""}')

    def test_static_observation_must_be_referenced_by_its_own_criterion(self):
        value = {"run_id": "r", "_contract_path": "/tmp/run/contract.json"}
        observation = {"id": "obs", "criterion_id": "one", "assertion": "checked", "sites": ["a.py"],
                       "environment": "fixture", "data_scope": "synthetic"}
        envelope = {"assessment": {"criteria": [{"criterion_id": "other", "evidence_paths": ["evidence:obs"]}]},
                    "static_evidence": [observation]}
        with self.assertRaisesRegex(ValueError, "does not match"):
            result.normalize(result.decode(json.dumps(envelope)), value, "api", "phase-1")
        envelope["assessment"]["criteria"][0]["evidence_paths"] = []
        with self.assertRaisesRegex(ValueError, "references differ"):
            result.normalize(result.decode(json.dumps(envelope)), value, "api", "phase-1")

    def test_checker_deliverable_binding_is_caller_owned_and_attached_to_evidence(self):
        value = {"run_id": "r", "workflow": "ship", "_contract_path": "/tmp/run/contract.json"}
        delivery = {"path": "/tmp/run/deliverables/manifest.json", "sha256": "a" * 64}
        observation = {"id": "obs", "criterion_id": "one", "assertion": "checked", "sites": ["a.py"],
                       "environment": "fixture", "data_scope": "synthetic"}
        envelope = {"assessment": {"criteria": [{"criterion_id": "one", "evidence_paths": ["evidence:obs"]}]},
                    "static_evidence": [observation]}
        normalized = result.normalize(envelope, value, "api", "phase-1", delivery=delivery)
        self.assertEqual(delivery, normalized["deliverable_binding"])
        evidence = result.evidence_record(observation, "/tmp/run/source.json", "/tmp/run/out", value, delivery=delivery)
        self.assertEqual(delivery, evidence["deliverable_binding"])
        self.assertIn(delivery["path"], evidence["artifact_paths"])
        envelope["assessment"]["deliverable_binding"] = {**delivery, "sha256": "b" * 64}
        with self.assertRaisesRegex(ValueError, "differs from the selected snapshot"):
            result.normalize(envelope, value, "api", "phase-1", delivery=delivery)

    def test_gap_classification_requires_complete_consistent_criteria(self):
        row = {"criterion_id": "one", "implementation": "met", "verification": "unverified",
               "reason": "missing test", "evidence_paths": []}
        assessment = {"requirements_match": True, "criteria": [row]}
        self.assertEqual(["one"], result.gaps(assessment, {"one"}))
        for rows in ([], [row, row], [{**row, "criterion_id": "foreign"}], [{**row, "reason": ""}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                result.gaps({"requirements_match": True, "criteria": rows}, {"one"})
        with self.assertRaises(ValueError):
            result.gaps({"requirements_match": False, "criteria": [row]}, {"one"})

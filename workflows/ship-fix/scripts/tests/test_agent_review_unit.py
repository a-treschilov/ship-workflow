"""Review response decisions with no lifecycle setup."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


def load(name):
    path = Path(__file__).resolve().parents[2] / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("review_unit_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("agent_review")
autonomous_review = load("autonomous_review")


class AgentReviewUnitTests(unittest.TestCase):
    def setUp(self):
        self.run = Path("/run")

    def test_blocker_diagnostic_rejects_malformed_response_without_losing_the_phase(self):
        end = {"status": "blocked"}
        for reply in ('{"status": [], "reason": "bad"}', 'not JSON', '{"status":"done","reason":"bad"}'):
            observation = {"status": "result", "agent": {"status": "completed", "result": reply}}
            with self.subTest(reply=reply), patch.object(autonomous_review.phase.agent_operation, "inspect", return_value=observation):
                outcome = autonomous_review.blocked_result(self.run / "operations", "review-id", end)
                self.assertEqual("Reviewer did not complete; inspect the recorded phase evidence", outcome["reason"])
                self.assertIs(observation, outcome["observation"])
        observation = {"status": "result", "agent": {"status": "completed", "result": '```json\n{"status":"blocked","reason":"Missing context"}\n```'}}
        with patch.object(autonomous_review.phase.agent_operation, "inspect", return_value=observation):
            self.assertEqual("Missing context", autonomous_review.blocked_result(self.run / "operations", "review-id", end)["reason"])

    def test_malformed_finding_identity_is_reported_as_invalid(self):
        bindings = {"schema_version": 2, "run_id": "run-1", "repo": "api", "round": 1,
                    "source_fingerprint": "observed"}
        envelope = {"review": {"dispositions": [{"id": [], "evidence_paths": []}]}, "static_evidence": []}
        with self.assertRaisesRegex(ValueError, "finding ID"):
            review.response.normalize(envelope, self.run, "review-agent-1", bindings)
        envelope = {"review": {"dispositions": [{"id": "api-1", "evidence_paths": ["evidence:item"]}]},
                    "static_evidence": [{"id": "item", "finding_id": [], "assertion": "observed",
                                         "sites": ["source.txt"], "environment": "inspection", "data_scope": "source"}]}
        with self.assertRaisesRegex(ValueError, "static observation"):
            review.response.normalize(envelope, self.run, "review-agent-1", bindings)

    def test_returned_review_accepts_unambiguous_json_without_empty_evidence_field(self):
        body = {"coverage": {"read": [], "skipped": [], "mandatory_passes": []}, "findings": [], "dispositions": []}
        for raw in (json.dumps(body), json.dumps({"review": body}),
                    "Review follows:\n```json\n" + json.dumps({"review": body}) + "\n```"):
            self.assertEqual({"review": body, "static_evidence": []}, review.response.decode(raw))
        duplicate = "First: " + json.dumps({"review": body}) + " Second: " + json.dumps({"review": body})
        with self.assertRaisesRegex(ValueError, "one JSON review envelope"):
            review.response.decode(duplicate)

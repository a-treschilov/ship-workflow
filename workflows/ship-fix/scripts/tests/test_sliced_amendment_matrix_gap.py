"""An approved new criterion must remain visible before it has a slice owner."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from lifecycle_context import workflow


path = Path(__file__).resolve().parents[2] / "lib" / "slice_integration_matrix.py"
spec = importlib.util.spec_from_file_location("sliced_amendment_matrix", path)
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)
integration_spec = importlib.util.spec_from_file_location("sliced_amendment_integration",
                                                           path.with_name("autonomous_slice_integration.py"))
integration = importlib.util.module_from_spec(integration_spec)
integration_spec.loader.exec_module(integration)


class SlicedAmendmentMatrixGapTests(unittest.TestCase):
    def test_new_approved_criterion_is_visible_and_unverified(self):
        old = {"id": "old", "mandatory": True, "repos": ["api"]}
        new = {"id": "new", "mandatory": True, "repos": ["api"]}
        value = {"run_id": "run", "criteria": [old, new],
                 "_fix_amendments": [{"sha256": "approved-amendment", "criteria": [new]}]}
        schedule = {"slices": [{"id": "a", "contributions": [{"criterion_id": "old", "part": "work"}]}]}
        accepted = {"a": {"run_id": "run", "repo": "api", "rows": [
            {"criterion_id": "old", "part": "work", "assertion": "old assertion"}]}}
        result = matrix.build(value, "api", schedule, accepted)
        row = next(row for row in result["criteria"] if row["criterion_id"] == "new")
        self.assertEqual("unverified", row["status"])
        self.assertEqual([], row["evidence_paths"])
        self.assertEqual("Requirement added after the approved slice schedule", row["implementation"])
        value["_fix_amendments"] = []
        with self.assertRaisesRegex(ValueError, "No accepted slice contributes to criterion: new"):
            matrix.build(value, "api", schedule, accepted)

    def test_historical_integration_uses_only_amendments_already_registered(self):
        base = {"id": "old", "mandatory": True, "repos": ["api"]}
        first = {"id": "first", "mandatory": True, "repos": ["api"]}
        later = {"id": "later", "mandatory": True, "repos": ["api"]}
        records = [{"at": "2026-01-01T00:00:01Z", "criteria": [first]},
                   {"at": "2026-01-01T00:00:03Z", "criteria": [later]}]
        value = {"workflow": "fix", "criteria": [base], "slice_schedules": {"api": {"path": "/run/schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        event = {"status": "implemented", "at": "2026-01-01T00:00:02Z", "artifact_hashes": {}}
        with patch.object(workflow, "fix_amendment_records", return_value=records), \
             patch.object(workflow, "slice_integration_proof", return_value=[]) as proof:
            workflow.audit_agent_implementation("/run/contract.json", value, "api", [(1, Path("/run/state"), event)], 0)
        historical = proof.call_args.args[1]
        self.assertEqual([base, first], historical["criteria"])
        self.assertEqual(records[:1], historical["_fix_amendments"])
        self.assertEqual([base], value["criteria"])

    def test_integration_artifacts_are_separated_by_approved_amendment_chain(self):
        gate = "gate-hash"
        self.assertEqual(gate, integration.integration_key({}, gate, state=workflow.state))
        first = {"_fix_amendments": [{"sha256": "first"}]}
        second = {"_fix_amendments": [{"sha256": "first"}, {"sha256": "second"}]}
        self.assertNotEqual(gate, integration.integration_key(first, gate, state=workflow.state))
        self.assertNotEqual(integration.integration_key(first, gate, state=workflow.state),
                            integration.integration_key(second, gate, state=workflow.state))
        self.assertEqual(integration.integration_key(first, gate, state=workflow.state),
                         integration.integration_key(first, gate, state=workflow.state))


if __name__ == "__main__":
    unittest.main()

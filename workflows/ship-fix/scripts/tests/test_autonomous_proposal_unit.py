"""Compare related-run contracts without preparing a lifecycle project."""

import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib/autonomous_prepare.py"
spec = importlib.util.spec_from_file_location("autonomous_prepare_unit", path)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class AutonomousProposalUnitTests(unittest.TestCase):
    def test_prepare_requires_authorization_before_reading_any_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            run = root / "plans/.ship-runs/run-1"
            policy = {"read_excludes": {}, "inherited_read_policy": None}
            repos = [{"id": "app", "path": str(root / "app")}]
            with patch.object(prepare.state, "capture_bytes", side_effect=AssertionError("unexpected read")) as capture:
                with self.assertRaisesRegex(ValueError, "explicit autonomy authorization"):
                    prepare.prepare(root, run, "ship", "Implement approved plan", "", "2026-01-01T00:00:00Z",
                                    repos, policy, root / "proposal.json", plan_path=str(root / "plan.md"))
                capture.assert_not_called()
            self.assertFalse(run.exists())

    def test_related_handoff_run_cannot_drop_new_proof_policies(self):
        current = {"repo_handoffs": [{"producer": "a", "consumer": "b"}],
                   "telemetry_policy": {"agent_handoff_binding_required": True,
                                        "local_input_binding_required": True,
                                        "agent_deliverable_binding_required": True}}
        old = copy.deepcopy(current)
        old["telemetry_policy"] = {}
        self.assertNotEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))
        current.pop("repo_handoffs")
        old.pop("repo_handoffs")
        self.assertEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))

    def test_related_run_ignores_cross_checker_policy_only_without_cross_criteria(self):
        current = {"criteria": [{"id": "local", "repos": ["a"]}],
                   "telemetry_policy": {"cross_repo_checker_binding_required": True}}
        old = copy.deepcopy(current)
        old["telemetry_policy"] = {}
        self.assertEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))
        current["criteria"].append({"id": "shared", "repos": ["a", "b"], "assessment_repo": "b"})
        old["criteria"] = copy.deepcopy(current["criteria"])
        self.assertNotEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))

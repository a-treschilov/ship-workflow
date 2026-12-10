"""The autonomous coordinator reserves and rejoins the selected slice author."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from test_slice_recovery import SliceRecoveryTests, workflow


path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_repo_repair.py"
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_repo_repair", path)
auto = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auto)


class AutonomousSliceRepoRepairTests(SliceRecoveryTests):
    def test_selects_original_owner_and_rejoins_its_reserved_work(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        # This fixture predates bound operations; the selected operation itself is stubbed,
        # while ownership, authorization, checkpoint and budget use real lifecycle artifacts.
        original_contract = workflow.contract

        def contract(path):
            value = original_contract(path)
            return {**value, "telemetry_policy": {**value.get("telemetry_policy", {}),
                                                   "agent_slice_implementation_required": True}}

        def dispatched(project, contract_path, repo, slice_id, host, executable, **kwargs):
            self.assertEqual("a", slice_id)
            self.assertIsNotNone(auto.reservation.pending(contract_path, repo, workflow=workflow))
            return {"status": "running", "phase_id": "observed-author-operation"}

        proxy = SimpleNamespace(**vars(auto.workflow))
        proxy.contract = contract
        with patch.object(auto, "workflow", proxy), \
             patch.object(auto.dispatch, "advance", side_effect=dispatched):
            # Nested workflow modules use the unmodified fixture contract.
            first = auto.advance(self.root, self.contract, "api", "codex", "/bin/true", verify_models=False)
            self.assertEqual(("running", "a"), (first["status"], first["slice_id"]))
            self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
            reserved = auto.reservation.pending(self.contract, "api", workflow=workflow)
            (self.repo / "a.txt").write_text("partial author work\n")
            second = auto.advance(self.root, self.contract, "api", "codex", "/bin/true", verify_models=False)
            self.assertEqual(first, second)
            self.assertEqual(reserved, auto.reservation.pending(self.contract, "api", workflow=workflow))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AutonomousSliceRepoRepairTests(
        "test_selects_original_owner_and_rejoins_its_reserved_work")])

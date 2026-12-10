"""Bind integration phase boundaries before an author may edit source."""

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_slice_repo_repair_checkpoint import SliceRepoRepairCheckpointTests, checkpoint, workflow


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_phase.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_phase", path)
phase = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase)


class SliceRepoRepairPhaseTests(SliceRepoRepairCheckpointTests):
    def boundary(self):
        phase.reservation.reserve(self.contract, "api", workflow=workflow, journal=workflow._load_internal("operation_journal"))
        prepared = checkpoint.publish(self.contract, "api", "a", workflow=workflow,
                                      journal=workflow._load_internal("operation_journal"))
        saved = prepared["record"]
        previous = workflow.guarded_load(saved["previous_state_path"], self.c)
        return {"repo": "api", "slice_id": "a", "phase": "review-fix", "action": "integration-fix",
                "phase_id": "auto-slice-repo-repair-" + prepared["sha256"], "agent_id": "author-a",
                "integration_checkpoint_path": prepared["path"], "integration_checkpoint_sha256": prepared["sha256"],
                "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                "round": previous["latest_review_round"], "at": datetime.now(timezone.utc).isoformat()}

    def validate(self, record, **kwargs):
        original = workflow.contract
        first = True

        def contract(path):
            nonlocal first
            value = original(path)
            if first:
                first = False
                return {**value, "telemetry_policy": {**value.get("telemetry_policy", {}),
                                                      "agent_slice_implementation_required": True}}
            return value

        with patch.object(workflow, "contract", side_effect=contract):
            return phase.validate(self.contract, record, workflow=workflow, **kwargs)

    def test_binds_author_state_and_checkpoint(self):
        boundary = self.boundary()
        observed = self.validate(boundary)
        self.assertEqual("author-a", observed["author_agent_id"])
        self.assertEqual(boundary["integration_checkpoint_sha256"], observed["sha256"])
        for field, altered in (("agent_id", "wrong"), ("previous_state_sha256", "0" * 64),
                               ("phase_id", "another"), ("round", -1)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.validate({**boundary, field: altered})
        marker = Path(observed["reservation_path"])
        data = json.loads(marker.read_text())
        marker.write_text(json.dumps({**data, "remaining_before": data["remaining_before"] + 1}))
        with self.assertRaises(ValueError):
            self.validate(boundary)

    def test_start_rejects_source_drift_and_end_preserves_sibling(self):
        boundary = self.boundary()
        (self.repo / "a.txt").write_text("partial\n")
        with self.assertRaises(ValueError):
            self.validate(boundary)
        self.assertEqual("author-a", self.validate(boundary, pending_edits=True)["author_agent_id"])
        (self.repo / "b.txt").write_text("unrelated\n")
        with self.assertRaisesRegex(ValueError, "outside its authorized paths"):
            self.validate(boundary, pending_edits=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SliceRepoRepairPhaseTests) for name in (
        "test_binds_author_state_and_checkpoint", "test_start_rejects_source_drift_and_end_preserves_sibling"))

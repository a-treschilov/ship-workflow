"""Checkpoint preparation never silently adopts source or reorders repair work."""

import importlib.util
import json
from pathlib import Path
import unittest

from test_slice_recovery import SliceRecoveryTests, workflow
from test_slice_repo_repair_authorization import authorization


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_checkpoint.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_checkpoint", path)
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


class SliceRepoRepairCheckpointTests(SliceRecoveryTests):
    def setUp(self):
        super().setUp()
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        self.authorization = authorization.publish(self.contract, "api", workflow=workflow,
                                                   journal=workflow._load_internal("operation_journal"))

    def checkpoint_for(self, identifier):
        source = self.repo_capture()
        return checkpoint.derive(self.contract, "api", self.authorization["path"], self.authorization["sha256"],
                                 identifier, source, workflow=workflow)

    def test_derives_original_author_and_accepted_sibling(self):
        result = self.checkpoint_for("a")
        self.assertEqual("repair", result["mode"])
        self.assertEqual("author-a", result["author_agent_id"])
        self.assertEqual(self.reference(self.slice_latest("b")[0]), result["slice_states"]["b"])
        self.assertEqual(self.c["autonomy"]["user_authorization"], result["user_authorization"])

    def test_rejects_reordering_or_source_drift(self):
        with self.assertRaisesRegex(ValueError, "Earlier integration slice"):
            self.checkpoint_for("b")
        (self.repo / "a.txt").write_text("unreviewed drift\n")
        with self.assertRaisesRegex(ValueError, "Integration source changed"):
            self.checkpoint_for("a")

    def test_publishes_once_and_detects_replacement(self):
        journal = workflow._load_internal("operation_journal")
        first = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        self.assertEqual("ready", first["status"])
        self.assertEqual(first, checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal))
        path = Path(first["path"])
        record = json.loads(path.read_text())
        record["author_agent_id"] = "different-author"
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "Integration checkpoint changed"):
            checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)

    def test_reentry_preserves_checkpoint_during_partial_target_edit(self):
        journal = workflow._load_internal("operation_journal")
        first = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        (self.repo / "a.txt").write_text("partial author work\n")
        pending = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        self.assertEqual({**first, "status": "pending-edits"}, pending)
        (self.repo / "b.txt").write_text("unrelated work\n")
        with self.assertRaisesRegex(ValueError, "outside its authorized paths"):
            checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)

    def test_prepared_checkpoint_does_not_bypass_operation_proof(self):
        journal = workflow._load_internal("operation_journal")
        prepared = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        (self.repo / "a.txt").write_text("unobserved edit\n")
        with self.assertRaisesRegex(ValueError, "Invalid slice repo repair phase"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix",
                            integration_path=prepared["path"], source_manifest=self.repo_capture())

    def test_dependency_changes_cannot_be_adopted_as_slice_repair(self):
        journal = workflow._load_internal("operation_journal")
        checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)
        self.dependency.write_text("changed dependency\n")
        with self.assertRaisesRegex(ValueError, "outside its authorized paths"):
            checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=journal)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SliceRepoRepairCheckpointTests) for name in (
        "test_derives_original_author_and_accepted_sibling", "test_rejects_reordering_or_source_drift",
        "test_publishes_once_and_detects_replacement", "test_reentry_preserves_checkpoint_during_partial_target_edit",
        "test_prepared_checkpoint_does_not_bypass_operation_proof", "test_dependency_changes_cannot_be_adopted_as_slice_repair"))

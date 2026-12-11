"""Exercise immutable preparation of a fully reviewed plan for archival."""

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lifecycle_context import workflow


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_preparation.py"
spec = importlib.util.spec_from_file_location("test_archive_preparation", MODULE)
preparation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preparation)
spec = importlib.util.spec_from_file_location("test_archive_preparation_journal", MODULE.with_name("operation_journal.py"))
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)


class ArchivePreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        self.run = self.project / "plans/.ship-runs/run-1"
        (self.run / "archive").mkdir(parents=True)
        self.source = self.project / "plans/team/plan.md"
        self.source.parent.mkdir()
        self.plan = "# Approved plan\nImplement the feature. [design](../design.md) [self](plan.md#part)\n"
        self.source.write_text(self.plan)
        self.snapshot = self.run / "approved-plan.md"
        self.snapshot.write_text(self.plan)
        self.certificate = self.run / "completion.json"
        self.certificate.write_text('{"status":"completed"}')
        self.plan_hash = hashlib.sha256(self.plan.encode()).hexdigest()
        self.cert_hash = hashlib.sha256(self.certificate.read_bytes()).hexdigest()
        self.value = {"run_id": "run-1", "workflow": "ship", "repo_paths": {}, "read_excludes": {},
                      "plan_path": str(self.source), "approved_snapshot": str(self.snapshot), "plan_sha256": self.plan_hash}
        self.contract = self.run / "contract.json"
        self.contract.write_text(json.dumps(self.value))
        sha = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        report = {"schema_version": 1, "plan_sha256": self.plan_hash, "certificate_sha256": self.cert_hash,
                  "whole_plan_inspected": True, "requirements": [{"excerpt": "Implement the feature.",
                  "status": "verified", "criterion_ids": ["ac-1"], "reason": "Accepted."}]}
        self.record = {"run_id": "run-1", "report": report, "verified_criteria": ["ac-1"],
                       "result": {"status": "ready", "pending_requirements": []},
                       "artifact_hashes": {str(self.contract): sha(self.contract), str(self.certificate): self.cert_hash,
                                           str(self.snapshot): self.plan_hash}}
        self.report = self.run / "archive/auto-archive-check-fixture.json"
        self.report.write_text(json.dumps(self.record))
        self.destination = self.project / "plans/done/team/plan.md"

    def stage(self):
        return preparation.stage(self.project, self.contract, self.value, self.cert_hash, frozenset({"ac-1"}),
                                 self.plan, self.report, self.record, workflow=workflow, journal=journal)

    def test_prepares_replayable_candidate_without_moving_source(self):
        result = self.stage()
        self.assertEqual(str(self.destination), result["destination_path"])
        self.assertEqual(self.plan, self.source.read_text())
        self.assertFalse(self.destination.exists())
        self.assertIn("[design](../../design.md)", Path(result["preview_path"]).read_text())
        self.assertIn("[self](plan.md#part)", Path(result["preview_path"]).read_text())
        self.assertEqual(result, self.stage())
        Path(result["preparation_path"]).unlink()
        self.assertEqual(result, self.stage())

    def test_refuses_conflicts_or_changed_inputs(self):
        self.destination.parent.mkdir(parents=True)
        self.destination.write_text("existing")
        with self.assertRaisesRegex(ValueError, "destination already exists"):
            self.stage()
        self.destination.unlink()
        result = self.stage()
        Path(result["preview_path"]).write_text("tampered")
        with self.assertRaisesRegex(ValueError, "preview differs"):
            self.stage()
        self.source.write_text("changed")
        with self.assertRaisesRegex(ValueError, "input changed"):
            self.stage()

    def test_refuses_replaced_whole_plan_review(self):
        altered = {**self.record, "verified_criteria": ["different"]}
        self.report.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "completed whole-plan review"):
            self.stage()

    def test_refuses_a_plan_with_pending_requirements(self):
        self.record["result"] = {"status": "pending", "pending_requirements": ["Implement the feature."]}
        self.record["report"]["requirements"][0].update(status="pending", criterion_ids=[])
        self.report.write_text(json.dumps(self.record))
        with self.assertRaisesRegex(ValueError, "completed whole-plan review"):
            self.stage()
        self.assertFalse((self.run / "archive/plan-preview.md").exists())
        self.assertTrue(self.source.exists())

    def test_changed_rendering_preserves_prior_preparation(self):
        first = self.stage()
        original_preview = Path(first["preview_path"]).read_bytes()
        original_intent = Path(first["preparation_path"]).read_bytes()
        render = preparation.links.rebase
        with patch.object(preparation.links, "rebase", side_effect=lambda *args: render(*args) + "\n"):
            second = self.stage()
        self.assertNotEqual(first["preparation_path"], second["preparation_path"])
        self.assertNotEqual(first["preview_path"], second["preview_path"])
        self.assertEqual(original_preview, Path(first["preview_path"]).read_bytes())
        self.assertEqual(original_intent, Path(first["preparation_path"]).read_bytes())


if __name__ == "__main__":
    unittest.main()

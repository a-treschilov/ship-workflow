"""Validate whole-plan coverage without treating a scoped certificate as exhaustive."""

import importlib.util
import hashlib
import json
import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_coverage.py"
spec = importlib.util.spec_from_file_location("test_archive_coverage", MODULE)
coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage)
spec = importlib.util.spec_from_file_location("test_archive_review", MODULE.with_name("autonomous_archive_review.py"))
archive_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_review)


class ArchiveCoverageTests(unittest.TestCase):




    def test_selected_scope_marker_binds_the_original_request_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            contract = root / "contract.json"
            contract.write_text(json.dumps({"repo_paths": {}, "read_excludes": {}}))
            run = root / "run.json"
            run.write_text(json.dumps({"run_id": "run", "workflow": "ship", "description": "Implement item one"}))
            value = {"run_id": "run"}
            first = archive_review.scope_marker(contract, value)
            run.write_text(json.dumps({"run_id": "run", "workflow": "ship", "description": "Implement whole plan"}))
            self.assertNotEqual(first, archive_review.scope_marker(contract, value))

    def test_changed_coverage_record_does_not_replace_an_earlier_one(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "archive").mkdir()
            identifier = "auto-archive-check-" + "a" * 64
            old = root / "archive" / (identifier + ".json")
            old.write_text("original immutable record")
            first = archive_review.coverage_path(root / "contract.json", identifier, {"version": 1})
            second = archive_review.coverage_path(root / "contract.json", identifier, {"version": 2})
            self.assertNotEqual(first, second)
            self.assertNotEqual(old, first)
            self.assertEqual("original immutable record", old.read_text())

    def test_waiting_for_archive_review_lock_obeys_original_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "operations").mkdir()
            lock = os.open(root / "operations/archive-review-step.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with patch.object(archive_review.runtime, "guard"), \
                     patch.object(archive_review.journal, "autonomous_deadline",
                                  return_value=datetime.now(timezone.utc) - timedelta(seconds=1)):
                    result = archive_review.advance(root, root / "contract.json", "codex", "/tmp/codex",
                                                    verify_completion=lambda *_: None)
                self.assertEqual("blocked", result["status"])
                self.assertIn("deadline", result["reason"])
            finally:
                os.close(lock)




    def test_certified_criteria_require_current_sealed_assessments_for_each_repo(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            contract = root / "contract.json"
            contract.write_text("contract")
            sha = lambda path, _value: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            value = {"run_id": root.name, "workflow": "ship", "repos": ["api", "web"]}
            records, assessments, seals, repos = {}, {}, {str(contract): sha(contract, value)}, {}
            for repo in value["repos"]:
                directory = root / repo
                directory.mkdir()
                assessment = directory / "assessment.json"
                assessment.write_text(json.dumps({"criteria": [{"criterion_id": "shared", "implementation": "met",
                    "verification": "verified", "evidence_paths": ["proof"]}]}))
                state = directory / "state-1.json"
                state.write_text("state " + repo)
                latest = {"status": "verified", "source_manifest": "source", "initial_manifest": "initial",
                          "scope": [], "source_scope": [], "assessment_path": str(assessment),
                          "artifact_hashes": {str(assessment): sha(assessment, value)}}
                records[repo] = [(1, state, latest)]
                assessments[repo] = assessment
                seals.update({str(state): sha(state, value), str(assessment): sha(assessment, value)})
                repos[repo] = {"state_path": str(state), "source_fingerprint": "current"}
            certificate = {"schema_version": 2, "status": "completed", "run_id": root.name, "workflow": "ship",
                           "repos": repos, "artifact_hashes": seals}
            workflow = Mock()
            workflow.require.side_effect = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
            workflow.guarded_sha.side_effect = sha
            workflow.criteria_for.return_value = [{"id": "shared"}]
            workflow.history.side_effect = lambda directory, _: records[directory.name]
            workflow.validate_history.side_effect = lambda _contract, repo: {"state_sha256": sha(records[repo][-1][1], value)}
            workflow.fresh.return_value = {"fingerprint": "current"}
            workflow.deliverable_binding.return_value = (None, [])
            workflow.assessment.side_effect = lambda _value, _repo, path, *_args, **_kwargs: [path]
            workflow.absolute_file.side_effect = lambda path, _value: Path(path)
            workflow.guarded_load.side_effect = lambda path, _value: json.loads(Path(path).read_text())
            self.assertEqual(frozenset({"shared"}), coverage.certified_criteria(contract, value, certificate, workflow=workflow))
            seals.pop(str(assessments["web"]))
            with self.assertRaisesRegex(ValueError, "does not bind repository history"):
                coverage.certified_criteria(contract, value, certificate, workflow=workflow)


if __name__ == "__main__":
    unittest.main()

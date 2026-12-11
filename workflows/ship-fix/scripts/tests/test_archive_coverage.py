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
    def setUp(self):
        self.plan = "First requirement: add a feature.\nSecond requirement: migrate data.\n"
        self.plan_hash, self.certificate_hash = hashlib.sha256(self.plan.encode()).hexdigest(), "b" * 64
        self.report = {"schema_version": 1, "plan_sha256": self.plan_hash,
                       "certificate_sha256": self.certificate_hash, "whole_plan_inspected": True,
                       "requirements": [{"excerpt": "First requirement: add a feature.", "status": "verified",
                                         "criterion_ids": ["ac-1"], "reason": "Accepted with evidence."},
                                        {"excerpt": "Second requirement: migrate data.", "status": "pending",
                                         "criterion_ids": [], "reason": "Not in this run."}]}

    def validate(self, report=None, verified=frozenset({"ac-1"})):
        return coverage.validate(report or self.report, self.plan, self.plan_hash, self.certificate_hash, verified)

    def test_checker_response_accepts_fenced_json_and_rejects_non_objects(self):
        self.assertEqual({"schema_version": 1}, archive_review.decode('```json\n{"schema_version":1}\n```'))
        for value in (None, "[]", "not json"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                archive_review.decode(value)

    def test_checker_handoff_includes_inherited_read_policy(self):
        value = {"approved_snapshot": "/run/approved-plan.md", "plan_sha256": self.plan_hash,
                 "repo_paths": {"api": "/repo"}, "repos": ["api"]}
        with patch.object(archive_review.workflow, "repo_read_excludes", return_value=("private",)), \
             patch.object(archive_review.workflow, "read_policy", return_value=(("/other", ("secret",)),)):
            context = archive_review.bound_context(Path("/run/contract.json"), value, self.certificate_hash, {"ac-1"})
        self.assertEqual([{"root": "/other", "excludes": ["secret"]}], context["READ_POLICY"])
        self.assertEqual(("private",), context["READ_EXCLUDES"]["api"])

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

    def test_scoped_completion_leaves_other_requirements_pending(self):
        self.assertEqual({"status": "pending", "pending_requirements": ["Second requirement: migrate data."]},
                         self.validate())
        self.report["requirements"][1].update(status="verified", criterion_ids=["ac-2"])
        self.assertEqual("ready", self.validate(verified=frozenset({"ac-1", "ac-2"}))["status"])

    def test_scoped_completion_never_waives_a_selected_requirement(self):
        self.report.update(schema_version=2, selected_scope_inspected=True)
        self.report["requirements"][0]["selected"] = True
        self.report["requirements"][1]["selected"] = False
        self.assertEqual("scope-complete", self.validate()["status"])
        self.report["requirements"][1]["selected"] = True
        self.assertEqual("pending", self.validate()["status"])
        self.report["requirements"][1]["selected"] = False
        self.report["requirements"][0]["selected"] = False
        self.assertEqual("pending", self.validate()["status"])
        self.report["selected_scope_inspected"] = False
        with self.assertRaises(ValueError):
            self.validate()

    def test_rejects_stale_unanchored_or_unsupported_claims(self):
        for field in ("plan_sha256", "certificate_sha256", "whole_plan_inspected"):
            report = {**self.report, field: False}
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.validate(report)
        with self.assertRaisesRegex(ValueError, "not bound"):
            coverage.validate(self.report, self.plan + "changed", self.plan_hash, self.certificate_hash, frozenset({"ac-1"}))
        self.report["requirements"][1].update(status="verified", criterion_ids=["invented"])
        with self.assertRaisesRegex(ValueError, "lacks verified"):
            self.validate()
        self.report["requirements"][1].update(status="pending", criterion_ids=[], excerpt="not in the plan")
        with self.assertRaisesRegex(ValueError, "unanchored"):
            self.validate()
        self.report["requirements"][1].update(status=[], excerpt="Second requirement: migrate data.")
        with self.assertRaises(ValueError):
            self.validate()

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

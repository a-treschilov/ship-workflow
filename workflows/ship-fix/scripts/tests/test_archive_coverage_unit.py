"""Whole-plan coverage decisions without archived run artifacts."""

import hashlib
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib/archive_coverage.py"
spec = importlib.util.spec_from_file_location("archive_coverage_unit", path)
coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage)
review_spec = importlib.util.spec_from_file_location("archive_review_unit", path.with_name("autonomous_archive_review.py"))
archive_review = importlib.util.module_from_spec(review_spec)
review_spec.loader.exec_module(archive_review)
publish_spec = importlib.util.spec_from_file_location("archive_publication_unit", path.with_name("autonomous_archive_publication.py"))
archive_publication = importlib.util.module_from_spec(publish_spec)
publish_spec.loader.exec_module(archive_publication)


class ArchiveCoverageUnitTests(unittest.TestCase):
    def test_archive_journal_handoff_keeps_selected_policy_and_hash(self):
        base = Mock()
        contract = "/run/contract.json"
        policy, digest = (("/repository", ("private",)),), "a" * 64
        bound = archive_publication.BoundJournal(base, contract, policy, digest)
        bound.autonomous_deadline(contract)
        base.autonomous_deadline.assert_called_once_with(contract, inherited_policy=policy,
                                                         expected_contract_sha256=digest)
        bound.publish(Path("/run/archive/record.json"), {}, policy_contract=contract)
        base.publish.assert_called_once_with(Path("/run/archive/record.json"), {}, policy_contract=contract,
                                             inherited_policy=policy, expected_contract_sha256=digest)
        with self.assertRaisesRegex(ValueError, "selected"):
            bound.publish(Path("/run/archive/record.json"), {}, policy_contract="/other/contract.json")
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

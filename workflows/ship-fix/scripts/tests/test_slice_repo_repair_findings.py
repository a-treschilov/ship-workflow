"""Repository findings need assigned, source-bound evidence from the slice."""

import importlib.util
from pathlib import Path
import unittest

from test_slice_recovery import SliceRecoveryTests, workflow
from test_slice_repo_repair_authorization import authorization


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_findings.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_findings", path)
findings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(findings)


class SliceRepoRepairFindingsTests(SliceRecoveryTests):
    def test_only_final_author_can_refresh_all_repo_findings(self):
        self.start_repo_recovery(finding_names=("a", "b"), autonomous=True)
        granted = authorization.publish(self.contract, "api", workflow=workflow,
                                        journal=workflow._load_internal("operation_journal"))
        source_path = self.repo_capture()
        source = workflow.manifest(self.c, "api", source_path)
        proofs = [self.evidence(identifier, "static", source=source_path) for identifier in ("api-1", "api-2")]
        applied = self.save("applied-final.json", self.artifact(round=1,
            applied=[{"id": identifier, "verification_kind": "static", "verified": "source checked", "evidence_paths": [proof]}
                     for identifier, proof in zip(("api-1", "api-2"), proofs)], failed=[], skipped=[]))
        self.assertIn(proofs[0], findings.validate(self.c, "api", "b", granted["record"], applied, source,
                                                    workflow=workflow, final_refresh=True))
        with self.assertRaisesRegex(ValueError, "wrong author"):
            findings.validate(self.c, "api", "a", granted["record"], applied, source, workflow=workflow, final_refresh=True)

    def test_only_assigned_findings_with_actual_source_evidence_are_accepted(self):
        self.start_repo_recovery(finding_names=("a", "b"), autonomous=True)
        granted = authorization.publish(self.contract, "api", workflow=workflow,
                                        journal=workflow._load_internal("operation_journal"))
        (self.repo / "a.txt").write_text("corrected\n")
        source_path = self.repo_capture()
        source = workflow.manifest(self.c, "api", source_path)
        proof = self.evidence("api-1", "static", source=source_path)
        applied = self.save("applied-author.json", self.artifact(round=1,
            applied=[{"id": "api-1", "verification_kind": "static", "verified": "source checked", "evidence_paths": [proof]}],
            failed=[], skipped=[{"id": "api-2", "reason": "assigned to the other slice"}]))
        sealed = findings.validate(self.c, "api", "a", granted["record"], applied, source, workflow=workflow)
        self.assertIn(proof, sealed)
        (self.repo / "a.txt").write_text("changed after evidence\n")
        changed = workflow.state.capture(self.repo, ["a.txt", "b.txt", "vendor/library.js"])
        with self.assertRaises(ValueError):
            findings.validate(self.c, "api", "a", granted["record"], applied, changed, workflow=workflow)
        other = self.save("applied-foreign.json", self.artifact(round=1,
            applied=[{"id": "api-2", "verification_kind": "static", "verified": "wrong owner", "evidence_paths": [proof]}],
            failed=[], skipped=[{"id": "api-1", "reason": "not done"}]))
        with self.assertRaisesRegex(ValueError, "every assigned finding"):
            findings.validate(self.c, "api", "a", granted["record"], other, source, workflow=workflow)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceRepoRepairFindingsTests(name) for name in (
        "test_only_assigned_findings_with_actual_source_evidence_are_accepted",
        "test_only_final_author_can_refresh_all_repo_findings"))

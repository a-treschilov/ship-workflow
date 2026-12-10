"""Exercise repair evidence through the implementer and lifecycle helpers."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from slice_fixtures import SliceLifecycleFixture


SCRIPT = Path(__file__).resolve().parents[1] / "ship_artifacts.py"
spec = importlib.util.spec_from_file_location("finding_artifacts", SCRIPT)
artifacts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(artifacts)


class FindingEvidenceTests(LifecycleFixture, unittest.TestCase):
    def prepare_review(self, kind):
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": kind}
        review = self.review([finding])
        self.move("needs-fix", review_path=review)
        evidence = self.run / "repair/evidence"
        task = {"contract": self.contract, "repo": "api", "repo_path": str(self.repo),
                "baseline_dir": str(self.base), "touched": self.scope, "scope_file": self.scope,
                "source_scope": self.scope, "write_scope": ["**"], "evidence_dir": str(evidence),
                "findings": review, "round_dir": str(self.run / "repair/round")}
        self.task = self.save("repair/task.json", task)
        self.evidence_dir = evidence
        self.review_path = review

    def cli(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--task", self.task, *map(str, args)],
                              cwd=self.root, capture_output=True, text=True)

    def ok(self, *args):
        result = self.cli(*args)
        self.assertEqual(0, result.returncode, result.stderr)
        return result

    def repair_and_record(self):
        self.ok("begin-edit", "source.txt")
        self.source.write_text("fixed\n")
        self.ok("scope-check")
        plan = self.save("repair/preflight.json", [
            {"op": "run", "name": "finding-proof", "argv": [sys.executable, "-c", "print('verified')"]},
            {"op": "record", "name": "finding-proof", "claims": ["api-1=The original case is fixed"],
             "environment": "fixture", "data_scope": "original case"}])
        self.ok("preflight", plan)
        self.ok("run", "finding-proof", "--", sys.executable, "-c", "print('verified')")
        self.ok("record", "finding-proof", "--claim", "api-1=The original case is fixed",
                "--environment", "fixture", "--data-scope", "original case")
        result = self.save("repair/applied-input.json", {"applied": [{"id": "api-1", "verified": "checked",
                                                                         "runs": ["finding-proof"]}],
                                                         "failed": [], "skipped": []})
        self.ok("applied", result)
        return str(self.run / "repair/round/round-1-applied.json")

    def test_empirical_finding_can_be_recorded_and_used_in_a_repair_transition(self):
        self.prepare_review("empirical")
        applied = self.repair_and_record()
        proof = json.loads((self.evidence_dir / "records/finding-proof.json").read_text())
        self.assertEqual(("empirical", "passed", "api-1"),
                         (proof["kind"], proof["status"], proof["claims"][0]["id"]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        summary = workflow.digest(self.contract, "api", verbose=True)
        self.assertEqual("ok", summary["status"], summary)
        self.assertEqual("pending", summary["checks"]["evidence"])
        self.assertEqual(["api-1"], summary["remaining_findings"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        summary = workflow.digest(self.contract, "api")
        self.assertEqual("ok", summary["status"], summary)
        self.assertEqual("passed", summary["checks"]["evidence"])
        self.assertEqual(["api-1"], summary["remaining_findings"])
        first_pre_review = next(event for _, _, event in workflow.history(self.run / "api")
                                if event.get("status") == "pre-review-passed")
        historical_proof = Path(first_pre_review["pre_review_evidence_paths"][0])
        historical_proof.write_bytes(historical_proof.read_bytes() + b" ")
        self.assertEqual("failed", workflow.digest(self.contract, "api")["status"])

    def test_static_finding_records_an_explicit_source_bound_assertion(self):
        self.c["criteria"][0]["environment"] = "different runtime"
        self.c["criteria"][0]["data_scope"] = "different fixture"
        self.save("contract.json", self.c)
        self.prepare_review("static")
        applied = self.repair_and_record()
        proof = json.loads((self.evidence_dir / "records/finding-proof.json").read_text())
        self.assertEqual("static", proof["kind"])
        self.assertEqual("The original case is fixed", proof["assertion"])
        self.assertEqual(("fixture", "original case"), (proof["environment"], proof["data_scope"]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_foreign_review_and_unknown_finding_are_refused(self):
        self.prepare_review("empirical")
        self.ok("run", "finding-proof", "--", sys.executable, "-c", "print('observed')")
        result = self.cli("record", "finding-proof", "--claim", "api-999=not in review",
                          "--environment", "fixture", "--data-scope", "case")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Unknown criterion, check or current finding ID", result.stderr)
        foreign = self.save("repair/foreign.json", json.loads(Path(self.review_path).read_text()))
        task = json.loads(Path(self.task).read_text())
        task["findings"] = foreign
        Path(self.task).write_text(json.dumps(task))
        result = self.cli("record", "finding-proof", "--claim", "api-1=not the bound review",
                          "--environment", "fixture", "--data-scope", "case")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("current review", result.stderr)
        self.assertFalse((self.evidence_dir / "records/finding-proof.json").exists())

    def test_failed_finding_check_is_recorded_but_cannot_prove_repair(self):
        self.prepare_review("empirical")
        self.ok("begin-edit", "source.txt")
        self.source.write_text("still wrong\n")
        self.ok("scope-check")
        self.ok("run", "failed-proof", "--", sys.executable, "-c", "import sys; sys.exit(1)")
        self.ok("record", "failed-proof", "--claim", "api-1=Original case checked",
                "--environment", "fixture", "--data-scope", "case")
        proof = json.loads((self.evidence_dir / "records/failed-proof.json").read_text())
        self.assertEqual("failed", proof["status"])
        self.assertTrue(proof["reason"])
        result = self.save("repair/applied-input.json", {"applied": [{"id": "api-1", "verified": "claimed",
                                                                         "runs": ["failed-proof"]}],
                                                         "failed": [], "skipped": []})
        self.ok("applied", result)
        with self.assertRaisesRegex(ValueError, "Finding proof unverified"):
            self.move("edited-unverified", action="review-fix",
                      applied_path=str(self.run / "repair/round/round-1-applied.json"))

    def test_all_declared_command_claims_must_match_the_actual_run(self):
        contract = {"criteria": [{"id": "one", "kind": "empirical", "argv": ["first"]},
                                  {"id": "two", "kind": "empirical", "argv": ["second"]}],
                    "pre_review_checks": {"api": []}, "preflight_checks": {"api": []},
                    "required_gates": {"api": []}}
        run = {"command": "first", "exit_code": 0, "before_manifest": "/before", "after_manifest": "/after",
               "log": "/log"}
        with self.assertRaisesRegex(ValueError, "command differs"):
            artifacts.evidence_input(contract, "api", run, [("one", "first checked"), ("two", "second checked")],
                                     "fixture", "case")

    def test_unchanged_repair_still_reports_pre_review_as_pending(self):
        self.prepare_review("empirical")
        applied = self.save("repair/unfinished.json", self.artifact(round=1, applied=[],
            failed=[{"id": "api-1", "reason": "not yet fixed"}], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        summary = workflow.digest(self.contract, "api")
        self.assertEqual("ok", summary["status"], summary)
        self.assertEqual("pending", summary["checks"]["evidence"])


class SliceFindingEvidenceTests(SliceLifecycleFixture, unittest.TestCase):
    def test_slice_finding_is_resolved_from_its_own_current_review(self):
        touched = ["a.txt"]
        (self.repo / "a.txt").write_text("a1\n")
        self.move_slice("a", "implemented", touched, author_agent_id="author-a", matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong", "recommendation": "fix",
                   "failure_scenario": "wrong output", "verification_expectation": "inspect source",
                   "criterion_ids": [], "verification_kind": "static"}
        review = self.slice_review("a", touched, 1, [finding])
        self.move_slice("a", "needs-fix", touched, review_path=review)
        task = {"contract": self.contract, "repo": "api", "slice_id": "a", "findings": review}
        specs = artifacts.claim_specs(task, workflow.contract(self.contract), [("api-1", "inspected")])
        self.assertEqual("static", specs["api-1"]["kind"])
        task["slice_id"] = "b"
        with self.assertRaises(ValueError):
            artifacts.claim_specs(task, workflow.contract(self.contract), [("api-1", "inspected")])


if __name__ == "__main__":
    unittest.main()

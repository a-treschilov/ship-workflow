"""Exercise independent checker responses against real acceptance validation."""

import importlib.util
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow


LIB = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("assessment_test", LIB / "agent_assessment.py")
assessment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assessment)
phase_spec = importlib.util.spec_from_file_location("assessment_phase_test", LIB / "agent_phase.py")
phase = importlib.util.module_from_spec(phase_spec)
phase_spec.loader.exec_module(phase)
auto_spec = importlib.util.spec_from_file_location("assessment_auto_test", LIB / "autonomous_assessment.py")
auto = importlib.util.module_from_spec(auto_spec)
auto_spec.loader.exec_module(auto)


class AgentAssessmentTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root, self.run = self.root.resolve(), self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(LIB.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.c["autonomy"].update(getattr(self, "autonomy_overrides", {}))
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_checker_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        self.proof = self.evidence("fix.ac-1")
        self.executable = self.project / "codex"

    def set_response(self, rows):
        answer = json.dumps(rows if isinstance(rows, dict) else {"requirements_match": True, "criteria": rows})
        script = ('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\n'
                  'for item in ' + repr([{"type": "thread.started", "thread_id": "checker-id"},
                                          {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                                          {"type": "turn.completed", "usage": {}}]) + ': print(json.dumps(item))\n')
        self.executable.write_text(script)
        self.executable.chmod(0o755)

    def test_direct_legacy_scheduler_helper_rejects_contract_swap(self):
        schedule = auto.load("autonomous_schedule")
        original_run = phase.subprocess.run
        def swap_then_run(*args, **kwargs):
            path = Path(self.contract)
            path.write_bytes(path.read_bytes() + b" ")
            return original_run(*args, **kwargs)
        def attempt(*args, **kwargs):
            with patch.object(phase.subprocess, "run", side_effect=swap_then_run):
                phase.helper(self.project, self.contract, "contract-swap", "phase-start",
                             {"phase": "checker", "repo": "api"})
        with patch.object(schedule, "_bound_step", side_effect=attempt):
            with self.assertRaisesRegex(ValueError, "contract changed|Contract changed"):
                schedule.step(str(self.project), self.contract, "codex", str(self.project / "codex"))
        self.assertFalse((self.run / "telemetry" / "contract-swap-start.json").exists())

    def dispatch(self, rows):
        self.set_response(rows)
        phase.start(self.project, self.contract, "checker-1", "checker", "api", "codex", str(self.executable),
                    "Assess the original requirement", phase_fields={"review_source_policy": "bound"})
        deadline = time.monotonic() + 20
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = phase.finish(self.project, self.contract, "checker-1", status="passed")
        self.assertEqual("recorded", outcome["status"], outcome)

    def row(self):
        return {"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "the assertion exercises the original null scenario", "evidence_paths": [self.proof]}

    def test_returned_assessment_is_validated_against_real_evidence(self):
        self.dispatch([self.row()])
        result = assessment.materialize(self.contract, "checker-1")
        record = json.loads(Path(result["assessment_path"]).read_text())
        self.assertEqual("checker-1", record["agent_checker_phase_id"])
        self.assertEqual("checker", record["producer"])
        self.assertEqual("gates-passed", workflow.history(self.run / "api")[-1][2]["status"])
        self.move("verified", assessment_path=result["assessment_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        output = self.run / "operations/checker-1-stdout"
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_unverified_criterion_does_not_publish_acceptance(self):
        row = self.row()
        row["verification"] = "unverified"
        self.dispatch([row])
        result = assessment.materialize(self.contract, "checker-1")
        self.assertEqual("needs-fix", result["status"])
        self.assertEqual(["fix.ac-1"], result["criterion_ids"])
        self.assertFalse((self.run / "assessments/api/checker-1/assessment.json").exists())
        with self.assertRaisesRegex(ValueError, "not met and verified"):
            self.move("verified", assessment_path=result["assessment_path"])

    def test_requirements_mismatch_is_not_treated_as_an_author_repair(self):
        self.dispatch({"requirements_match": False, "criteria": [self.row()]})
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            assessment.materialize(self.contract, "checker-1")
        self.assertFalse((self.run / "assessments/api/checker-1/gap-assessment.json").exists())

    def test_autonomous_checker_preserves_gap_without_claiming_success(self):
        row = self.row()
        row.update(implementation="partial", verification="unverified", reason="missing required behavior")
        self.set_response([row])
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 40
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual(["fix.ac-1"], outcome["criterion_ids"])
        self.assertTrue(Path(outcome["assessment_path"]).is_file())
        self.assertEqual("gates-passed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(outcome["assessment_path"], auto.advance(*args, verify_models=False)["assessment_path"])
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path=outcome["assessment_path"])

    def test_gap_checker_cannot_become_its_repair_author(self):
        row = self.row()
        row.update(implementation="partial", verification="unverified", reason="missing required behavior")
        self.dispatch([row])
        gap = assessment.materialize(self.contract, "checker-1")
        value = workflow.contract(self.contract)
        with self.assertRaisesRegex(ValueError, "independent of prior reviewers and checkers"):
            workflow.require_independent_author(self.contract, value, "checker-id", gap["assessment_path"])
        workflow.require_independent_author(self.contract, value, "another-author", gap["assessment_path"])

    def test_source_change_after_checker_does_not_publish_acceptance(self):
        self.dispatch([self.row()])
        self.source.write_text("changed after assessment\n")
        with self.assertRaises(ValueError):
            assessment.materialize(self.contract, "checker-1")
        self.assertFalse((self.run / "assessments/api/checker-1/assessment.json").exists())

    def test_contract_rejects_assessment_without_checker_operation(self):
        path = self.save("unbound-assessment.json", self.artifact(producer="checker", requirements_match=True,
                                                                     criteria=[self.row()]))
        with self.assertRaisesRegex(ValueError, "operation-bound checker"):
            self.move("verified", assessment_path=path)

    def test_autonomous_checker_records_verified_transition(self):
        self.set_response([self.row()])
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 40
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_autonomous_checker_retries_invalid_response_then_verifies(self):
        self.set_response([self.row()])
        original = self.executable.read_text()
        marker = self.project / "checker-attempt"
        replacement = ('sys.stdin.read()\nfrom pathlib import Path\np=Path(' + repr(str(marker)) + ')\n'
                       'if not p.exists():\n p.touch()\n '
                       'print(json.dumps({"type":"thread.started","thread_id":"checker-id"}))\n '
                       'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"not json"}}))\n '
                       'print(json.dumps({"type":"turn.completed","usage":{}}))\n sys.exit(0)\n')
        self.executable.write_text(original.replace("sys.stdin.read()\n", replacement))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 60
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", outcome["status"], outcome)
        self.assertEqual(1, outcome["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_autonomous_checker_does_not_retry_an_explicit_blocker(self):
        self.set_response({"status": "blocked", "reason": "missing acceptance evidence"})
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 40
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("missing acceptance evidence", outcome["reason"])
        self.assertEqual(0, outcome["technical_retries_used"])
        self.assertFalse(list((self.run / "operations").glob("auto-checker-*-retry-*-task.json")))

    def test_static_inspection_cannot_replace_empirical_proof(self):
        reply = {"assessment": {"requirements_match": True, "criteria": [{**self.row(),
                    "evidence_paths": ["evidence:inspection-1"]}]},
                 "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                     "assertion": "inspected", "sites": ["source.txt"], "environment": "fixture", "data_scope": "null"}]}
        self.dispatch(reply)
        with self.assertRaisesRegex(ValueError, "cannot replace empirical"):
            assessment.materialize(self.contract, "checker-1")


class StaticAgentAssessmentTests(LifecycleFixture, unittest.TestCase):
    set_response = AgentAssessmentTests.set_response
    dispatch = AgentAssessmentTests.dispatch

    def setUp(self):
        super().setUp()
        self.root, self.run = self.root.resolve(), self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(LIB.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_checker_required": True}
        self.c["criteria"][0]["kind"] = "static"
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        self.executable = self.project / "codex"

    def envelope(self):
        return {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                 "implementation": "met", "verification": "verified", "reason": "inspected the implementation",
                 "evidence_paths": ["evidence:inspection-1"]}]},
                "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                    "assertion": "the source satisfies the requirement", "sites": ["source.txt"],
                    "environment": "fixture", "data_scope": "null"}]}

    def test_returned_static_observation_is_sealed_and_audited(self):
        self.dispatch(self.envelope())
        result = assessment.materialize(self.contract, "checker-1")
        record = json.loads(Path(result["assessment_path"]).read_text())
        evidence = Path(record["criteria"][0]["evidence_paths"][0])
        self.assertEqual("checker", json.loads(evidence.read_text())["producer"])
        self.move("verified", assessment_path=result["assessment_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = evidence.with_name("inspection-inspection-1.json")
        inspection.write_text(inspection.read_text() + " ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_static_observation_requires_a_captured_source_site(self):
        reply = self.envelope()
        reply["static_evidence"][0]["sites"] = ["missing.txt"]
        self.dispatch(reply)
        with self.assertRaisesRegex(ValueError, "outside the captured source"):
            assessment.materialize(self.contract, "checker-1")

    def test_autonomous_checker_uses_returned_static_observation(self):
        self.set_response(self.envelope())
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 40
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_interrupted_static_publication_can_be_resumed(self):
        self.dispatch(self.envelope())
        with patch.object(assessment.review, "record_evidence", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                assessment.materialize(self.contract, "checker-1")
        result = assessment.materialize(self.contract, "checker-1")
        self.move("verified", assessment_path=result["assessment_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_existing_static_evidence_is_reused_after_interruption(self):
        self.dispatch(self.envelope())
        record = assessment.review.record_evidence
        def publish_then_interrupt(*args):
            record(*args)
            raise OSError("interrupted after evidence publication")
        with patch.object(assessment.review, "record_evidence", side_effect=publish_then_interrupt):
            with self.assertRaisesRegex(OSError, "after evidence publication"):
                assessment.materialize(self.contract, "checker-1")
        result = assessment.materialize(self.contract, "checker-1")
        self.move("verified", assessment_path=result["assessment_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

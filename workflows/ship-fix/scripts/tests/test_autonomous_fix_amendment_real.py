"""Exercise an autonomous checker with an approved fix requirement amendment."""

import copy
import fcntl
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from test_agent_assessment import AgentAssessmentTests, auto, workflow


class AutonomousFixAmendmentTests(AgentAssessmentTests):
    def implement(self):
        self.source.write_text("after\n")
        self.original_proof = self.evidence("fix.ac-1")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "null returns expected value",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": [self.original_proof]}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

    def test_checker_assesses_approved_static_amendment(self):
        self.proof = self.original_proof
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.extra", kind="static", requirement="Retain the documented behavior",
                         verification="Inspect the source")
        empirical = copy.deepcopy(self.c["criteria"][0])
        empirical.update(id="fix.extra-runtime", requirement="Keep the runtime behavior",
                         verification="Exercise the result with a runtime check")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion, empirical]}
        registered = workflow.register_fix_amendment(self.contract, approval)
        self.set_response({"checks": [{"criterion_id": "fix.extra-runtime", "reason": "Exercise the source",
                           "argv": [sys.executable, "-c",
                                    "from pathlib import Path; assert Path('source.txt').read_text() == 'after\\n'"]}]})
        execution = auto.load("autonomous_amendment_execution")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 180
        check = {"status": "running"}
        while check["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            check = execution.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", check["status"], check)
        runtime_proof = Path(check["evidence"]["fix.extra-runtime"])
        value = workflow.contract(self.contract)
        selection = auto.load("autonomous_amendment_evidence")
        state_path = workflow.history(self.run / "api", value)[-1][1]
        selection_path = check["selection_path"]
        self.assertEqual(selection_path, selection.publish(self.contract, value, "api", state_path,
                          {"fix.extra-runtime": str(runtime_proof)}, workflow=workflow, journal=auto.journal))
        selected = json.loads(Path(selection_path).read_text())
        candidate_paths = selection.validate(self.contract, value, "api", state_path, selected, workflow=workflow)
        self.assertIn(str(runtime_proof), candidate_paths)
        self.assertTrue(any(path.endswith("-intent.json") for path in candidate_paths))
        self.assertTrue(any(path.endswith("-result.json") for path in candidate_paths))
        # A controller resumed after a historical unbound selection must not
        # reinterpret the selection as bound merely because it is active now.
        with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
            self.assertEqual(candidate_paths, selection.validate(
                self.contract, workflow.contract(self.contract), "api", state_path, selected, workflow=workflow))
        for field, replacement in (("criterion_id", "fix.ac-1"), ("sha256", "0" * 64)):
            forged = copy.deepcopy(selected)
            forged["evidence"][0][field] = replacement
            with self.assertRaises(ValueError):
                selection.validate(self.contract, value, "api", state_path, forged, workflow=workflow)
        forged = copy.deepcopy(selected)
        forged["state_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            selection.validate(self.contract, value, "api", state_path, forged, workflow=workflow)
        proof_bytes = runtime_proof.read_bytes()
        runtime_proof.write_bytes(proof_bytes + b" ")
        with self.assertRaises(ValueError):
            selection.validate(self.contract, value, "api", state_path, selected, workflow=workflow)
        runtime_proof.write_bytes(proof_bytes)
        row = {"criterion_id": "fix.extra", "implementation": "met", "verification": "verified",
               "reason": "Inspected the source", "evidence_paths": ["evidence:extra"]}
        runtime_row = {"criterion_id": "fix.extra-runtime", "implementation": "met", "verification": "verified",
                       "reason": "Executed the runtime check", "evidence_paths": [str(runtime_proof)]}
        self.set_response({"assessment": {"requirements_match": True, "criteria": [self.row(), row, runtime_row]},
                           "static_evidence": [{"id": "extra", "criterion_id": "fix.extra",
                              "assertion": "Source retains behavior", "sites": ["source.txt"],
                              "environment": "fixture", "data_scope": "null"}]})
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
                result = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", result["status"], result)
        self.assertEqual("verified", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertTrue(registered["sha256"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = self.run / "assessments" / "api" / result["phase_id"] / "inspection-extra.json"
        original = inspection.read_bytes()
        inspection.write_bytes(original + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection.write_bytes(original)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def exercise_autonomous_assessment(self, fails):
        self.proof = self.original_proof
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.extra-runtime", requirement="Keep runtime behavior", verification="Exercise behavior")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        assertion = "before\n" if fails else "after\n"
        entry = {"criterion_id": criterion["id"], "reason": "Exercise the source", "argv": [sys.executable, "-c",
                 "from pathlib import Path; assert Path('source.txt').read_text() == " + repr(assertion)]}
        execution = auto.load("autonomous_amendment_execution")
        events = workflow.history(self.run / "api")
        _, directory, _, _ = execution.parameters(Path(self.contract), "api", workflow.sha(events[-1][1]), entry)
        row = {"criterion_id": criterion["id"], "implementation": "unmet" if fails else "met",
               "verification": "failed" if fails else "verified",
               "reason": "Executed the check", "evidence_paths": [str(directory / "evidence.json")]}
        proposal = json.dumps({"checks": [entry]})
        assessment = json.dumps({"requirements_match": True, "criteria": [self.row(), row]})
        script = ('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
                  'answer=' + repr(proposal) + ' if "propose one executable argv" in prompt else ' + repr(assessment) + '\n'
                  'for item in [{"type":"thread.started","thread_id":"checker-id"},'
                  '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                  '{"type":"turn.completed","usage":{}}]: print(json.dumps(item))\n')
        self.executable.write_text(script)
        self.executable.chmod(0o755)
        deadline, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            time.sleep(.02)
        if fails:
            self.assertEqual("blocked", result["status"], result)
            self.assertEqual([criterion["id"]], result["criterion_ids"])
            self.assertEqual("failed", json.loads((directory / "evidence.json").read_text())["status"])
        else:
            self.assertEqual("verified", result["status"], result)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_assessment_orchestrates_empirical_amendment_without_manual_handoff(self):
        self.exercise_autonomous_assessment(False)

    def test_failed_amendment_check_becomes_recorded_plan_gap(self):
        self.exercise_autonomous_assessment(True)

    def test_pre_intent_check_worker_failure_is_retried(self):
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.extra-runtime", requirement="Keep runtime behavior", verification="Exercise behavior")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        entry = {"criterion_id": criterion["id"], "reason": "Exercise the source", "argv": [sys.executable, "-c",
                 "from pathlib import Path; assert Path('source.txt').read_text() == 'after\\n'"]}
        self.set_response({"checks": [entry]})
        execution = auto.load("autonomous_amendment_execution")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline, proposal = time.monotonic() + 120, {"status": "running"}
        while proposal["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            proposal = execution.probe.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", proposal["status"], proposal)

        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            request = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                       "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(request))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None

        with patch.object(execution.journal, "start_worker", side_effect=failed_worker):
            first = execution.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        value = workflow.contract(self.contract)
        state = workflow.history(self.run / "api", value)[-1][1]
        lock = self.run / "operations" / (first["phase_id"] + ".lock")
        with lock.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertFalse(execution.retry.record(self.contract, value, first["phase_id"], workflow.sha(state),
                                                    workflow=workflow, journal=execution.journal))
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = execution.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        self.assertIn("-retry-1/", result["evidence"][criterion["id"]])
        marker, diagnostic, _, _ = execution.retry.paths(self.contract, first["phase_id"])
        self.assertTrue(marker.is_file())
        execution.retry.validate(self.contract, value, first["phase_id"], workflow.sha(state),
                                 workflow=workflow, journal=execution.journal)
        task = json.loads((self.run / "operations" / (first["phase_id"] + "-amendment-task.json")).read_text())
        with self.assertRaisesRegex(ValueError, "already been retired"):
            execution.journal.start_worker(self.run / "operations", first["phase_id"], task["argv"], self.project,
                                           locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("tampered")
        with self.assertRaisesRegex(ValueError, "retry evidence changed"):
            execution.retry.validate(self.contract, value, first["phase_id"], workflow.sha(state),
                                     workflow=workflow, journal=execution.journal)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AutonomousFixAmendmentTests("test_checker_assesses_approved_static_amendment"),
        AutonomousFixAmendmentTests("test_assessment_orchestrates_empirical_amendment_without_manual_handoff"),
        AutonomousFixAmendmentTests("test_failed_amendment_check_becomes_recorded_plan_gap"),
        AutonomousFixAmendmentTests("test_pre_intent_check_worker_failure_is_retried")])

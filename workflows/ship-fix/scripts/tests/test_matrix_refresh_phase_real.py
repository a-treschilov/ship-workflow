"""Exercise the source-bound read-only author phase for matrix refresh."""

import json
import copy
import fcntl
from datetime import datetime, timezone
import hashlib
import sys
import time
import unittest
from unittest.mock import patch

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, workflow


class MatrixRefreshPhaseTests(AutonomousGateRepairFixture, unittest.TestCase):
    def exercise_matrix_response(self, *, pre_intent_failure=False, legacy=False, unimplemented=False,
                                 legacy_rejoin=False, legacy_preparation=False, tamper_dispatch=False):
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c", "print('passed')"]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.added", requirement="Retain the added behavior", verification="Check the result")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        value = workflow.contract(self.contract)
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        base_path = workflow.absolute_file(previous["matrix_path"], value)
        base = workflow.guarded_load(base_path, value)
        proof = gate_repair.load("agent_matrix_refresh_proof")
        inputs = proof.context(self.contract, value, "api", previous_path, previous, base_path, base, workflow=workflow)
        row = {"criterion_id": "fix.added", "implementation": "source.txt", "assertion": "works", "reason": "inspected"}
        if unimplemented:
            row.update(implementation="Not implemented", reason="No implementation found")
        answer = json.dumps({"rows": [row]})
        marker = self.project / "fake-matrix-first-attempt"
        first_answer = answer if pre_intent_failure or unimplemented or legacy_rejoin or legacy_preparation else "malformed first response"
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys,pathlib\nsys.stdin.read()\n'
            'marker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'answer=' + repr(answer) + ' if marker.exists() else ' + repr(first_answer) + '\n'
            'marker.touch()\nfor e in [{"type":"thread.started","thread_id":"mapping-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        auto = gate_repair.load("autonomous_matrix_refresh")
        deadline, result = time.monotonic() + 120, {"status": "running"}
        if legacy:
            original_prompt = auto.proof.response.prompt
            with patch.object(auto.proof.response, "prompt", side_effect=lambda context: original_prompt(context, legacy=True)):
                if legacy_preparation:
                    with patch.object(auto.phase.agent_operation, "prepare", side_effect=RuntimeError("interrupted preparation")):
                        with self.assertRaisesRegex(RuntimeError, "interrupted preparation"):
                            auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
                elif pre_intent_failure or legacy_rejoin:
                    with patch.object(auto.phase.agent_operation, "start", return_value=None):
                        result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
                else:
                    result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        if tamper_dispatch:
            identifier = "auto-matrix-refresh-" + workflow.state.digest(inputs)
            declaration = self.run / "operations" / (identifier + "-dispatch.json")
            altered = json.loads(declaration.read_text())
            altered["prompt"] = "unapproved instructions"
            declaration.write_text(json.dumps(altered))
            with self.assertRaisesRegex(ValueError, "dispatch differs from its approved input"):
                auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            return
        if pre_intent_failure:
            if not legacy:
                with patch.object(auto.phase.agent_operation, "start", return_value=None):
                    result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            first_id = result["phase_id"]
            operations = self.run / "operations"
            task = json.loads((operations / (first_id + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": first_id, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(),
                      "locks": task["locks"], "policy_contract": task["contract_path"]}
            (operations / (first_id + "-worker-request.json")).write_text(json.dumps(launch))
            (operations / (first_id + "-worker-stderr")).write_text("worker failed before intent")
            with (operations / (first_id + ".lock")).open("w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertFalse(auto.retry.record(self.contract, value, first_id, inputs["state_sha256"],
                                                   workflow=workflow, journal=auto.journal))
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        identifier = result["phase_id"]
        self.assertEqual(not (unimplemented or legacy_rejoin or legacy_preparation), identifier.endswith("-retry-1"), identifier)
        if pre_intent_failure:
            with self.assertRaisesRegex(ValueError, "already been retired"):
                auto.journal.start_worker(operations, first_id, task["argv"], self.project, task["prompt"],
                                          locks=task["locks"], policy_contract=self.contract)
        rows = proof.response.decode(answer, {"fix.added"})
        output = self.run / "api/matrix-refresh" / identifier / "matrix.json"
        final = workflow.event_manifest(value, "api", previous)
        paths = proof.validate(self.contract, value, "api", previous_path, previous, str(output), identifier, final,
                               workflow=workflow)
        self.assertIn(str(output), paths)
        if unimplemented:
            added = workflow.guarded_load(output, value)["criteria"][-1]
            self.assertEqual(("unverified", [], "Not implemented"),
                             (added["status"], added["evidence_paths"], added["implementation"]))
        gate = {"status": "running"}
        deadline = time.monotonic() + 120
        while gate["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            gate = gate_repair.gates.advance(self.project, self.contract, "api", kind="pre-review", matrix_refresh=result)
            time.sleep(.02)
        self.assertEqual("pre-review-passed", gate["status"], gate)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        forged = proof.response.extend(base, rows)
        forged["criteria"][-1]["status"] = "verified"
        output.write_text(json.dumps(forged))
        with self.assertRaises(ValueError):
            proof.validate(self.contract, value, "api", previous_path, previous, str(output), identifier, final,
                           workflow=workflow)
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_matrix_is_bound_to_the_real_agent_response(self):
        self.exercise_matrix_response()

    def test_pre_intent_worker_failure_retries_and_is_audited(self):
        self.exercise_matrix_response(pre_intent_failure=True)

    def test_unimplemented_addition_stays_unverified(self):
        self.exercise_matrix_response(unimplemented=True)

    def test_legacy_failed_attempt_is_audited_with_new_retry(self):
        self.exercise_matrix_response(legacy=True)

    def test_legacy_unstarted_attempt_is_retired_and_audited(self):
        self.exercise_matrix_response(legacy=True, pre_intent_failure=True)

    def test_legacy_unstarted_attempt_rejoins_without_rewriting_task(self):
        self.exercise_matrix_response(legacy=True, legacy_rejoin=True)

    def test_legacy_dispatch_rejoins_when_task_preparation_was_interrupted(self):
        self.exercise_matrix_response(legacy=True, legacy_preparation=True)

    def test_rejoin_rejects_an_unapproved_dispatch_prompt(self):
        self.exercise_matrix_response(legacy=True, legacy_preparation=True, tamper_dispatch=True)

    def test_phase_binds_source_and_runs_author_read_only(self):
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        answer = json.dumps({"rows": []})
        events = [{"type": "thread.started", "thread_id": "mapping-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        phase = gate_repair.phase
        phase.start(self.project, self.contract, "matrix-refresh-test", "matrix-refresh", "api", "codex",
                    str(self.executable), "Return the requested matrix mappings")
        deadline, result = time.monotonic() + 120, {"status": "running"}
        while result["status"] != "recorded" and time.monotonic() < deadline:
            result = phase.finish(self.project, self.contract, "matrix-refresh-test", status="passed")
            time.sleep(.02)
        self.assertEqual("recorded", result["status"], result)
        self.assertEqual("bound", result["phase"]["review_source_policy"])
        task = json.loads((self.run / "operations/matrix-refresh-test-task.json").read_text())
        self.assertEqual("read-only", task["argv"][task["argv"].index("-s") + 1])
        self.assertNotIn("--add-dir", task["argv"])

    def test_phase_refuses_source_changed_after_dispatch(self):
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        events = [{"type": "thread.started", "thread_id": "mapping-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": '{"rows":[]}'}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        phase = gate_repair.phase
        phase.start(self.project, self.contract, "matrix-refresh-stale", "matrix-refresh", "api", "codex",
                    str(self.executable), "Return the requested matrix mappings")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            observation = phase.agent_operation.inspect(self.run / "operations", "matrix-refresh-stale")
            if observation["status"] in {"result", "recovered-result"}:
                break
            time.sleep(.02)
        self.assertIn(observation["status"], {"result", "recovered-result"})
        self.source.write_text("user change after dispatch\n")
        with self.assertRaises(ValueError):
            phase.finish(self.project, self.contract, "matrix-refresh-stale", status="passed")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([MatrixRefreshPhaseTests("test_phase_binds_source_and_runs_author_read_only"),
                               MatrixRefreshPhaseTests("test_phase_refuses_source_changed_after_dispatch"),
                               MatrixRefreshPhaseTests("test_matrix_is_bound_to_the_real_agent_response"),
                               MatrixRefreshPhaseTests("test_pre_intent_worker_failure_retries_and_is_audited"),
                               MatrixRefreshPhaseTests("test_unimplemented_addition_stays_unverified"),
                               MatrixRefreshPhaseTests("test_legacy_failed_attempt_is_audited_with_new_retry"),
                               MatrixRefreshPhaseTests("test_legacy_unstarted_attempt_is_retired_and_audited"),
                               MatrixRefreshPhaseTests("test_legacy_unstarted_attempt_rejoins_without_rewriting_task"),
                               MatrixRefreshPhaseTests("test_legacy_dispatch_rejoins_when_task_preparation_was_interrupted"),
                               MatrixRefreshPhaseTests("test_rejoin_rejects_an_unapproved_dispatch_prompt")])

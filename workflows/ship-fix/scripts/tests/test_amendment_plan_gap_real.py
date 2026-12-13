"""Exercise repair of a checker-confirmed, amended empirical requirement."""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
import unittest

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, gate_repair_script, workflow

ship_test_independent_load_tests = True


class AmendmentPlanGapRealTests(AutonomousGateRepairFixture, unittest.TestCase):
    ship_test_batch_size = 1

    def evidence(self, identifier, *args, **kwargs):
        path = super().evidence(identifier, *args, **kwargs)
        if identifier == "early.tests" and self.c["pre_review_checks"]["api"][0].get("argv"):
            record = json.loads(Path(path).read_text())
            record["command"] = workflow.check_command(self.c["pre_review_checks"]["api"][0])
            Path(path).write_text(json.dumps(record))
        return path

    def exercise_repair(self, add_later, *, missing_before_review=False):
        self.c["telemetry_policy"].update(agent_checker_required=True, agent_plan_gap_required=True)
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('passed')"]
        pre_review = self.c["pre_review_checks"]["api"][0]
        pre_review.pop("command")
        pre_review["argv"] = [sys.executable, "-I", "-B", "-c", "print('passed')"]
        self.save("contract.json", self.c)
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Assess independently"\n')
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        if missing_before_review:
            audit = workflow.validate_history(self.contract, "api")
            criterion = copy.deepcopy(self.c["criteria"][0])
            criterion.update(id="fix.extra-runtime", requirement="Fix the runtime result", verification="Exercise the fixed result")
            approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                        "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                        "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                     "history_sha256": audit["history_sha256"]}},
                        "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                        "user_answer": "Yes", "reason": "Approved addition",
                        "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
            registered = workflow.register_fix_amendment(self.contract, approval)
            answer = json.dumps({"rows": [{"criterion_id": criterion["id"], "implementation": "Not implemented",
                                           "assertion": "Exercise the fixed result", "reason": "No implementation found"}]})
            self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                + repr([{"type": "thread.started", "thread_id": "matrix-author"},
                        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                        {"type": "turn.completed", "usage": {}}]) + ': print(json.dumps(e))\n')
            mapping = self.finish_step(gate_repair.load("autonomous_matrix_refresh"))
            self.assertEqual("ready", mapping["status"], mapping)
            row = json.loads(Path(mapping["matrix_path"]).read_text())["criteria"][-1]
            self.assertEqual(("unverified", []), (row["status"], row["evidence_paths"]))
        early = {"status": "running"}
        deadline = time.monotonic() + 180
        while early["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            early = gate_repair.gates.advance(self.project, self.contract, "api", kind="pre-review",
                                              **({"matrix_refresh": mapping} if missing_before_review else {}))
            time.sleep(.02)
        self.assertEqual("pre-review-passed", early["status"], early)
        self.move("reviewed", review_path=self.review())
        deadline, gate = time.monotonic() + 180, {"status": "running"}
        while gate["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            gate = gate_repair.gates.advance(self.project, self.contract, "api")
            time.sleep(.02)
        self.assertEqual("gates-passed", gate["status"], gate)
        if not missing_before_review:
            audit = workflow.validate_history(self.contract, "api")
            criterion = copy.deepcopy(self.c["criteria"][0])
            criterion.update(id="fix.extra-runtime", requirement="Fix the runtime result", verification="Exercise the fixed result")
            approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
            registered = workflow.register_fix_amendment(self.contract, approval)
        state_path = workflow.history(self.run / "api")[-1][1]
        execution = gate_repair.load("autonomous_amendment_execution")
        entry = {"criterion_id": criterion["id"], "reason": "Exercise the added requirement", "argv": [sys.executable,
                 "-c", "from pathlib import Path; assert Path('source.txt').read_text() == 'fixed\\n'"]}
        _, directory, _, _ = execution.parameters(Path(self.contract), "api", workflow.sha(state_path), entry)
        proof = str(directory / "evidence.json")
        rows = [{"criterion_id": "fix.ac-1", "implementation": "partial", "verification": "unverified",
                 "reason": "Original behavior remains incorrect", "evidence_paths": []},
                {"criterion_id": criterion["id"], "implementation": "unmet", "verification": "failed",
                 "reason": "The added check failed", "evidence_paths": [proof]}]
        proposal, assessment = json.dumps({"checks": [entry]}), json.dumps({"requirements_match": True, "criteria": rows})
        script = ('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
                  'answer=' + repr(proposal) + ' if "propose one executable argv" in prompt else ' + repr(assessment) + '\n'
                  'for item in [{"type":"thread.started","thread_id":"checker-id"},'
                  '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                  '{"type":"turn.completed","usage":{}}]: print(json.dumps(item))\n')
        self.executable.write_text(script)
        checker = gate_repair.load("autonomous_assessment")
        checked = self.finish_step(checker)
        self.assertEqual("blocked", checked["status"], checked)
        self.assertEqual({"fix.ac-1", "fix.extra-runtime"}, set(checked["criterion_ids"]))
        author = gate_repair_script("plan-gap-author")
        base_matrix = workflow.history(self.run / "api")[-1][2]["matrix_path"]
        matrix_code = '''rows = evidence / "rows.json"
rows.write_text(json.dumps([{"criterion_id": "fix.extra-runtime", "implementation": "source.txt", "assertion": "correct behavior",
    "status": "unverified", "reason": "independent check pending", "runs": []REPLACEMENT}]))
matrix = call("matrix", str(rows), "--base", BASE_MATRIX).split("matrix: ", 1)[1]
'''.replace("BASE_MATRIX", repr(base_matrix)).replace(
            "REPLACEMENT", ', "replaces_evidence_paths": []' if missing_before_review else "")
        author = author.replace('answer = json.dumps({"status":"done", "capsule":str(draft)})',
                                matrix_code + 'answer = json.dumps({"status":"done", "capsule":str(draft), "matrix":matrix})')
        self.executable.write_text(author)
        result = self.finish_step(gate_repair, kind="plan-gap")
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("fixed\n", self.source.read_text())
        dispatch = json.loads((self.run / "operations" / (result["phase_id"] + "-dispatch.json")).read_text())
        self.assertIn("EFFECTIVE_CRITERIA", dispatch["prompt"])
        self.assertIn("fix.extra-runtime", dispatch["prompt"])
        self.assertIn("updated matrix", dispatch["prompt"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        if add_later:
            current = workflow.validate_history(self.contract, "api")
            later = copy.deepcopy(criterion)
            later.update(id="fix.later", requirement="Retain an additional behavior", verification="Exercise the behavior")
            second = {**approval, "previous_amendment_sha256": registered["sha256"],
                      "previous_states": {"api": {"path": current["state_path"], "sha256": current["state_sha256"],
                                                   "history_sha256": current["history_sha256"]}},
                      "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [later]}
            registered_later = workflow.register_fix_amendment(self.contract, second)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            registration = Path(registered_later["state_path"])
            original = registration.read_bytes()
            forged = json.loads(original)
            forged["review_fix_count"] += 1
            registration.write_text(json.dumps(forged))
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
            registration.write_bytes(original)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            row = {"criterion_id": "fix.later", "implementation": "source.txt", "assertion": "correct behavior",
                   "reason": "Inspected the source"}
            answer = json.dumps({"rows": [row]})
            self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                + repr([{"type": "thread.started", "thread_id": "matrix-author"},
                        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                        {"type": "turn.completed", "usage": {}}]) + ': print(json.dumps(e))\n')
            refresh = gate_repair.load("autonomous_matrix_refresh")
            mapping = self.finish_step(refresh)
            self.assertEqual("ready", mapping["status"], mapping)
            ready = self.finish_step(gate_repair, matrix_refresh=mapping)
            self.assertEqual("pre-review-passed", ready["status"], ready)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            return

        # A fresh review and gates must precede a new independent assessment of
        # both the repaired requirement and the later approved addition.
        original_proof = self.evidence("fix.ac-1")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests"), original_proof])
        self.move("reviewed", review_path=self.review())
        gate = {"status": "running"}
        deadline = time.monotonic() + 180
        while gate["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            gate = gate_repair.gates.advance(self.project, self.contract, "api")
            time.sleep(.02)
        self.assertEqual("gates-passed", gate["status"], gate)
        state_path = workflow.history(self.run / "api")[-1][1]
        checks, rows = [], [{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                           "reason": "The original behavior is fixed", "evidence_paths": [original_proof]}]
        for item in (criterion,):
            entry = {"criterion_id": item["id"], "reason": "Exercise the repaired behavior", "argv": [sys.executable,
                     "-c", "from pathlib import Path; assert Path('source.txt').read_text() == 'fixed\\n'"]}
            checks.append(entry)
            _, evidence_dir, _, _ = execution.parameters(Path(self.contract), "api", workflow.sha(state_path), entry)
            rows.append({"criterion_id": item["id"], "implementation": "met", "verification": "verified",
                         "reason": "The amended behavior was checked", "evidence_paths": [str(evidence_dir / "evidence.json")]})
        proposal = json.dumps({"checks": checks})
        assessment = json.dumps({"requirements_match": True, "criteria": rows})
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(proposal) + ' if "propose one executable argv" in prompt else ' + repr(assessment) + '\n'
            'for item in [{"type":"thread.started","thread_id":"fresh-checker-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(item))\n')
        result = self.finish_step(checker)
        self.assertEqual("verified", result["status"], result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_amendment_is_repaired_and_independently_verified(self):
        self.exercise_repair(False)

    def test_unimplemented_mapping_is_repaired_and_independently_verified(self):
        self.exercise_repair(False, missing_before_review=True)

    def test_later_amendment_preserves_historical_repair_audit(self):
        self.exercise_repair(True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AmendmentPlanGapRealTests("test_failed_amendment_is_repaired_and_independently_verified"),
                               AmendmentPlanGapRealTests("test_later_amendment_preserves_historical_repair_audit"),
                               AmendmentPlanGapRealTests("test_unimplemented_mapping_is_repaired_and_independently_verified")])

"""A new approved requirement reopens an otherwise verified fix without fabricating edits."""

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import unittest

from test_agent_assessment import AgentAssessmentTests, auto, workflow
from autonomous_schedule_fixtures import schedule


class VerifiedFixAmendmentRecheckTests(AgentAssessmentTests):
    def test_scheduler_reopens_a_verified_fix_after_a_later_addition(self):
        self.set_response([self.row()])
        deadline, result = time.monotonic() + 120, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", result["status"], result)
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.later", requirement="Retain the added behavior", verification="Check the added result")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        value = schedule.workflow.contract(self.contract)
        result = schedule._step(self.project, self.run / "contract.json", value, "codex", str(self.executable),
                                datetime.now(timezone.utc) + timedelta(minutes=10))
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(["fix.later"], result["criterion_ids"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual("amendment-recheck", event["action"])
        self.assertEqual(0, event["review_fix_count"])
        self.assertNotIn("assessment_path", event)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        state_path = workflow.history(self.run / "api")[-1][1]
        original = state_path.read_bytes()
        forged = json.loads(original)
        forged["amendment_recheck"]["criterion_ids"] = ["invented"]
        state_path.write_text(json.dumps(forged))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        state_path.write_bytes(original)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        mapping = {"rows": [{"criterion_id": "fix.later", "implementation": "source.txt",
                              "assertion": "correct output", "reason": "inspected source"}]}
        self.set_response(mapping)
        refresh = auto.load("autonomous_matrix_refresh")
        deadline, updated = time.monotonic() + 120, {"status": "running"}
        while updated["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            updated = refresh.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", updated["status"], updated)
        self.move("pre-review-passed", matrix_path=updated["matrix_path"], matrix_refresh_phase_id=updated["phase_id"],
                  pre_review_evidence_paths=[self.evidence("early.tests"), self.proof])
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        state_path = workflow.history(self.run / "api")[-1][1]
        entry = {"criterion_id": "fix.later", "reason": "Exercise the added behavior", "argv": [sys.executable, "-c",
                 "from pathlib import Path; assert Path('source.txt').read_text() == 'after\\n'"]}
        execution = auto.load("autonomous_amendment_execution")
        _, evidence_dir, _, _ = execution.parameters(Path(self.contract), "api", workflow.sha(state_path), entry)
        rows = [self.row(), {"criterion_id": "fix.later", "implementation": "met", "verification": "verified",
                             "reason": "Executed the added check", "evidence_paths": [str(evidence_dir / "evidence.json")]}]
        proposal, assessment = json.dumps({"checks": [entry]}), json.dumps({"requirements_match": True, "criteria": rows})
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(proposal) + ' if "propose one executable argv" in prompt else ' + repr(assessment) + '\n'
            'for item in [{"type":"thread.started","thread_id":"fresh-checker"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(item))\n')
        deadline, checked = time.monotonic() + 180, {"status": "running"}
        while checked["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            checked = auto.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", checked["status"], checked)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([VerifiedFixAmendmentRecheckTests(
        "test_scheduler_reopens_a_verified_fix_after_a_later_addition")])

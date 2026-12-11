"""Requirement-check proposals recover a failed pre-intent worker."""

import copy
from datetime import datetime, timezone
import hashlib
import json
import sys
import time
import unittest
from unittest.mock import patch

from test_autonomous_fix_amendment_real import AutonomousFixAmendmentTests, auto, workflow


class ProbePreintentRetryTests(AutonomousFixAmendmentTests):
    def test_proposal_retries_failed_preintent_worker(self):
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.added", requirement="Keep runtime behavior", verification="Check behavior")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        entry = {"criterion_id": "fix.added", "reason": "Exercise behavior", "argv": [sys.executable, "-c", "pass"]}
        self.set_response({"checks": [entry]})
        probe = auto.load("autonomous_amendment_probe")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(probe.phase.agent_operation, "start", return_value=None):
            first = probe.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("proposal failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = probe.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual([entry], result["checks"])
        with self.assertRaisesRegex(ValueError, "already been retired"):
            probe.journal.start_worker(operations, identifier, task["argv"], self.project, task["prompt"],
                                        locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("changed")
        with self.assertRaisesRegex(ValueError, "retry evidence changed"):
            probe.advance(*args, verify_models=False, observe_only=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([ProbePreintentRetryTests("test_proposal_retries_failed_preintent_worker")])

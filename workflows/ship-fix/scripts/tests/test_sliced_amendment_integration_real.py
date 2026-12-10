"""A later approved fix requirement survives actual slice integration and audit."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import (AutomaticTwoSliceTests, auto, combined_host_script,
                                                  slice_accept, slice_checks, slice_review, workflow)


class SlicedAmendmentIntegrationRealTests(AutomaticTwoSliceTests):
    def test_amendment_before_integration_is_unverified_and_auditable(self):
        self.prepare_run(check_code="print('slice check passed')", gate_code="print('gate passed')", checker=True)
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.added", requirement="New approved requirement", verification="Independently inspect")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition", "approved_at": datetime.now(timezone.utc).isoformat(),
                    "criteria": [criterion]}
        registered = workflow.register_fix_amendment(self.contract, approval)
        self.executable.write_text(combined_host_script())
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_sliced_amendment_schedule", path)
        scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scheduler)
        selection, _, _, _, _, gate = scheduler.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline, result = time.monotonic() + 1800, {"status": "running"}
        with patch.object(scheduler, "slice_components", return_value=components), \
             patch.object(auto.implementation.review, "ensure_models"), \
             patch.object(slice_review.repository_review, "ensure_models"):
            while time.monotonic() < deadline:
                result = scheduler.step(*args)
                if result.get("status") == "implemented" and result.get("gate_path"):
                    break
                if result.get("status") == "blocked":
                    self.fail(str(result))
                time.sleep(.1)
        self.assertEqual("implemented", result["status"], result)
        matrix = json.loads(Path(result["matrix_path"]).read_text())
        row = next(row for row in matrix["criteria"] if row["criterion_id"] == "fix.added")
        self.assertEqual("unverified", row["status"])
        self.assertEqual([], row["evidence_paths"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        saved_matrix = Path(result["matrix_path"]).read_bytes()
        audit = workflow.validate_history(self.contract, "api")
        later = copy.deepcopy(criterion)
        later.update(id="fix.later", requirement="Another approved requirement")
        second = {**approval, "previous_amendment_sha256": registered["sha256"],
                  "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                               "history_sha256": audit["history_sha256"]}},
                  "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [later]}
        workflow.register_fix_amendment(self.contract, second)
        self.assertEqual(saved_matrix, Path(result["matrix_path"]).read_bytes())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedAmendmentIntegrationRealTests(
        "test_amendment_before_integration_is_unverified_and_auditable")])

"""A failed slice check after launch recovery reaches its original author."""

import json
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, slice_checks, workflow


class SliceCheckPreintentRepairTests(AutonomousSliceImplementationTests):
    def exercise_repair(self, *, after_real_failure=False):
        original_prepare = self.prepare_run
        original_start = slice_checks.journal.start_worker
        first = {}
        def prepare(*args, **kwargs):
            kwargs["technical_retries"] = 2 if after_real_failure else 1
            prepared = original_prepare(*args, **kwargs)
            # Start both the failed launch and its retry under the same
            # controller identity that later observes the failed check.
            self.enterContext(workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)))
            return prepared
        def fail_once(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            if (not first and identifier.startswith("auto-slice-pre-review-")
                    and (not after_real_failure or identifier.endswith("-retry-1"))):
                first["id"] = identifier
                launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                          "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract}
                binding = workflow.state.controller_binding.current()
                if binding is not None:
                    record = slice_checks.journal.worker_binding_record(identifier, binding)
                    slice_checks.journal.publish(directory / (identifier + "-worker-binding.json"), record)
                    launch["worker_binding_sha256"] = slice_checks.journal.worker_binding_record_hash(record)
                if deadline is not None:
                    launch["deadline"] = deadline
                (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
                (directory / (identifier + "-worker-stderr")).write_text("slice worker failed before intent")
                return None
            return original_start(directory, identifier, argv, cwd, stdin=stdin, locks=locks,
                                  policy_contract=policy_contract, deadline=deadline)
        with patch.object(self, "prepare_run", side_effect=prepare), \
             patch.object(slice_checks.journal, "start_worker", side_effect=fail_once):
            self.test_slice_gate_repair_runs_author_and_rechecks_slice()
        self.assertTrue(first["id"].startswith("auto-slice-pre-review-"))
        (self.run / "operations" / (first["id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_failed_slice_check_after_launch_retry_is_repaired(self):
        self.exercise_repair()

    def test_slice_repair_audits_failed_check_then_failed_launch(self):
        self.exercise_repair(after_real_failure=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceCheckPreintentRepairTests("test_failed_slice_check_after_launch_retry_is_repaired"),
                               SliceCheckPreintentRepairTests("test_slice_repair_audits_failed_check_then_failed_launch")])

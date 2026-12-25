"""Decide amendment-check retries from observed process states."""

import copy
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[2] / "lib/autonomous_amendment_execution.py"
spec = importlib.util.spec_from_file_location("amendment_execution_unit", path)
execution = importlib.util.module_from_spec(spec)
spec.loader.exec_module(execution)


class AmendmentExecutionUnitTests(unittest.TestCase):
    def setUp(self):
        self.project = Path("/project")
        self.contract = "/run/contract.json"
        guard = patch.object(execution.runtime, "guard")
        self.addCleanup(guard.stop)
        guard.start()
        fresh = patch.object(execution.workflow, "fresh")
        self.addCleanup(fresh.stop)
        self.fresh = fresh.start()

    def test_execution_retries_only_observed_technical_failures(self):
        value = {"autonomy": {"technical_retries": 1}}
        previous = {"source_manifest": "/run/source.json", "scope": ["source.txt"]}
        state_hash = "a" * 64
        entry = {"criterion_id": "fix.extra-runtime", "argv": [sys.executable, "-c", "pass"], "reason": "Check"}
        checkpoint = {"source": {}, "baselines": {}}
        identifier, _, _, argv = execution.parameters(Path(self.contract), "api", state_hash, entry, checkpoint=checkpoint)
        locks = []
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": None,
                  "locks": locks, "policy_contract": self.contract}
        failed = {"status": "finished", "intent": intent, "result": {"exit_code": None}}
        task_exists = lambda path: path.name == identifier + "-amendment-task.json"
        with patch.object(execution.journal, "inspect", side_effect=[failed, {"status": "absent"}]), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             patch.object(execution.protection, "verify", return_value=[]):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), value, "api",
                previous, state_hash, entry, locks)
        self.assertEqual((1, None), (attempt, stopped))
        self.fresh.assert_called_once_with(value, "api", "/run/source.json", ["source.txt"], [])
        uncertain = {"status": "uncertain", "intent": intent, "process": {"status": "unconfirmed"}}
        with patch.object(execution.journal, "inspect", return_value=uncertain), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), value, "api",
                previous, state_hash, entry, locks)
        self.assertEqual((0, None), (attempt, stopped))
        limited = copy.deepcopy(value)
        limited["autonomy"]["technical_retries"] = 0
        with patch.object(execution.journal, "inspect", return_value=failed), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             patch.object(execution.protection, "verify", return_value=[]):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), limited, "api",
                previous, state_hash, entry, locks)
        self.assertEqual(0, attempt)
        self.assertEqual("blocked", stopped["status"])
        forged = {**failed, "intent": {**intent, "argv": ["unexpected"]}}
        with patch.object(execution.journal, "inspect", return_value=forged), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             self.assertRaises(ValueError):
            execution.select_attempt(self.project, Path(self.contract), value, "api",
                                     previous, state_hash, entry, locks)
        with patch.object(execution.journal, "inspect", return_value=failed), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": {"source": {"changed": True}, "baselines": {}}}, "hash")), \
             self.assertRaises(ValueError):
            execution.select_attempt(self.project, Path(self.contract), value, "api",
                                     previous, state_hash, entry, locks)
        self.assertTrue(identifier.startswith("auto-amendment-check-"))

    def test_unconfirmed_handoff_does_not_consume_a_retry(self):
        value = {"autonomy": {"technical_retries": 1}}
        previous = {"source_manifest": "/run/source.json", "scope": ["source.txt"]}
        entry = {"criterion_id": "fix.extra-runtime", "argv": [sys.executable, "-c", "pass"], "reason": "Check"}
        unverified = {"status": "uncertain", "binding_status": "unverified", "binding_reason": "handoff missing"}
        with patch.object(execution.journal, "inspect_current", return_value=unverified) as inspect, \
             patch.object(execution.probe.phase, "artifact_exists", return_value=False):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), value, "api",
                previous, "a" * 64, entry, [])
        self.assertEqual(0, attempt)
        self.assertEqual(("blocked", "handoff missing"), (stopped["status"], stopped["reason"]))
        inspect.assert_called_once()
        self.fresh.assert_not_called()

"""A pre-intent worker retry retains and checks its real launch evidence."""

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest


LIB = Path(__file__).resolve().parents[2] / "lib"
def load(name):
    spec = importlib.util.spec_from_file_location("matrix_retry_test_" + name, LIB / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retry = load("matrix_refresh_retry")
journal = load("operation_journal")


class MatrixRefreshRetryTests(unittest.TestCase):
    def test_retry_rejects_changed_diagnostic_or_unconfirmed_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "operations").mkdir()
            (root / "telemetry").mkdir()
            contract = root / "contract.json"
            marker, diagnostic, task, start, launch = retry.paths(contract, "attempt")
            task_data = {"argv": ["agent"], "cwd": str(root), "prompt": "prompt", "locks": [],
                         "contract_path": str(contract)}
            task.write_text(json.dumps(task_data))
            start.write_text("{}")
            launch.write_text(json.dumps({"schema_version": 1, "id": "attempt", "argv": ["agent"],
                "cwd": str(root), "stdin_sha256": hashlib.sha256(b"prompt").hexdigest(), "locks": [],
                "policy_contract": str(contract)}))
            diagnostic.write_text("worker failed before intent")
            workflow = SimpleNamespace(guard_path=lambda path, value: path)
            decision = retry.decision(contract, {}, "attempt", "state-hash", workflow=workflow, journal=journal)
            marker.write_text(json.dumps(decision))
            agent = SimpleNamespace(inspect=lambda directory, identifier: {"status": "absent"})
            self.assertEqual(5, len(retry.validate(contract, {}, "attempt", "state-hash", workflow=workflow,
                                                   journal=journal, agent=agent)))
            diagnostic.write_text("changed")
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                retry.validate(contract, {}, "attempt", "state-hash", workflow=workflow, journal=journal, agent=agent)
            diagnostic.write_text("worker failed before intent")
            agent.inspect = lambda directory, identifier: {"status": "running"}
            with self.assertRaises(BlockingIOError):
                retry.validate(contract, {}, "attempt", "state-hash", workflow=workflow, journal=journal, agent=agent)
            self.assertEqual(5, len(retry.validate(contract, {}, "attempt", "state-hash", workflow=workflow,
                                                   journal=journal, agent=agent, live=False)))
            agent.inspect = lambda directory, identifier: {"status": "uncertain"}
            with self.assertRaisesRegex(ValueError, "confirmed absent"):
                retry.validate(contract, {}, "attempt", "state-hash", workflow=workflow, journal=journal, agent=agent)

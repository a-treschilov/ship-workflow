"""An interrupted direct check needs a bound, confirmed guardian exit."""

import importlib.util
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("ship_test_direct_check_boundary",
    Path(__file__).resolve().parents[2] / "lib" / "direct_check_boundary.py")
boundary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boundary)


class DirectCheckBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.contract = Path("/run/contract.json")
        self.identifier = "auto-gates-abcdef"
        self.output = "/run/gates/repo/" + self.identifier
        self.ops = self.contract.parent / "operations"
        self.task = self.ops / (self.identifier + "-gate-task.json")
        self.intent = self.ops / (self.identifier + "-intent.json")
        self.process = self.ops / (self.identifier + "-process.json")
        self.end = self.ops / (self.identifier + "-process-end.json")
        argv = ["python3", "--contract", str(self.contract), "--repo", "repo", "--out-dir", self.output]
        task = {"id": self.identifier, "contract_path": str(self.contract), "argv": argv, "cwd": "/project", "locks": []}
        intent = {"argv": argv, "cwd": "/project", "locks": [], "policy_contract": str(self.contract)}
        process = {"id": self.identifier, "group": 123, "intent_sha256": "intent-hash"}
        end = {"id": self.identifier, "group": 123, "start_sha256": "process-hash"}
        self.files = {str(self.task): task, str(self.intent): intent, str(self.process): process, str(self.end): end}
        self.workflow = SimpleNamespace(guard_path=Mock(), guarded_exists=lambda path, value: str(path) in self.files,
            guarded_load=lambda path, value: self.files[str(path)],
            guarded_sha=lambda path, value: "process-hash" if Path(path) == self.process else "intent-hash")
        self.journal = SimpleNamespace(inspect=Mock(return_value={"status": "uncertain", "process": {"status": "exited"}}))

    def test_only_bound_guardian_exit_settles_interrupted_check(self):
        end = self.files.pop(str(self.end))
        with patch.object(boundary.os, "getpgrp", return_value=123):
            origin = boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow)
        self.assertIsNotNone(origin)
        self.files[str(self.end)] = end
        start = {"origin": origin, "out_dir": self.output}
        self.assertTrue(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))
        self.journal.inspect.return_value = {"status": "uncertain", "process": {"status": "unconfirmed"}}
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))
        self.journal.inspect.return_value = {"status": "finished"}
        self.files[str(self.end)]["group"] = 999
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))

    def test_unbound_process_is_never_assumed_settled(self):
        with patch.object(boundary.os, "getpgrp", return_value=123):
            self.assertIsNone(boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow))
        self.files.pop(str(self.end))
        with patch.object(boundary.os, "getpgrp", return_value=999):
            self.assertIsNone(boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow))
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"out_dir": self.output},
                                                 workflow=self.workflow, journal=self.journal))

    def test_author_guardian_settles_only_its_bound_task_and_process(self):
        identifier = "auto-author-abc"
        task_path = self.ops / (identifier + "-task.json")
        intent_path = self.ops / (identifier + "-intent.json")
        process_path = self.ops / (identifier + "-process.json")
        end_path = self.ops / (identifier + "-process-end.json")
        phase_path = self.contract.parent / "telemetry" / (identifier + "-start.json")
        task = {"role": "implementer", "contract_path": str(self.contract), "phase_start_path": str(phase_path),
                "argv": ["agent"], "cwd": "/project", "locks": ["repo"], "prompt": "do work"}
        self.files.update({str(task_path): task, str(phase_path): {"repo": "repo"},
            str(intent_path): {"id": identifier, "policy_contract": str(self.contract), "argv": task["argv"],
                "cwd": task["cwd"], "locks": task["locks"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest()},
            str(process_path): {"id": identifier, "group": 123, "intent_sha256": "intent-hash"}})
        self.workflow.guarded_names = lambda directory, value: [process_path.name]
        self.workflow._load_internal = lambda name: SimpleNamespace(load_task=lambda *args, **kwargs: task)
        self.workflow.require = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
        self.workflow.guarded_sha = lambda path, value: ("process-hash" if Path(path) == process_path else
                                                        "task-hash" if Path(path) == task_path else "intent-hash")
        with patch.object(boundary.os, "getpgrp", return_value=123):
            origin = boundary.author_origin(self.contract, {}, "repo", workflow=self.workflow)
        self.assertEqual("author", origin["kind"])
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                  workflow=self.workflow, journal=self.journal))
        self.files[str(end_path)] = {"id": identifier, "group": 123, "start_sha256": "process-hash"}
        self.assertTrue(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                 workflow=self.workflow, journal=self.journal))
        self.files[str(intent_path)]["stdin_sha256"] = "different"
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                  workflow=self.workflow, journal=self.journal))


if __name__ == "__main__":
    unittest.main()

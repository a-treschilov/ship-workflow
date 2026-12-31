"""A slice author should retry when its worker failed before recording intent."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, author_script, auto, workflow


class SliceAuthorPreintentTests(AutonomousSliceImplementationTests):
    def failed_launch(self, *, technical_retries=1):
        args, _ = self.prepare_run(technical_retries=technical_retries, complete_inventory=True, full_repair_policy=True)
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice worker failed before intent")
        return args, identifier

    def test_preintent_failure_retries_and_seals_history(self):
        args, identifier = self.failed_launch()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        diagnostic = self.run / "operations" / (identifier + "-worker-stderr")
        diagnostic.write_text("changed diagnostic")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_user_source_change_prevents_retirement(self):
        args, identifier = self.failed_launch()
        user_file = self.repo / "a.txt"
        user_file.write_text("new user work\n")
        result = self.run_step(auto, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("new user work\n", user_file.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-slice-author-retired.json")).exists())

    def test_preintent_respects_retry_budget(self):
        installed = self.project / ".agents/workflows/ship-fix"
        source = installed.resolve()
        installed.unlink()
        shutil.copytree(source, installed, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
        args, identifier = self.failed_launch(technical_retries=0)
        result = self.run_step(auto, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Slice implementation technical retries exhausted", result["reason"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-worker-stderr")), result["diagnostic_path"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-slice-author-retired.json")),
                         result["evidence_paths"]["retirement"])
        self.assertIn(result["diagnostic_path"], result["evidence_paths"]["supporting"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))
        source = self.project / ".agents/workflows/ship-fix/lib/autonomous_supervisor.py"
        spec = importlib.util.spec_from_file_location("ship_test_retired_supervisor", source)
        supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(supervisor)
        operations = self.run / "operations"
        saved = {**result, "repo": "api", "slice_id": "a", "stage": "slice-implement"}
        with workflow.state.open_directory(operations) as parent:
            descriptor = supervisor.lock_file(parent, "supervisor.lock")
            os.close(descriptor)
            supervisor.atomic_status(parent, operations, self.contract, saved)
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                   "status", "--contract", self.contract]
        observed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, observed.returncode, observed.stderr)
        status = json.loads(observed.stdout)
        diagnostic = status["diagnosis"]
        self.assertEqual(("slice-implement", "api", "a", identifier),
                         tuple(diagnostic[key] for key in ("stage", "repo", "slice_id", "operation")))
        self.assertEqual(result["diagnostic_path"], diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual(result["evidence_paths"], diagnostic["evidence"]["evidence_paths"])
        self.assertEqual({"used": 0, "limit": 0, "remaining": 0}, diagnostic["budgets"]["technical_retries"])
        self.assertEqual("uncertain", status["status"], status)
        self.assertTrue(status["reconciliation_required"])
        self.assertEqual("observe", diagnostic["next_action"])
        wrapped = supervisor.load("status_diagnosis").attach({"status": "running", "last_result": saved})["diagnosis"]
        self.assertEqual(result["evidence_paths"], wrapped["evidence"]["evidence_paths"])
        self.assertEqual("observe", wrapped["next_action"])
        # Journal completed bootstrap responses pointing at this controller,
        # then exercise legacy, receipt-bound and inherited-policy projections.
        bootstrap_project = self.root
        repositories = [{"id": "api", "path": str(self.repo)}]
        started = datetime.now(timezone.utc) - timedelta(minutes=1)
        bootstrap = supervisor.load("autonomous_bootstrap")
        journal = bootstrap.journal
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = journal.repository_locks.paths([str(bootstrap_project)], write=False)
        for token, protocol, restricted in (("a", None, False), ("b", 1, False), ("c", 1, True)):
            with self.subTest(protocol=protocol, restricted=restricted):
                directory = bootstrap_project / "plans/.bootstrap-operations" / (token * 64)
                directory.mkdir(parents=True)
                inherited = ({"repo_paths": {"run": str(self.run)},
                              "read_excludes": {"run": ["operations/" + identifier + "-stderr"]}}
                             if restricted else None)
                policy = {"read_excludes": {}, "inherited_read_policy": inherited}
                config = {"schema_version": 1, "project": str(bootstrap_project), "workflow": "fix", "run_dir": str(self.run),
                          "request": "Fixture request", "authorization": "Fixture authorization", "approved_at": started.isoformat(),
                          "repositories": repositories, "read_policy": policy, "plan_path": None, "context_sha256": "0" * 64,
                          "host": "codex", "executable": str(self.executable), "bootstrap_started_at": started.isoformat(),
                          "bootstrap_deadline_at": (started + timedelta(days=1)).isoformat()}
                if protocol is not None:
                    config["target_receipt_protocol"] = protocol
                journal.publish(directory / "bootstrap-config.json", config)
                payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
                def finish_bootstrap(_argv, _cwd, _stdin, out, _err, _locks, _fds, _parent, _identifier,
                                     _intent_sha, _policy, _deadline):
                    response = {"status": "running", "contract_path": self.contract}
                    if protocol is None:
                        output = json.dumps(response)
                    else:
                        receipt = {"schema_version": 1, "event": "bootstrap-target",
                                   "config_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                                   "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                                   "preparation_status": "existing-run"}
                        output = json.dumps(receipt) + "\n" + json.dumps(response) + "\n"
                    out.write(output.encode())
                    return {"exit_code": 0, "error": None}
                with patch.object(journal, "run_process", side_effect=finish_bootstrap):
                    self.assertEqual("finished", journal.execute(directory, "bootstrap-1", argv, str(bootstrap_project), payload,
                                                                  locks=locks, deadline=config["bootstrap_deadline_at"])["status"])
                auto_command = [sys.executable, "-I", "-B", str(self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"), "auto-status",
                                "--bootstrap-dir", str(directory), "--repositories", json.dumps(repositories),
                                "--read-policy", json.dumps(policy)]
                auto_result = subprocess.run(auto_command, cwd=bootstrap_project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, auto_result.returncode, auto_result.stderr)
                auto_status = json.loads(auto_result.stdout)
                self.assertEqual("uncertain", auto_status["status"], auto_status)
                self.assertTrue(auto_status["reconciliation_required"])
                self.assertEqual(("slice-implement", "api", "a", identifier),
                                 tuple(auto_status["diagnosis"][key] for key in ("stage", "repo", "slice_id", "operation")))
                self.assertEqual(result["reason"], auto_status["diagnosis"]["operation_reason"])
                self.assertEqual(result["diagnostic_path"], auto_status["diagnosis"]["evidence"]["diagnostic_path"])
                self.assertEqual(result["evidence_paths"], auto_status["diagnosis"]["evidence"]["evidence_paths"])
                self.assertEqual({"used": 0, "limit": 0, "remaining": 0}, auto_status["diagnosis"]["budgets"]["technical_retries"])
                self.assertEqual("observe", auto_status["diagnosis"]["next_action"])
                if restricted:
                    self.assertIn("read_excludes", auto_status["diagnosis"]["operation_error"])

    def test_user_source_change_after_retirement_stops_retry(self):
        args, identifier = self.failed_launch()
        result = auto.advance(*args)
        self.assertEqual("running", result["status"], result)
        marker = self.run / "operations" / (identifier + "-slice-author-retired.json")
        self.assertTrue(marker.exists())
        user_file = self.repo / "a.txt"
        user_file.write_text("user work after retirement\n")
        with self.assertRaises(ValueError):
            auto.advance(*args)
        self.assertEqual("user work after retirement\n", user_file.read_text())

    def test_git_slice_retry_preserves_ignored_user_file(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        (self.repo / ".gitignore").write_text("user.log\n")
        git("add", "--", "a.txt", "b.txt", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        user_file = self.repo / "user.log"
        user_file.write_text("keep this work\n")
        args, _ = self.failed_launch()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("keep this work\n", user_file.read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_preintent_then_partial_failure_retains_both_attempts(self):
        args, _ = self.failed_launch(technical_retries=2)
        marker = self.project / "failed-slice-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n',
                                    first + 'call("begin-edit","a.txt")\n', 1))
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_partial_failure_then_preintent_retains_both_attempts(self):
        args, _ = self.prepare_run(technical_retries=2, complete_inventory=True, full_repair_policy=True)
        marker = self.project / "failed-slice-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n',
                                    first + 'call("begin-edit","a.txt")\n', 1))
        actual_start = auto.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 180
        with patch.object(auto.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = auto.advance(*args)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.05)
            else:
                self.fail("Slice retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice retry failed before intent")
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_retry_preserves_accepted_predecessor(self):
        args = self.prepare_second_slice()
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("dependent slice failed before intent")
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        self.assertEqual("b1\n", (self.repo / "b.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceAuthorPreintentTests(name) for name in (
        "test_preintent_failure_retries_and_seals_history", "test_user_source_change_prevents_retirement",
        "test_preintent_respects_retry_budget", "test_git_slice_retry_preserves_ignored_user_file",
        "test_preintent_then_partial_failure_retains_both_attempts",
        "test_partial_failure_then_preintent_retains_both_attempts", "test_user_source_change_after_retirement_stops_retry",
        "test_retry_preserves_accepted_predecessor"))

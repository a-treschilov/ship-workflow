"""Detached bootstrap retries only confirmed pre-intent worker failures."""

from datetime import timedelta
import fcntl
import hashlib
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from autonomous_schedule_fixtures import AutonomousScheduleFixture, bootstrap, supervisor


class BootstrapPreintentRetryTests(AutonomousScheduleFixture, unittest.TestCase):
    def args(self):
        run = self.project / "plans/.fix-runs/automatic"
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        return (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), repositories, policy, "codex", str(self.executable))

    def test_invalid_deadline_keeps_live_operation_observable(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = json.loads(path.read_text())
        config["bootstrap_deadline_at"] = "invalid"
        path.write_text(json.dumps(config))
        for observed, action in (({"status": "running"}, "observe"),
                                 ({"status": "uncertain", "process": {"status": "unconfirmed"}}, "observe"),
                                 ({"status": "absent"}, "inspect-evidence")):
            with self.subTest(observed=observed), patch.object(bootstrap.journal, "inspect", return_value=observed):
                status = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(status)["diagnosis"]
                self.assertEqual(action, diagnostic["next_action"])
                self.assertIn("deadline_error", diagnostic)

    def test_invalid_deadline_observes_real_held_bootstrap_lock(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = json.loads(path.read_text())
        with (directory / "bootstrap-2.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        with (directory / "bootstrap-1.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        (directory / "bootstrap-1-intent.json").write_text("{")
        with (directory / "bootstrap-2.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("bootstrap-2", diagnostic["operation"])
        self.assertEqual("bootstrap-1", diagnostic["evidence"]["unresolved_operations"][0]["operation"])

    def test_invalid_binding_rejoins_controller_only_from_bound_response(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        original = json.loads(config_path.read_text())
        payload = json.dumps(original, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": locks, "policy_contract": None, "deadline": original["bootstrap_deadline_at"]}
        raw = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        config_path.write_text(json.dumps({**original, "bootstrap_deadline_at": "invalid"}))
        for controller_status, action in (("running", "observe"), ("completed", "none")):
            current = {"status": controller_status, "contract_path": str(args[2] / "contract.json")}
            with self.subTest(controller_status=controller_status), \
                 patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
                 patch.object(bootstrap, "controller_result", return_value=current) as controller:
                result = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
                self.assertEqual(controller_status, result["status"])
                self.assertEqual(action, diagnostic["next_action"])
                self.assertIn("deadline_audit_error", diagnostic)
                controller.assert_called_once()
        observed["intent"] = {**intent, "stdin_sha256": "0" * 64}
        with patch.object(bootstrap.journal, "inspect", return_value=observed), \
             patch.object(bootstrap, "controller_result") as controller:
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        controller.assert_not_called()
        observed["intent"] = intent
        def earlier_finished_later_running(_, identifier):
            return observed if identifier == "bootstrap-1" else {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=earlier_finished_later_running), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        def earlier_finished_later_unverified(_, identifier):
            if identifier == "bootstrap-1":
                return observed
            if identifier == "bootstrap-2":
                return {"status": "uncertain", "process": {"status": "exited"}}
            return {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=earlier_finished_later_unverified), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-2", result["unresolved_operations"][0]["operation"])

        def malformed_earlier_later_running(_, identifier):
            if identifier == "bootstrap-1":
                raise ValueError("malformed operation evidence")
            return {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=malformed_earlier_later_running):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertIn("malformed operation evidence", result["unresolved_operations"][0]["error"])
        def uncertain_earlier_later_running(_, identifier):
            if identifier == "bootstrap-1":
                return {"status": "uncertain", "process": {"status": "unconfirmed"}}
            return {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=uncertain_earlier_later_running):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        with patch.object(bootstrap.journal, "inspect", side_effect=ValueError("malformed operation evidence")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertIn("malformed operation evidence", result["unresolved_operations"][0]["error"])
        shifted = {**original, "bootstrap_started_at": (bootstrap.journal.parse_deadline(original["bootstrap_started_at"]) - timedelta(hours=1)).isoformat(),
                   "bootstrap_deadline_at": (bootstrap.journal.parse_deadline(original["bootstrap_deadline_at"]) - timedelta(hours=1)).isoformat()}
        config_path.write_text(json.dumps(shifted))
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("completed", result["status"])
        self.assertIn("deadline_audit_error", result)
        self.assertEqual(result, resumed)
        failed = {**observed, "result": {**observed["result"], "exit_code": 1}}
        (directory / "bootstrap-2-stdout").write_bytes(raw)
        def failed_then_completed(_, identifier):
            return failed if identifier == "bootstrap-1" else observed if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_completed), \
             patch.object(bootstrap, "controller_result", return_value={"status": "running"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        launch = directory / "bootstrap-3-worker-request.json"
        launch.write_text("{}")
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_completed), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])

    def test_invalid_binding_audits_real_retry_artifacts(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        config = json.loads(config_path.read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        response = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        for number, exit_code, stdout in ((1, 1, b"failed"), (2, 0, response)):
            identifier = "bootstrap-" + str(number)
            intent_path = directory / (identifier + "-intent.json")
            bootstrap.journal.publish(intent_path, {"schema_version": 1, "id": identifier, "argv": argv,
                "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
            (directory / (identifier + "-stdout")).write_bytes(stdout)
            (directory / (identifier + "-stderr")).write_bytes(b"")
            bootstrap.journal.publish(directory / (identifier + "-result.json"), {
                "schema_version": 1, "id": identifier, "intent_sha256": bootstrap.journal.file_sha256(intent_path),
                "exit_code": exit_code, "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
                "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        with (directory / "bootstrap-3.lock").open("w") as held, \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-3", result["phase_id"])
        self.assertEqual(result, resumed)
        first_result = directory / "bootstrap-1-result.json"
        saved_result = first_result.read_bytes()
        first_result.unlink()
        first_output = json.dumps({"status": "running", "contract_path": str(args[2].parent / "other/contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(first_output)
        process_path = directory / "bootstrap-1-process.json"
        bootstrap.journal.publish(process_path, {"schema_version": 1, "id": "bootstrap-1", "group": 123,
            "intent_sha256": bootstrap.journal.file_sha256(directory / "bootstrap-1-intent.json")})
        end_path = directory / "bootstrap-1-process-end.json"
        bootstrap.journal.publish(end_path, {"schema_version": 1, "id": "bootstrap-1", "group": 123,
            "start_sha256": bootstrap.journal.file_sha256(process_path),
            "stdout_sha256": hashlib.sha256(first_output).hexdigest(), "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "completed", "contract_path": recorded["contract_path"]}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("Conflicting", result["reason"])
        self.assertEqual(result, resumed)
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(2, len(diagnostic["evidence"]["controller_observations"]))
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "running" if "/other/" in recorded["contract_path"] else "completed",
                           "contract_path": recorded["contract_path"]}):
            active = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", active["status"])
        self.assertIn("Conflicting", active["reason"])
        self.assertEqual(2, len(active["controller_observations"]))
        third_intent = directory / "bootstrap-3-intent.json"
        bootstrap.journal.publish(third_intent, {"schema_version": 1, "id": "bootstrap-3", "argv": argv,
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "completed", "contract_path": recorded["contract_path"]}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("bootstrap-3", diagnostic["evidence"]["unresolved_operations"][0]["operation"])
        third_intent.unlink()
        process_path.unlink()
        end_path.unlink()
        (directory / "bootstrap-1-stdout").write_bytes(b"failed")
        first_result.write_bytes(saved_result)
        config_path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        with patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            recovered = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("uncertain", recovered["status"])
            self.assertEqual("completed", recovered["controller_observations"][0]["controller"]["status"])
            (directory / "bootstrap-3-worker-request.json").write_text("{}")
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        with patch.object(bootstrap, "controller_result", return_value={"status": "running"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        with patch.object(bootstrap, "controller_result", return_value={"status": "uncertain"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        (directory / "bootstrap-3-worker-request.json").unlink()
        for suffix in ("-intent.json", "-result.json", "-stdout", "-stderr"):
            (directory / ("bootstrap-1" + suffix)).unlink()
        with patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        self.assertIn("missing", result["unresolved_operations"][0]["error"])
        (directory / "bootstrap-2-intent.json").unlink()
        config_path.write_text(json.dumps(config))
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-2", result["unresolved_operations"][-1]["operation"])
        self.assertIn("no intent", result["unresolved_operations"][-1]["error"])
        for suffix in ("-result.json", "-stdout", "-stderr"):
            (directory / ("bootstrap-2" + suffix)).unlink()
        (directory / "bootstrap-1-stdout").write_bytes(b"orphaned output")
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("no intent", result["unresolved_operations"][0]["error"])

    def test_incomplete_or_inconsistent_bootstrap_binding_cannot_suggest_retry(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        original = json.loads(path.read_text())
        missing = {key: value for key, value in original.items() if key != "bootstrap_deadline_at"}
        inconsistent = {**original, "bootstrap_deadline_at": original["bootstrap_started_at"]}
        missing_both = {key: value for key, value in original.items()
                        if key not in {"bootstrap_started_at", "bootstrap_deadline_at"}}
        for config in (missing, inconsistent, missing_both):
            path.write_text(json.dumps(config))
            with self.subTest(config=config), patch.object(bootstrap.journal, "inspect", return_value={"status": "absent"}):
                result = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
                self.assertEqual("uncertain", result["status"])
                self.assertEqual("inspect-evidence", diagnostic["next_action"])
                self.assertIn("deadline_audit_error", diagnostic)
                with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
                    resumed = bootstrap.advance(*args)
                self.assertEqual("uncertain", resumed["status"])

    def test_legacy_bootstrap_without_deadline_requires_matching_launch(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = {key: value for key, value in json.loads(path.read_text()).items()
                  if key not in {"bootstrap_started_at", "bootstrap_deadline_at"}}
        path.write_text(json.dumps(config))
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        launch = {"schema_version": 1, "id": "bootstrap-1", "argv": argv, "cwd": str(self.project),
                  "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(), "locks": locks, "policy_contract": None}
        (directory / "bootstrap-1-worker-request.json").write_text(json.dumps(launch))
        with patch.object(bootstrap.journal, "inspect", return_value={"status": "absent"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        start = self.now - timedelta(days=2)
        config.update(bootstrap_started_at=start.isoformat(), bootstrap_deadline_at=(start + timedelta(days=1)).isoformat())
        (directory / "bootstrap-config.json").write_text(json.dumps(config))
        result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertTrue(diagnostic["deadline_expired"])
        self.assertEqual("observe", diagnostic["next_action"])
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            self.assertEqual(result, bootstrap.advance(*args))

    def test_bootstrap_status_preserves_response_and_config_deadlines(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        raw = json.dumps({"status": "interrupted", "deadline_at": "2000-01-01T00:00:00Z"}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual(config["bootstrap_deadline_at"], result["bootstrap_deadline_at"])
        self.assertEqual("2000-01-01T00:00:00Z", result["deadline_at"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_expired_finished_bootstrap_does_not_suggest_repeat(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        config = json.loads(config_path.read_text())
        started = self.now - timedelta(days=2)
        config.update(bootstrap_started_at=started.isoformat(),
                      bootstrap_deadline_at=(started + timedelta(days=1)).isoformat())
        config_path.write_text(json.dumps(config))
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
                  "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        raw = json.dumps({"status": "interrupted"}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual(config["bootstrap_deadline_at"], result["bootstrap_deadline_at"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_preintent_failure_retires_once_and_retries_without_resetting_identity(self):
        args = self.args()
        launched = []
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            if identifier == "bootstrap-1" and identifier in launched:
                return None
            launched.append(identifier)
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            if identifier == "bootstrap-1":
                (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker):
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            (directory / "bootstrap-1.lock").touch()
            status = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("interrupted", status["status"], status)
            self.assertEqual("repeat-auto", supervisor.load("status_diagnosis").attach(status)["diagnosis"]["next_action"])
            config = json.loads((directory / "bootstrap-config.json").read_text())
            self.assertEqual(config["bootstrap_deadline_at"], status["bootstrap_deadline_at"])
            self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
            lock = directory / "bootstrap-1.lock"
            with lock.open("w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertEqual("running", bootstrap.advance(*args)["status"])
                self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
            self.assertEqual("running", bootstrap.advance(*args)["status"])
            self.assertTrue((directory / "bootstrap-1-worker-retired.json").is_file())
        self.assertEqual(["bootstrap-1", "bootstrap-2"], launched)
        self.assertEqual(first["bootstrap_dir"], bootstrap.status(self.project, directory, args[6], args[7])["bootstrap_dir"])
        launch = json.loads((directory / "bootstrap-1-worker-request.json").read_text())
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        with self.assertRaisesRegex(ValueError, "already been retired"):
            bootstrap.journal.start_worker(directory, "bootstrap-1", launch["argv"], self.project, payload,
                                           locks=launch["locks"], deadline=launch["deadline"])
        (directory / "bootstrap-1-worker-stderr").write_text("tampered")
        status = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertIn("retry evidence changed", status["unresolved_operations"][0]["error"])
        self.assertFalse(args[2].exists())

    def test_preintent_failures_consume_bounded_attempts(self):
        args = self.args()
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        result = {"status": "running"}
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker) as starts:
            for _ in range(10):
                result = bootstrap.advance(*args)
                if result["status"] == "blocked":
                    break
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Bootstrap technical retry limit reached", result["reason"])
        self.assertEqual(4, starts.call_count)
        self.assertFalse(args[2].exists())

    def test_missing_launch_evidence_is_not_assumed_safe_to_retry(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None) as starts:
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            (directory / "bootstrap-1-worker-stderr").write_text("failed before intent")
            observed = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("uncertain", observed["status"])
            self.assertEqual("observe", supervisor.load("status_diagnosis").attach(observed)["diagnosis"]["next_action"])
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"], result)
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        self.assertEqual(1, starts.call_count)
        self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
        self.assertFalse(args[2].exists())
        with (directory / "bootstrap-1.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual("running", bootstrap.status(self.project, directory, args[6], args[7])["status"])

    def test_worker_launch_without_terminal_evidence_is_not_repeated(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        bootstrap.journal.publish(directory / "bootstrap-1-worker-request.json", {
            "schema_version": 1, "id": "bootstrap-1", "argv": argv, "cwd": str(self.project),
            "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])

        (directory / "bootstrap-1-worker-stderr").write_text("failed before intent")
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            self.assertEqual("uncertain", bootstrap.advance(*args)["status"])
        self.assertFalse((directory / "bootstrap-1.lock").exists())

    def test_rejoining_running_worker_uses_its_recorded_interpreter(self):
        args = self.args()
        def create_launch(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": ["/prior/python", *argv[1:]], "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=create_launch) as starts:
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            with (directory / "bootstrap-1.lock").open("w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertEqual("running", bootstrap.advance(*args)["status"])
            self.assertEqual(1, starts.call_count)
        self.assertFalse(args[2].exists())

    def test_failed_bootstrap_is_not_retried_when_controller_may_have_started(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = ["/prior/python", "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        observed = {"status": "finished", "intent": {"argv": argv, "cwd": str(self.project),
            "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}, "result": {"exit_code": 1}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap.journal, "start_worker", return_value=None) as start:
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("may have started a controller", result["reason"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("bootstrap-1", result["phase_id"])
        self.assertEqual("inspect-evidence", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        start.assert_not_called()
        response = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(response)
        observed["result"]["stdout_sha256"] = hashlib.sha256(response).hexdigest()
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap, "controller_result", return_value={"status": "running", "contract_path": str(args[2] / "contract.json")}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            recovered = bootstrap.status(self.project, directory, args[6], args[7])
            joined = bootstrap.advance(*args)
        self.assertEqual("running", recovered["status"])
        self.assertEqual("bootstrap-1", recovered["unresolved_operations"][0]["operation"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(recovered)["diagnosis"]["next_action"])
        self.assertEqual(recovered, joined)

    def test_failed_bootstrap_history_observes_all_later_live_attempts(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        failed = {"status": "finished", "intent": {
            "argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}, "result": {"exit_code": 1}}
        def inspect(_, name):
            return failed if name == "bootstrap-1" else {"status": "running"} if name in {"bootstrap-2", "bootstrap-3"} else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-2", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        self.assertNotIn("deadline_audit_error", result)
        self.assertEqual(result, resumed)
        def all_running(_, name):
            return {"status": "running"} if name in {"bootstrap-1", "bootstrap-2", "bootstrap-3"} else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=all_running), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            live = bootstrap.status(self.project, directory, args[6], args[7])
            joined = bootstrap.advance(*args)
        self.assertEqual("running", live["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-2", "bootstrap-3"},
                         {item["operation"] for item in live["unresolved_operations"]})
        self.assertNotIn("deadline_audit_error", live)
        self.assertEqual(live, joined)
        altered = {**failed, "intent": {**failed["intent"], "stdin_sha256": "0" * 64}}
        def mismatched(_, name):
            return failed if name == "bootstrap-1" else altered if name == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=mismatched):
            bad = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", bad["status"])
        self.assertIn("deadline_audit_error", bad)
        def corrupt_later(_, name):
            if name == "bootstrap-1":
                return {"status": "running"}
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=corrupt_later), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            live = bootstrap.advance(*args)
        self.assertEqual("running", live["status"])
        self.assertTrue(any("corrupt later operation" in item.get("error", "") for item in live["unresolved_operations"]))
        def failed_then_corrupt(_, name):
            if name == "bootstrap-1":
                return failed
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "running"} if name == "bootstrap-3" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_corrupt):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertNotIn("deadline_audit_error", result)
        self.assertTrue(any("corrupt later operation" in item.get("error", "") for item in result["unresolved_operations"]))

    def test_exited_attempt_remains_visible_past_retirements_and_corruption(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        exited = {"status": "uncertain", "process": {"status": "exited"}, "intent": {
            "argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}}
        for number in range(2, 5):
            marker, *_ = bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))
            marker.touch()
        def inspect(_, name):
            return exited if name == "bootstrap-1" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", return_value=None), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        self.assertEqual(result, resumed)
        for number in (3, 4):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].unlink()
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", return_value=None), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value={"status": "running", "contract_path": "/run/contract.json"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("/run/contract.json", result["contract_path"])
        self.assertEqual(result, resumed)
        for number in (3, 4):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].touch()
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", side_effect=BlockingIOError), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-2", result["phase_id"])
        self.assertTrue(any(item["operation"] == "bootstrap-1" for item in result["unresolved_operations"]))
        def corrupted(_, name):
            if name == "bootstrap-1":
                return exited
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "running"} if name == "bootstrap-3" else {"status": "absent"}
        for number in range(2, 5):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].unlink()
        with patch.object(bootstrap.journal, "inspect", side_effect=corrupted), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-3", result["phase_id"])
        self.assertEqual(result, resumed)

    def test_second_attempt_runs_real_bootstrap_worker(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        result = bootstrap.advance(*args)
        self.assertEqual("running", result["status"], result)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-2")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertEqual(0, observed["result"]["exit_code"])
        self.assertTrue((directory / "bootstrap-1-worker-retired.json").is_file())
        self.assertEqual("absent", bootstrap.journal.inspect(directory, "bootstrap-1")["status"])
        result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("blocked", result["status"], result)
        self.assertFalse(args[2].exists())

    def test_completed_bootstrap_response_is_recovered_after_worker_result_loss(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-1")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertEqual(0, observed["result"]["exit_code"])
        (directory / "bootstrap-1-result.json").unlink()
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            status = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("blocked", status["status"])
        self.assertEqual("Bootstrap exit status is unavailable", status["reason"])
        self.assertIsInstance(status["recovered_response"], dict)
        self.assertEqual(status, {**resumed, "bootstrap_deadline_at": status["bootstrap_deadline_at"]})
        self.assertEqual("exited", bootstrap.journal.inspect(directory, "bootstrap-1")["process"]["status"])
        self.assertFalse((directory / "bootstrap-2-intent.json").exists())
        stdout = directory / "bootstrap-1-stdout"
        stdout.write_text('{"status":')
        end_path = directory / "bootstrap-1-process-end.json"
        end = json.loads(end_path.read_text())
        end["stdout_sha256"] = hashlib.sha256(stdout.read_bytes()).hexdigest()
        end_path.write_text(json.dumps(end))
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            incomplete = bootstrap.advance(*args)
            inspected = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", incomplete["status"])
        self.assertTrue(incomplete["reconciliation_required"])
        self.assertEqual("Exited bootstrap has no complete response; controller may have started", incomplete["reason"])
        diagnostic = supervisor.load("status_diagnosis").attach(incomplete)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("uncertain", inspected["status"])
        self.assertTrue(inspected["reconciliation_required"])
        (directory / "bootstrap-1-stdout").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "output changed"):
            bootstrap.status(self.project, directory, args[6], args[7])

    def test_existing_later_attempt_is_observed_after_an_incomplete_exited_attempt(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-1")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        config = json.loads((directory / "bootstrap-config.json").read_text())
        intent = observed["intent"]
        later = bootstrap.journal.execute(directory, "bootstrap-2", intent["argv"], self.project,
                    json.dumps(config, sort_keys=True, ensure_ascii=True), intent["locks"], deadline=intent.get("deadline"))
        self.assertEqual("finished", later["status"], later)
        self.assertEqual(0, later["result"]["exit_code"])
        (directory / "bootstrap-1-result.json").unlink()
        stdout = directory / "bootstrap-1-stdout"
        stdout.write_text('{"status":')
        end_path = directory / "bootstrap-1-process-end.json"
        end = json.loads(end_path.read_text())
        end["stdout_sha256"] = hashlib.sha256(stdout.read_bytes()).hexdigest()
        end_path.write_text(json.dumps(end))
        with (directory / "bootstrap-2.lock").open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual("running", bootstrap.status(self.project, directory, args[6], args[7])["status"])
            self.assertEqual("running", bootstrap.advance(*args)["status"])
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            status = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual(status, {**resumed, "bootstrap_deadline_at": status["bootstrap_deadline_at"]})
        self.assertEqual("uncertain", status["status"])
        self.assertNotEqual("Exited bootstrap has no complete response", status.get("reason"))
        self.assertFalse((directory / "bootstrap-3-intent.json").exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([BootstrapPreintentRetryTests("test_invalid_deadline_keeps_live_operation_observable"),
                               BootstrapPreintentRetryTests("test_invalid_deadline_observes_real_held_bootstrap_lock"),
                               BootstrapPreintentRetryTests("test_invalid_binding_rejoins_controller_only_from_bound_response"),
                               BootstrapPreintentRetryTests("test_invalid_binding_audits_real_retry_artifacts"),
                               BootstrapPreintentRetryTests("test_incomplete_or_inconsistent_bootstrap_binding_cannot_suggest_retry"),
                               BootstrapPreintentRetryTests("test_legacy_bootstrap_without_deadline_requires_matching_launch"),
                               BootstrapPreintentRetryTests("test_bootstrap_status_preserves_response_and_config_deadlines"),
                               BootstrapPreintentRetryTests("test_expired_finished_bootstrap_does_not_suggest_repeat"),
                               BootstrapPreintentRetryTests("test_preintent_failure_retires_once_and_retries_without_resetting_identity"),
                               BootstrapPreintentRetryTests("test_preintent_failures_consume_bounded_attempts"),
                               BootstrapPreintentRetryTests("test_missing_launch_evidence_is_not_assumed_safe_to_retry"),
                               BootstrapPreintentRetryTests("test_worker_launch_without_terminal_evidence_is_not_repeated"),
                               BootstrapPreintentRetryTests("test_rejoining_running_worker_uses_its_recorded_interpreter"),
                               BootstrapPreintentRetryTests("test_failed_bootstrap_is_not_retried_when_controller_may_have_started"),
                               BootstrapPreintentRetryTests("test_failed_bootstrap_history_observes_all_later_live_attempts"),
                               BootstrapPreintentRetryTests("test_exited_attempt_remains_visible_past_retirements_and_corruption"),
                               BootstrapPreintentRetryTests("test_second_attempt_runs_real_bootstrap_worker"),
                               BootstrapPreintentRetryTests("test_completed_bootstrap_response_is_recovered_after_worker_result_loss"),
                               BootstrapPreintentRetryTests("test_existing_later_attempt_is_observed_after_an_incomplete_exited_attempt")])

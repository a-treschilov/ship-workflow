"""Detached bootstrap retries only confirmed pre-intent worker failures."""

from datetime import timedelta
import fcntl
import hashlib
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from autonomous_schedule_fixtures import AutonomousScheduleFixture, bootstrap


class BootstrapPreintentRetryTests(AutonomousScheduleFixture, unittest.TestCase):
    def args(self):
        run = self.project / "plans/.fix-runs/automatic"
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        return (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), repositories, policy, "codex", str(self.executable))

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
            if identifier == "bootstrap-1":
                (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker):
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            status = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("interrupted", status["status"], status)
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
        with self.assertRaisesRegex(ValueError, "retry evidence changed"):
            bootstrap.status(self.project, directory, args[6], args[7])
        self.assertFalse(args[2].exists())

    def test_preintent_failures_consume_bounded_attempts(self):
        args = self.args()
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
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
            self.assertEqual("interrupted", bootstrap.status(self.project, directory, args[6], args[7])["status"])
            result = bootstrap.advance(*args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Bootstrap launch evidence is missing", result["reason"])
        self.assertEqual(1, starts.call_count)
        self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
        self.assertFalse(args[2].exists())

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

    def test_second_attempt_runs_real_bootstrap_worker(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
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
        self.assertEqual(status, resumed)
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
        self.assertEqual("blocked", incomplete["status"])
        self.assertEqual("Exited bootstrap has no complete response", incomplete["reason"])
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
        self.assertEqual(status, resumed)
        self.assertEqual("blocked", status["status"])
        self.assertNotEqual("Exited bootstrap has no complete response", status.get("reason"))
        self.assertFalse((directory / "bootstrap-3-intent.json").exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([BootstrapPreintentRetryTests("test_preintent_failure_retires_once_and_retries_without_resetting_identity"),
                               BootstrapPreintentRetryTests("test_preintent_failures_consume_bounded_attempts"),
                               BootstrapPreintentRetryTests("test_missing_launch_evidence_is_not_assumed_safe_to_retry"),
                               BootstrapPreintentRetryTests("test_rejoining_running_worker_uses_its_recorded_interpreter"),
                               BootstrapPreintentRetryTests("test_second_attempt_runs_real_bootstrap_worker"),
                               BootstrapPreintentRetryTests("test_completed_bootstrap_response_is_recovered_after_worker_result_loss"),
                               BootstrapPreintentRetryTests("test_existing_later_attempt_is_observed_after_an_incomplete_exited_attempt")])

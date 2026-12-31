"""Rejoin a whole-repository gate through the bound controller CLI."""

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

from autonomous_schedule_fixtures import AutonomousScheduleFixture, supervisor, workflow


class OperationResumeRealTests(AutonomousScheduleFixture, unittest.TestCase):
    def test_resume_rejoins_running_gate_without_repeating_it(self):
        entered, release, calls = (self.root / name for name in ("gate-entered", "gate-release", "gate-calls"))
        code = ("from pathlib import Path\nimport time\n"
                + f"Path({str(calls)!r}).open('a').write('started\\n')\n"
                + f"Path({str(entered)!r}).touch()\n"
                + f"while Path({str(self.root)!r}).exists() and not Path({str(release)!r}).exists(): time.sleep(.05)\n"
                + "print('passed')\n")
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", code]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{"criterion_id": "fix.ac-1",
            "implementation": "source.txt", "assertion": "correct output", "status": "unverified",
            "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        selected = workflow.sha(self.contract)
        deadline = supervisor.schedule.binding(Path(self.contract), workflow.contract(self.contract), datetime.now(timezone.utc))
        with workflow.state.controller_binding.scope(Path(self.contract), (), selected):
            started = supervisor.schedule.gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertEqual("running", started["status"], started)
        identifier = started["phase_id"]
        self.addCleanup(lambda: release.touch() if release.parent.exists() else None)
        until = time.monotonic() + 90
        while not entered.exists() and time.monotonic() < until:
            time.sleep(.1)
        self.assertTrue(entered.exists(), "Original gate did not start")
        operations = self.run / "operations"
        task = operations / (identifier + "-gate-task.json")
        original_task = task.read_bytes()
        history_before = [(path, path.read_bytes()) for _, path, _ in workflow.history(self.run / "api")]
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock"):
            (operations / name).touch(mode=0o600)
        controller, control, guard = ((operations / name).stat() for name in
            ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"))
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": self.contract,
                  "contract_sha256": selected, "host": "codex", "executable": str(self.executable),
                  "lock_device": controller.st_dev, "lock_inode": controller.st_ino,
                  "control_device": control.st_dev, "control_inode": control.st_ino,
                  "guard_device": guard.st_dev, "guard_inode": guard.st_ino}
        supervisor.journal.publish(operations / "supervisor-config.json", config)
        supervisor.journal.publish(operations / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard.st_dev, "inode": guard.st_ino})
        previous = {"status": "running", "stage": "pre-review", "repo": "api", "phase_id": identifier,
                    "deadline_at": deadline.isoformat()}
        supervisor.journal.publish(operations / "supervisor-status.json", {"status": "stopped", "last_result": previous})
        supervisor.journal.publish(operations / "supervisor-stop.json", {"requested": True})
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "resume", "--contract", self.contract,
                   "--contract-sha256", selected, "--controller-config-sha256", workflow.sha(operations / "supervisor-config.json"),
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        self.addCleanup(supervisor.stop, self.contract)
        status_command = list(command)
        status_command[4] = "status"
        status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertEqual("resume", json.loads(status.stdout)["diagnosis"]["next_action"], status.stdout)
        resumed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertEqual("running", json.loads(resumed.stdout)["status"], resumed.stdout)
        release.touch()
        until = time.monotonic() + 240
        rows = []
        while time.monotonic() < until:
            rows = workflow.history(self.run / "api")
            if rows and rows[-1][2].get("status") == "pre-review-passed":
                break
            time.sleep(.2)
        self.assertTrue(rows and rows[-1][2].get("status") == "pre-review-passed", rows)
        self.assertEqual(["started"], calls.read_text().splitlines())
        self.assertEqual(original_task, task.read_bytes())
        self.assertEqual([task], list(operations.glob("auto-pre-review-*-gate-task.json")))
        self.assertTrue(all(path.read_bytes() == contents for path, contents in history_before))
        self.assertEqual(deadline, supervisor.journal.autonomous_deadline(self.contract))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([OperationResumeRealTests("test_resume_rejoins_running_gate_without_repeating_it")])

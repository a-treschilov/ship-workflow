"""Resume the recorded slice worker through the installed bound CLI."""

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

from autonomous_schedule_fixtures import supervisor
from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, auto, workflow


class SliceResumeRealTests(AutonomousSliceImplementationTests):
    def exercise_resume(self, *, finish_first, interrupted=False):
        args, _ = self.prepare_run()
        entered, release = self.root / "slice-entered", self.root / "slice-release"
        code = self.executable.read_text().replace(
            "prompt=sys.stdin.read()\n",
            "prompt=sys.stdin.read()\nimport time\n"
            + f"pathlib.Path({str(entered)!r}).touch()\n"
            + f"while pathlib.Path({str(self.root)!r}).exists() and not pathlib.Path({str(release)!r}).exists(): time.sleep(.05)\n",
            1)
        self.executable.write_text(code)
        self.addCleanup(lambda: release.touch() if release.parent.exists() else None)
        selected = workflow.sha(self.contract)
        deadline = supervisor.schedule.binding(Path(self.contract), workflow.contract(self.contract), datetime.now(timezone.utc))
        with workflow.state.controller_binding.scope(Path(self.contract), (), selected):
            started = auto.advance(*args, verify_models=False)
        self.assertEqual("running", started["status"], started)
        identifier = started["phase_id"]
        until = time.monotonic() + 90
        while not entered.exists() and time.monotonic() < until:
            time.sleep(.1)
        self.assertTrue(entered.exists(), "Original slice worker did not start")
        operations = self.run / "operations"
        task = operations / (identifier + "-task.json")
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
        previous = {"status": "running", "stage": "slice-implement", "repo": "api", "slice_id": "a",
                    "phase_id": identifier, "deadline_at": deadline.isoformat()}
        supervisor.journal.publish(operations / "supervisor-status.json",
                                   previous if interrupted else {"status": "stopped", "last_result": previous})
        if not interrupted:
            supervisor.journal.publish(operations / "supervisor-stop.json", {"requested": True})
        if finish_first:
            release.touch()
            until = time.monotonic() + 120
            while time.monotonic() < until:
                with workflow.state.controller_binding.scope(Path(self.contract), (), selected):
                    observation = supervisor.journal.inspect_current(operations, identifier)
                if observation.get("status") == "finished":
                    break
                time.sleep(.1)
            self.assertEqual("finished", observation["status"], observation)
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
            rows = workflow.history(self.run / "api/slices/a")
            if rows and rows[-1][2].get("status") == "implemented":
                break
            time.sleep(.2)
        self.assertTrue(rows and rows[-1][2].get("status") == "implemented", rows)
        self.assertEqual(original_task, task.read_bytes())
        self.assertEqual([task], list(operations.glob("auto-slice-implement-*-task.json")))
        self.assertTrue(all(path.read_bytes() == contents for path, contents in history_before))
        self.assertEqual(deadline, supervisor.journal.autonomous_deadline(self.contract))

    def test_resume_rejoins_live_slice_worker(self):
        self.exercise_resume(finish_first=False)

    def test_resume_publishes_already_finished_slice_worker(self):
        self.exercise_resume(finish_first=True)

    def test_resume_after_controller_loss_publishes_finished_slice_worker(self):
        self.exercise_resume(finish_first=True, interrupted=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceResumeRealTests("test_resume_rejoins_live_slice_worker"),
                               SliceResumeRealTests("test_resume_publishes_already_finished_slice_worker"),
                               SliceResumeRealTests("test_resume_after_controller_loss_publishes_finished_slice_worker")])

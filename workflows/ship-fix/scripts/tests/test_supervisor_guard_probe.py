"""An unresponsive anchor cannot block the guard's deadline check."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib/supervisor_guard.py"
spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_probe", path)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class SupervisorGuardProbeTests(unittest.TestCase):
    def test_interrupted_attribution_blocks_guard_restart_without_spending_retry(self):
        for state in ("running", "uncertain"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary).resolve()
                status_path = directory / "supervisor-status.json"
                marker = {"status": state, "stage": "slice-check-attribution", "phase_id": "attribution",
                          "observation_only": True, "reconciliation_required": state == "uncertain", "next_action": "observe"}
                status_path.write_text(json.dumps({"status": "blocked", "last_result": marker}))
                config = {"contract_sha256": "a" * 64}
                with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                     patch.object(guard.subprocess, "Popen", side_effect=AssertionError("Unexpected restart")) as launch, \
                     patch.object(guard.journal, "publish_at", side_effect=AssertionError("Unexpected retry record")) as publish:
                    guard.restart_controller(fd, directory, directory / "contract.json", -1, -1, config, 123,
                                             datetime.now(timezone.utc) + timedelta(hours=1))
                launch.assert_not_called()
                publish.assert_not_called()
                saved = json.loads(status_path.read_text())
                self.assertEqual("blocked", saved["status"])
                self.assertTrue(saved["reconciliation_required"])
                self.assertEqual(marker, guard.journal.unresolved_attribution_status(saved, include_running=True))

    def test_guard_detects_live_attribution_when_status_marker_is_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
            (directory / (identifier + "-task.json")).write_text("{}")
            (directory / "supervisor-status.json").write_text(json.dumps({"status": "running", "stage": "gates"}))
            config = {"contract_sha256": "a" * 64}
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard.runtime.state, "contract_read_policy", return_value=()), \
                 patch.object(guard.journal, "inspect_current", return_value={"status": "running"}), \
                 patch.object(guard.subprocess, "Popen", side_effect=AssertionError("Unexpected restart")) as launch, \
                 patch.object(guard.journal, "publish_at", side_effect=AssertionError("Unexpected retry record")) as publish:
                guard.restart_controller(fd, directory, directory / "contract.json", -1, -1, config, 123,
                                         datetime.now(timezone.utc) + timedelta(hours=1))
            launch.assert_not_called()
            publish.assert_not_called()
            saved = json.loads((directory / "supervisor-status.json").read_text())
            self.assertTrue(saved["reconciliation_required"])
            self.assertEqual(identifier, saved["unresolved_operations"][0]["operation"])

    def test_guard_allows_confirmed_finished_attribution_observation(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            identifier = "auto-slice-check-attribution-" + "c" * 64 + "-" + "d" * 64
            (directory / (identifier + "-task.json")).write_text("{}")
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard.runtime.state, "contract_read_policy", return_value=()), \
                 patch.object(guard.journal, "inspect_current", return_value={"status": "finished"}):
                result = guard.unresolved_attributions(fd, directory, directory / "contract.json",
                                                       {"contract_sha256": "a" * 64})
            self.assertEqual([], result)

    def test_guard_treats_excluded_attribution_as_possibly_live(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            identifier = "auto-slice-check-attribution-" + "e" * 64 + "-" + "f" * 64
            (directory / (identifier + "-task.json")).write_text("{}")
            def deny_task(contract, paths, **kwargs):
                if any(str(path).endswith("-task.json") for path in paths):
                    raise ValueError("read_excludes prevents access")
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard", side_effect=deny_task), \
                 patch.object(guard.runtime.state, "contract_read_policy", return_value=()), \
                 patch.object(guard.journal, "inspect_current", side_effect=AssertionError("Excluded operation opened")) as inspect:
                result = guard.unresolved_attributions(fd, directory, directory / "contract.json",
                                                       {"contract_sha256": "a" * 64})
            inspect.assert_not_called()
            self.assertEqual(identifier, result[0]["operation"])
            self.assertTrue(result[0]["observation"]["possibly_live"])
            self.assertIn("read_excludes", result[0]["observation"]["reason"])

    def test_guard_does_not_list_directory_with_an_excluded_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            policy = ((str(directory), ("excluded-task.json",)),)
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard.runtime.state, "contract_read_policy", return_value=policy), \
                 patch.object(guard.journal.os, "listdir", side_effect=AssertionError("Excluded scope listed")) as listing:
                result = guard.unresolved_attributions(fd, directory, directory / "contract.json",
                                                       {"contract_sha256": "a" * 64}, inherited_policy=policy)
            listing.assert_not_called()
            self.assertTrue(result[0]["observation"]["possibly_live"])

    def test_guard_finds_surviving_attribution_lock_without_task_or_intent(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
            (directory / (identifier + ".lock")).touch()
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard.runtime.state, "contract_read_policy", return_value=()), \
                 patch.object(guard.journal, "inspect_current", return_value={"status": "absent"}):
                result = guard.unresolved_attributions(fd, directory, directory / "contract.json",
                                                       {"contract_sha256": "a" * 64})
            self.assertEqual(identifier, result[0]["operation"])
            self.assertTrue(result[0]["observation"]["possibly_live"])

    def test_interrupted_terminal_status_cannot_hide_a_live_attribution(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            status_path = directory / "supervisor-status.json"
            previous = {"status": "completed", "at": datetime.now(timezone.utc).isoformat()}
            status_path.write_text(json.dumps(previous))
            unresolved = [{"operation": "attribution", "observation": {"status": "running"}}]
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard, "unresolved_attributions", return_value=unresolved):
                blocked = guard.block_interrupted_terminal(fd, directory, directory / "contract.json",
                                                          {"contract_sha256": "a" * 64}, previous)
            self.assertTrue(blocked)
            saved = json.loads(status_path.read_text())
            self.assertEqual("blocked", saved["status"])
            self.assertTrue(saved["reconciliation_required"])
            self.assertEqual(unresolved, saved["unresolved_operations"])
            self.assertEqual(previous, saved["last_result"])

    def test_unreadable_status_preserves_unconfirmed_attribution_without_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            status_path = directory / "supervisor-status.json"
            status_path.write_text("{invalid")
            unresolved = [{"operation": "attribution", "observation": {"status": "running"}}]
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard, "unresolved_attributions", return_value=unresolved), \
                 patch.object(guard.subprocess, "Popen", side_effect=AssertionError("Unexpected restart")) as launch, \
                 patch.object(guard.journal, "publish_at", side_effect=AssertionError("Unexpected retry record")) as publish:
                guard.restart_controller(fd, directory, directory / "contract.json", -1, -1,
                                         {"contract_sha256": "a" * 64}, 123,
                                         datetime.now(timezone.utc) + timedelta(hours=1))
            launch.assert_not_called()
            publish.assert_not_called()
            saved = json.loads(status_path.read_text())
            self.assertTrue(saved["reconciliation_required"])
            self.assertEqual("observe", saved["next_action"])
            self.assertEqual(unresolved, saved["unresolved_operations"])

    def test_invalid_utf8_status_preserves_unconfirmed_attribution_without_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            status_path = directory / "supervisor-status.json"
            status_path.write_bytes(b"\xff\xfe")
            unresolved = [{"operation": "attribution", "observation": {"status": "running"}}]
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"), \
                 patch.object(guard, "unresolved_attributions", return_value=unresolved), \
                 patch.object(guard.subprocess, "Popen", side_effect=AssertionError("Unexpected restart")) as launch, \
                 patch.object(guard.journal, "publish_at", side_effect=AssertionError("Unexpected retry record")) as publish:
                guard.restart_controller(fd, directory, directory / "contract.json", -1, -1,
                                         {"contract_sha256": "a" * 64}, 123,
                                         datetime.now(timezone.utc) + timedelta(hours=1))
            launch.assert_not_called()
            publish.assert_not_called()
            saved = json.loads(status_path.read_text())
            self.assertTrue(saved["reconciliation_required"])
            self.assertEqual(unresolved, saved["unresolved_operations"])
    def test_stop_preserves_prior_blocker_and_does_not_nest_on_repetition(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            status_path = directory / "supervisor-status.json"
            blocked = {"status": "blocked", "stage": "review", "repo": "api", "reason": "service unavailable"}
            status_path.write_text(json.dumps(blocked))
            with guard.journal.open_directory(directory) as fd, patch.object(guard.runtime, "guard"):
                guard.atomic_status(fd, directory, directory / "contract.json", {"status": "stopped"})
                self.assertEqual(blocked, json.loads(status_path.read_text())["last_result"])
                guard.atomic_status(fd, directory, directory / "contract.json", {"status": "stopped"})
                self.assertEqual(blocked, json.loads(status_path.read_text())["last_result"])

    def test_full_anchor_pipe_does_not_block_and_closed_reader_is_detected(self):
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            while True:
                try:
                    os.write(write_fd, b"x" * 4096)
                except BlockingIOError:
                    break
            self.assertTrue(guard.anchor_alive(write_fd))
            os.close(read_fd)
            read_fd = None
            self.assertFalse(guard.anchor_alive(write_fd))
        finally:
            if read_fd is not None:
                os.close(read_fd)
            os.close(write_fd)

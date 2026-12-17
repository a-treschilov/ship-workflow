"""An unresponsive anchor cannot block the guard's deadline check."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib/supervisor_guard.py"
spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_probe", path)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class SupervisorGuardProbeTests(unittest.TestCase):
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

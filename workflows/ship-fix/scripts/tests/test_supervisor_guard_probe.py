"""An unresponsive anchor cannot block the guard's deadline check."""

import importlib.util
import os
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib/supervisor_guard.py"
spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_probe", path)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class SupervisorGuardProbeTests(unittest.TestCase):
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

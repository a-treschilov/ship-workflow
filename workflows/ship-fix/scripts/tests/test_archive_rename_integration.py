"""Atomic archive rename against an independent real directory."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

from lifecycle_context import workflow

MODULE = Path(__file__).resolve().parents[2] / "lib/archive_transaction.py"
spec = importlib.util.spec_from_file_location("archive_rename_integration", MODULE)
transaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transaction)


class ArchiveRenameIntegrationTests(unittest.TestCase):
    def test_exclusive_rename_never_overwrites_an_existing_file(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="archive-rename-") as temp:
            directory = Path(temp)
            (directory / "source").write_text("source")
            (directory / "target").write_text("user target")
            with workflow.state.open_directory(directory) as fd:
                with self.assertRaises(FileExistsError):
                    transaction.exclusive_rename(fd, "source", fd, "target")
                self.assertEqual("user target", (directory / "target").read_text())
                self.assertEqual("source", (directory / "source").read_text())
                (directory / "target").unlink()
                transaction.exclusive_rename(fd, "source", fd, "target")
            self.assertEqual("source", (directory / "target").read_text())

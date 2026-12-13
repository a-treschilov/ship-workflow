"""Select Git baseline candidates with isolated path state."""

from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from lifecycle_context import workflow


path = Path(__file__).resolve().parents[2] / "lib/git_slice_baselines.py"
spec = importlib.util.spec_from_file_location("git_slice_baselines_unit", path)
baselines = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baselines)


class GitSliceBaselinesUnitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("SHIP_TEST_TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.root = str(Path(temporary.name).resolve())

    def test_selects_only_allowed_readable_existing_paths(self):
        root = self.root
        names = workflow.state.PathNames(root, ["src/a/secret.txt"])
        state = {"kind": "file", "sha256": "fixture", "execute_bits": 0}
        source = {"files": {"src/a/user.txt": state, "src/a/secret.txt": state,
                            "src/b/other.txt": state, "src/a/new.txt": workflow.state.MISSING}}
        facade = SimpleNamespace(state=workflow.state, require=workflow.require, in_scope=workflow.in_scope)
        self.assertEqual(["src/a/user.txt"], baselines.selected(source, ["src/a/**"], names, [], workflow=facade))
        with self.assertRaisesRegex(TimeoutError, "baseline selection"):
            baselines.selected(source, ["src/a/**"], names, [], workflow=facade,
                               deadline=datetime.now(timezone.utc) - timedelta(seconds=1))

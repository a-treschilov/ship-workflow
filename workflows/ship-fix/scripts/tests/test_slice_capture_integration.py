"""Slice path capture with real isolated filesystem and Git boundaries."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lifecycle_context import workflow


class SliceCaptureIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="slice-capture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        for name in ("source.txt", "a.txt", "b.txt"):
            (self.repo / name).write_text(name)
        self.c = {"repo_paths": {"api": str(self.repo)}}

    def test_slice_scope_does_not_walk_git_metadata(self):
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True, capture_output=True)
        git_info = os.stat(self.repo / ".git")
        original = os.scandir
        def guarded(path):
            if isinstance(path, int) and os.path.samestat(os.fstat(path), git_info):
                self.fail("Slice scope walker entered Git metadata")
            return original(path)
        with patch.object(os, "scandir", side_effect=guarded):
            paths = workflow.slice_capture_paths(self.c, "api", ["**"])
        self.assertIn("a.txt", paths)
        self.assertFalse(any(path.startswith(".git/") for path in paths))

    def test_slice_scope_skips_run_histories_but_observes_reserved_symlinks(self):
        root = self.root / "nested-project"
        run = root / "plans/.fix-runs/run-1"
        (run / "telemetry").mkdir(parents=True)
        (run / "telemetry/state.json").write_text("mutable history")
        (root / "source.py").write_text("source")
        (root / "plans/.ship-runs").symlink_to(root / "unrelated", target_is_directory=True)
        value = {"repo_paths": {"api": str(root)}, "read_excludes": {}, "_contract_path": str(run / "contract.json")}
        paths = workflow.slice_capture_paths(value, "api", ["**"])
        self.assertIn("source.py", paths)
        self.assertIn("plans/.ship-runs", paths)
        self.assertEqual(["plans/.ship-runs"], workflow.slice_capture_paths(value, "api", ["plans/.ship-runs"]))
        self.assertFalse(any(path.startswith("plans/.fix-runs/") for path in paths))
        with self.assertRaisesRegex(ValueError, "reserved workflow history"):
            workflow.slice_capture_paths(value, "api", ["plans/.fix-runs/run-1/**"])
        legacy = root / "custom-run"
        legacy.mkdir()
        (legacy / "history.json").write_text("mutable history")
        value["_contract_path"] = str(legacy / "contract.json")
        self.assertNotIn("custom-run/history.json", workflow.slice_capture_paths(value, "api", ["**"]))

    def test_non_git_slice_enumeration_respects_exclusions(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("fixture")
        self.c["read_excludes"] = {"api": ["private"]}
        self.assertEqual(["a.txt"], workflow.slice_capture_paths(self.c, "api", ["a*"]))
        with self.assertRaisesRegex(ValueError, "write scope intersects read_excludes"):
            workflow.slice_capture_paths(self.c, "api", ["**"])
        src = self.repo / "src"
        src.mkdir()
        (src / "a.py").write_text("fixture")
        (src / "private").mkdir()
        self.c["read_excludes"] = {"api": ["src/private"]}
        self.assertEqual(["src/a.py"], workflow.slice_capture_paths(self.c, "api", ["src/*.py"]))

    def test_non_git_slice_enumeration_refuses_directory_symlink_swap(self):
        directory = self.repo / "src"
        directory.mkdir()
        (directory / "file.txt").write_text("fixture")
        protected = self.root / "outside"
        protected.mkdir()
        (protected / "secret.txt").write_text("fixture")
        original_stat = os.stat
        swapped = False

        def swap_after_stat(path, *args, **kwargs):
            nonlocal swapped
            result = original_stat(path, *args, **kwargs)
            if path == "src" and kwargs.get("dir_fd") is not None and not swapped:
                swapped = True
                directory.rename(self.repo / "moved")
                directory.symlink_to(protected, target_is_directory=True)
            return result

        with patch.object(os, "stat", side_effect=swap_after_stat):
            with self.assertRaises(OSError):
                workflow.slice_capture_paths(self.c, "api", ["**"])
        self.assertTrue(swapped)

    def test_slice_scope_excludes_run_histories_without_hiding_reserved_symlinks(self):
        root = self.root / "nested-project"
        run = root / "plans/.fix-runs/run-1"
        (run / "telemetry").mkdir(parents=True)
        (run / "telemetry/state.json").write_text("mutable history")
        (root / "source.py").write_text("source")
        (root / "plans/.ship-runs").symlink_to(root / "unrelated", target_is_directory=True)
        value = {"repo_paths": {"api": str(root)}, "read_excludes": {}, "_contract_path": str(run / "contract.json")}
        paths = workflow.slice_capture_paths(value, "api", ["**"])
        self.assertIn("source.py", paths)
        self.assertIn("plans/.ship-runs", paths)
        self.assertFalse(any(path.startswith("plans/.fix-runs/") for path in paths))
        with self.assertRaisesRegex(ValueError, "reserved workflow history"):
            workflow.slice_capture_paths(value, "api", ["plans/.fix-runs/run-1/**"])
        legacy = root / "custom-run"
        legacy.mkdir()
        (legacy / "history.json").write_text("mutable history")
        value["_contract_path"] = str(legacy / "contract.json")
        self.assertNotIn("custom-run/history.json", workflow.slice_capture_paths(value, "api", ["**"]))

"""Exercise guarded descriptor traversal, exclusions and symlink races."""

import importlib.util
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[2]

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


state = load("fast_guard_state", HERE / "scripts/ship_state.py")


class GuardedResolutionFastTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="guard-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "allowed/deep").mkdir(parents=True)
        (self.root / "allowed/deep/file").write_text("ok")
        (self.root / "private").mkdir()
        (self.root / "private/secret").write_text("hidden")
        (self.root / "alias").symlink_to("allowed", target_is_directory=True)
        (self.root / "blocked").symlink_to("private", target_is_directory=True)
        (self.root / "relative").symlink_to("allowed/../allowed/deep", target_is_directory=True)
        (self.root / "dangling").symlink_to("missing/child", target_is_directory=True)
        (self.root / "loop-a").symlink_to("loop-b")
        (self.root / "loop-b").symlink_to("loop-a")
        self.policy = ((str(self.root), ("private",)),)

    def test_guard_resolves_allowed_paths_and_rejects_protected_paths(self):
        cases = {"allowed/deep/file": "allowed/deep/file", "alias/deep/file": "allowed/deep/file",
                 "relative/file": "allowed/deep/file", "dangling/new": "missing/child/new",
                 "missing/child/../other": "missing/other", "alias/../allowed/deep/file": "allowed/deep/file",
                 "allowed/deep/file/../file": "allowed/deep/file"}
        for path, target in cases.items():
            with self.subTest(path=path):
                self.assertEqual(self.root / target, state.guard_excluded_paths(self.root / path, self.policy, pinned=True))
        for path in ("blocked/secret", "private/secret", "loop-a"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                state.guard_excluded_paths(self.root / path, self.policy, pinned=True)
        with self.assertRaises(NotADirectoryError):
            state.guard_excluded_paths(self.root / "allowed/deep/file/child", self.policy, pinned=True)
        for path in ("blocked", "private"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                state.guard_excluded_paths(self.root / path, self.policy, pinned=True, scope=True)
        for path, target in (("allowed", "allowed"), ("alias", "allowed"), ("missing", "missing")):
            with self.subTest(path=path):
                self.assertEqual(self.root / target, state.guard_excluded_paths(self.root / path, self.policy,
                                                                               pinned=True, scope=True))

    def test_excluded_child_is_rejected_before_descriptor_stat(self):
        root_info = os.stat(self.root)
        original = os.stat
        def guarded(name, *args, **kwargs):
            descriptor = kwargs.get("dir_fd")
            if name == "private" and descriptor is not None and os.path.samestat(os.fstat(descriptor), root_info):
                self.fail("Excluded directory was inspected")
            return original(name, *args, **kwargs)
        with patch.object(os, "stat", side_effect=guarded):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                state.guard_excluded_paths(self.root / "private/secret", self.policy, pinned=True)

    def test_nested_exclusion_is_enforced_through_a_root_alias(self):
        (self.root / "allowed/private2").mkdir()
        policy = ((str(self.root), ("private",)), (str(self.root / "allowed"), ("private2",)))
        self.assertEqual(self.root / "allowed/deep/file", state.guard_excluded_paths(
            self.root / "alias/deep/file", policy, pinned=True))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            state.guard_excluded_paths(self.root / "alias/private2/secret", policy, pinned=True)

    def test_retargeted_symlink_is_rejected_before_following(self):
        alias = self.root / "alias"
        original = os.readlink
        def swap(name, *args, **kwargs):
            target = original(name, *args, **kwargs)
            if name == "alias" and kwargs.get("dir_fd") is not None:
                alias.unlink()
                alias.symlink_to("private", target_is_directory=True)
            return target
        with patch.object(os, "readlink", side_effect=swap):
            with self.assertRaisesRegex(ValueError, "Symlink changed"):
                state.guard_excluded_paths(alias / "deep/file", self.policy, pinned=True)

    def test_retargeted_symlink_is_rejected_when_inode_is_reused(self):
        alias = self.root / "alias"
        original = os.readlink
        changed = False
        def swap(name, *args, **kwargs):
            nonlocal changed
            target = original(name, *args, **kwargs)
            if name == "alias" and kwargs.get("dir_fd") is not None and not changed:
                changed = True
                alias.unlink()
                alias.symlink_to("private", target_is_directory=True)
            return target
        with patch.object(os, "readlink", side_effect=swap), patch.object(os.path, "samestat", return_value=True):
            with self.assertRaisesRegex(ValueError, "Symlink changed"):
                state.guard_excluded_paths(alias / "deep/file", self.policy, pinned=True)
        self.assertTrue(changed)

    def test_replaced_parent_directory_is_rejected_before_return(self):
        original = os.stat
        changed = False
        def swap(name, *args, **kwargs):
            nonlocal changed
            if name == "file" and kwargs.get("dir_fd") is not None and not changed:
                changed = True
                (self.root / "allowed/deep").rename(self.root / "allowed/moved")
                (self.root / "allowed/deep").mkdir()
            return original(name, *args, **kwargs)
        with patch.object(os, "stat", side_effect=swap):
            with self.assertRaisesRegex(ValueError, "Directory changed"):
                state.guard_excluded_paths(self.root / "allowed/deep/file", self.policy, pinned=True)
        self.assertTrue(changed)

    def test_directory_replaced_by_symlink_is_never_followed(self):
        original_open = os.open
        original_stat = os.stat
        changed = False
        root_info = original_stat(self.root)
        def guarded_open(name, flags, *args, **kwargs):
            nonlocal changed
            descriptor = kwargs.get("dir_fd")
            if (name == "allowed" and descriptor is not None and not changed
                    and os.path.samestat(os.fstat(descriptor), root_info)):
                changed = True
                (self.root / "allowed").rename(self.root / "moved")
                (self.root / "allowed").symlink_to("private", target_is_directory=True)
            return original_open(name, flags, *args, **kwargs)
        def guarded_stat(name, *args, **kwargs):
            if name == "secret":
                self.fail("Followed the substituted symlink")
            return original_stat(name, *args, **kwargs)
        with patch.object(os, "open", side_effect=guarded_open), patch.object(os, "stat", side_effect=guarded_stat):
            with self.assertRaises((ValueError, OSError)):
                state.guard_excluded_paths(self.root / "allowed/secret", self.policy, pinned=True)
        self.assertTrue(changed)

    def test_repeated_traversal_does_not_leak_descriptors(self):
        before = len(os.listdir("/dev/fd"))
        for _ in range(100):
            state.guard_excluded_paths(self.root / "relative/file", self.policy, pinned=True)
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 1)

    def test_deep_guarded_path_uses_bounded_number_of_descriptors(self):
        path = self.root / "allowed"
        for _ in range(80):
            path = path / "x"
            path.mkdir()
        (path / "file").write_text("ok")
        self.assertEqual(path / "file", state.guard_excluded_paths(path / "file", self.policy, pinned=True))

    def test_guard_does_not_reopen_every_parent_for_each_path_component(self):
        path = self.root / "allowed"
        for _ in range(25):
            path = path / "x"
            path.mkdir()
        (path / "file").write_text("ok")
        original = os.open
        with patch.object(os, "open", wraps=original) as opened:
            self.assertEqual(path / "file", state.guard_excluded_paths(path / "file", self.policy, pinned=True))
        self.assertLess(opened.call_count, 8 * len((path / "file").parts))

    def test_descriptor_is_closed_if_directory_validation_fails(self):
        allowed = os.stat(self.root / "allowed")
        original = os.fstat
        def fail_on_allowed(descriptor):
            info = original(descriptor)
            if os.path.samestat(info, allowed):
                raise OSError("simulated descriptor failure")
            return info
        before = len(os.listdir("/dev/fd"))
        with patch.object(os, "fstat", side_effect=fail_on_allowed):
            with self.assertRaisesRegex(OSError, "simulated descriptor failure"):
                state.guard_excluded_paths(self.root / "allowed/deep/file", self.policy, pinned=True)
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 1)

    def test_descriptor_exhaustion_falls_back_to_bounded_traversal(self):
        original = os.open
        failed = False
        def exhaust_once(name, flags, *args, **kwargs):
            nonlocal failed
            if name == "deep" and kwargs.get("dir_fd") is not None and not failed:
                failed = True
                raise OSError(errno.EMFILE, "too many open files")
            return original(name, flags, *args, **kwargs)
        before = len(os.listdir("/dev/fd"))
        with patch.object(os, "open", side_effect=exhaust_once):
            self.assertEqual(self.root / "allowed/deep/file", state.guard_excluded_paths(
                self.root / "allowed/deep/file", self.policy, pinned=True))
        self.assertTrue(failed)
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 1)

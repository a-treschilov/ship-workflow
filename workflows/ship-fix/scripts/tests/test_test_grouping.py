"""Long isolated tests may use separate workers without splitting shared fixtures."""

import importlib.util
from collections import Counter
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).with_name("run_tests.py")
spec = importlib.util.spec_from_file_location("ship_test_grouping", path)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class TestGroupingTests(unittest.TestCase):
    def test_cli_runs_only_requested_identifier_and_rejects_unknown_name(self):
        identifier = "test_test_grouping.TestGroupingTests.test_shards_partition_groups_including_duplicates"
        for jobs in (1, 2):
            result = subprocess.run([sys.executable, "-I", "-B", str(path), "--jobs", str(jobs), identifier],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("Ran 1 test", result.stdout + result.stderr)
        invalid = subprocess.run([sys.executable, "-I", "-B", str(path), "--jobs", "2", "no_such_test_module"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(0, invalid.returncode)
        self.assertIn("no_such_test_module", invalid.stdout + invalid.stderr)

    def test_isolated_tests_split_and_shared_class_remains_together(self):
        class Isolated(unittest.TestCase):
            ship_test_batch_size = 1
            def test_work(self):
                pass

        class Shared(unittest.TestCase):
            ship_test_batch_size = 1
            @classmethod
            def setUpClass(cls):
                pass
            def test_work(self):
                pass

        suite = unittest.TestSuite([*(Isolated("test_work") for _ in range(3)),
                                    *(Shared("test_work") for _ in range(3))])
        batches = runner.groups(suite)
        self.assertEqual([1, 1, 1, 3], sorted(map(len, batches)))

    def test_shards_partition_groups_including_duplicates(self):
        batches = [["a"], ["b", "c"], ["a"], ["d"], ["e"]]
        selected = [batch for index in range(3) for batch in runner.shard_groups(batches, index, 3)]
        self.assertEqual(Counter(map(tuple, batches)), Counter(map(tuple, selected)))
        self.assertEqual(runner.shard_groups(batches, 1, 3), runner.shard_groups(batches, 1, 3))

    def test_discovery_buckets_cover_every_module_group_once(self):
        names = [f"test_{number}.py" for number in range(17)]
        groups_by_name = {name: [[f"{name}:{i}"] for i in range(7)] for name in names}
        selected = []
        for index in range(8):
            modules, shard, count = runner.discovery_selection(names, index, 8, 2)
            batches = [batch for name in modules for batch in groups_by_name[name]]
            selected.extend(runner.shard_groups(batches, shard, count))
        expected = [batch for name in names for batch in groups_by_name[name]]
        self.assertEqual(Counter(map(tuple, expected)), Counter(map(tuple, selected)))

    def test_larger_discovery_bucket_receives_more_shards_without_losing_tests(self):
        names = ["test_a.py", "test_b.py"]
        weights = {"test_a.py": 40, "test_b.py": 4}
        batches = {name: [[f"{name}:{i}"] for i in range(weights[name])] for name in names}
        selected = []
        allocations = Counter()
        for index in range(8):
            modules, shard, count = runner.discovery_selection(names, index, 8, 2, weights)
            allocations[modules[0]] += 1
            selected.extend(runner.shard_groups(batches[modules[0]], shard, count))
        self.assertGreater(allocations["test_a.py"], allocations["test_b.py"])
        self.assertEqual(Counter(map(tuple, batches["test_a.py"] + batches["test_b.py"])),
                         Counter(map(tuple, selected)))

    def test_override_splits_isolated_tests_but_preserves_shared_class(self):
        class Isolated(unittest.TestCase):
            def test_work(self):
                pass

        class Shared(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                pass
            def test_work(self):
                pass

        suite = unittest.TestSuite([*(Isolated("test_work") for _ in range(3)),
                                    *(Shared("test_work") for _ in range(3))])
        self.assertEqual([1, 1, 1, 3], sorted(map(len, runner.groups(suite, batch_size=1))))

    def test_custom_discovery_can_split_but_module_fixtures_cannot(self):
        class Isolated(unittest.TestCase):
            def test_work(self):
                pass

        suite = unittest.TestSuite(Isolated("test_work") for _ in range(3))
        module = sys.modules[__name__]
        with patch.object(module, "load_tests", create=True):
            self.assertEqual([3], list(map(len, runner.groups(suite))))
            self.assertEqual([1, 1, 1], list(map(len, runner.groups(suite, batch_size=1))))
            with patch.object(module, "setUpModule", create=True):
                self.assertEqual([3], list(map(len, runner.groups(suite, batch_size=1))))

    def test_partitioned_loader_preserves_normal_discovery_pattern(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_partition_fixture.py").write_text(
                "import unittest\n"
                "class Example(unittest.TestCase):\n"
                "    def test_one(self): pass\n"
                "def load_tests(loader, tests, pattern):\n"
                "    assert pattern == 'test_*.py'\n"
                "    return tests\n")
            (root / "test_partition_excluded.py").write_text("raise RuntimeError('excluded')\n")
            loader = runner.PartitionedLoader(["test_partition_fixture.py"])
            suite = loader.discover(directory, "test_*.py")
            self.assertEqual([], loader.errors)
            self.assertEqual(1, suite.countTestCases())
            sys.modules.pop("test_partition_fixture", None)


if __name__ == "__main__":
    unittest.main()

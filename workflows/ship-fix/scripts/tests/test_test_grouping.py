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

    def test_category_cli_filters_and_rejects_conflicting_options(self):
        identifier = "test_agent_result.AgentResultTests.test_codex_final_response_and_usage"
        for category, expected in (("unit", "Ran 1 test"), ("integration", "has no tests")):
            result = subprocess.run([sys.executable, "-I", "-B", str(path), "--jobs", "2", "--category", category, identifier],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn(expected, result.stdout + result.stderr)
        result = subprocess.run([sys.executable, "-I", "-B", str(path), "--fast", "--category", "unit"],
                                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot be combined", result.stderr)

    def test_category_registry_has_no_overlap_or_missing_modules(self):
        self.assertFalse(runner.categories.UNIT & runner.categories.INTEGRATION)
        for name in runner.categories.UNIT | runner.categories.INTEGRATION:
            self.assertTrue((path.parent / (name + ".py")).is_file(), name)

    def test_categories_cover_real_discovery_including_custom_load_tests(self):
        code = '''import ast, collections, importlib.util, inspect, os, pathlib, sys, textwrap, unittest
root = pathlib.Path(sys.argv[1]); os.chdir(root); sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location("runner", root / "run_tests.py")
runner = importlib.util.module_from_spec(spec); spec.loader.exec_module(runner)
loader = unittest.TestLoader(); suite = loader.discover(str(root), "test_*.py")
assert not loader.errors, loader.errors
cases = list(runner.flatten(suite))
assert cases
whole = collections.Counter(test.id() for test in cases)
partition = collections.Counter(test.id() for name in ("unit", "integration") for test in cases
                                if runner.categories.matches(test, name))
assert whole == partition, (whole - partition, partition - whole)
names = [p.name for p in root.glob("test_*.py") if p.stem.isidentifier()]
weights = runner.estimated_test_counts(names)
groups_by_bucket = {}
selected = []
for shard in range(128):
    modules, index, count = runner.discovery_selection(names, shard, 128, 32, weights)
    key = tuple(modules)
    if key not in groups_by_bucket:
        bucket_loader = runner.PartitionedLoader(modules)
        bucket_suite = bucket_loader.discover(str(root), "test_*.py")
        assert not bucket_loader.errors, bucket_loader.errors
        groups_by_bucket[key] = runner.groups(bucket_suite, batch_size=1)
    selected.extend(identifier for group in runner.shard_groups(groups_by_bucket[key], index, count)
                    for identifier in group)
shards = collections.Counter(selected)
assert whole == shards, (whole - shards, shards - whole)
amendment = unittest.defaultTestLoader.loadTestsFromName("test_amendment_plan_gap_real")
amendment_cases = list(runner.flatten(amendment))
assert len(amendment_cases) == 3
assert sorted(map(len, runner.groups(amendment))) == [1, 1, 1]
for test in cases:
    method = getattr(type(test), test._testMethodName)
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
    except IndentationError:
        source = pathlib.Path(inspect.getsourcefile(method)).read_text()
        module_tree = ast.parse(source)
        tree = next(node for node in ast.walk(module_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == method.__name__
                    and node.lineno <= method.__code__.co_firstlineno <= node.end_lineno)
    except (OSError, TypeError):
        continue
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
                and node.func.attr.startswith(("test_", "exercise_"))):
            assert hasattr(type(test), node.func.attr), (test.id(), node.func.attr)
'''
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(path.parent)],
                                capture_output=True, text=True, timeout=90)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_cli_runs_only_requested_identifier_and_rejects_unknown_name(self):
        identifier = "test_test_grouping_unit.TestGroupingUnitTests.test_shards_partition_groups_including_duplicates"
        for jobs in (1, 2):
            result = subprocess.run([sys.executable, "-I", "-B", str(path), "--jobs", str(jobs), identifier],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("Ran 1 test", result.stdout + result.stderr)
        invalid = subprocess.run([sys.executable, "-I", "-B", str(path), "--jobs", "2", "no_such_test_module"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(0, invalid.returncode)
        self.assertIn("no_such_test_module", invalid.stdout + invalid.stderr)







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

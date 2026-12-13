"""Check cached loading across concurrent callers and independent installations."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import shutil
from pathlib import Path
import tempfile
import unittest


path = Path(__file__).resolve().parents[2] / "lib" / "module_loader.py"
spec = importlib.util.spec_from_file_location("test_module_loader_helper", path)
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)


class ModuleLoaderTests(unittest.TestCase):
    def test_concurrent_load_executes_once_and_aliases_are_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "example.py"
            counter = Path(directory) / "counter"
            source.write_text(
                "from pathlib import Path\n"
                f"counter = Path({str(counter)!r})\n"
                "counter.write_text(counter.read_text() + 'x' if counter.exists() else 'x')\n"
            )
            with ThreadPoolExecutor(max_workers=8) as executor:
                modules = list(executor.map(lambda _: loader.load("fixture", source), range(32)))
            self.assertTrue(all(module is modules[0] for module in modules))
            self.assertEqual("x", counter.read_text())
            other_alias = loader.load("other_fixture", source)
            self.assertIsNot(other_alias, modules[0])
            self.assertEqual("xx", counter.read_text())

    def test_independent_installed_workflows_keep_modules_separate(self):
        workflow_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            copies = []
            for name in ("first", "second"):
                target = Path(directory) / name
                shutil.copytree(workflow_root, target, ignore=shutil.ignore_patterns("tests", "__pycache__"))
                source = target / "lib" / "agent_operation.py"
                spec = importlib.util.spec_from_file_location("installed_operation", source)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                copies.append(module)
            self.assertIsNot(copies[0].operation_journal, copies[1].operation_journal)
            self.assertIsNot(copies[0].runtime_access, copies[1].runtime_access)
            self.assertIs(copies[0].operation_journal, copies[0].load("operation_journal"))

    def test_distinct_paths_and_failed_import_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first" / "example.py"
            second = Path(directory) / "second" / "example.py"
            first.parent.mkdir()
            second.parent.mkdir()
            first.write_text("value = 1\n")
            second.write_text("value = 2\n")
            self.assertEqual(1, loader.load("same_name", first).value)
            self.assertEqual(2, loader.load("same_name", second).value)
            failing = Path(directory) / "failure.py"
            failing.write_text("raise RuntimeError('failed')\n")
            with self.assertRaisesRegex(RuntimeError, "failed"):
                loader.load("failed_fixture", failing)
            failing.write_text("value = 42\n")
            self.assertEqual(42, loader.load("failed_fixture", failing).value)


if __name__ == "__main__":
    unittest.main()

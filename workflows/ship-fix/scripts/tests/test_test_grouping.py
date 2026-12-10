"""Long isolated tests may use separate workers without splitting shared fixtures."""

import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).with_name("run_tests.py")
spec = importlib.util.spec_from_file_location("ship_test_grouping", path)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class TestGroupingTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

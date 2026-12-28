"""A controller launch is recorded before its child can be started."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from lifecycle_fixtures import workflow


spec = importlib.util.spec_from_file_location("ship_test_launch_journal",
    Path(__file__).resolve().parents[2] / "lib/operation_journal.py")
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)
path = Path(__file__).resolve().parents[2] / "lib/controller_launch_fence.py"
spec = importlib.util.spec_from_file_location("ship_test_controller_launch_fence", path)
fence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fence)


class ControllerLaunchFenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name).resolve() / "launches"
        self.common = {"workflow": workflow, "journal": journal, "guard": lambda _name: None,
                       "verify": lambda: None}
        self.binding = {"contract_sha256": "a" * 64, "config_sha256": "b" * 64,
                        "deadline_at": "2030-01-01T00:00:00+00:00"}

    def reserve(self, status=None):
        return fence.reserve(self.path, **self.common, **self.binding, status_sha256=status)

    def test_unconfirmed_launch_cannot_be_repeated(self):
        first = self.reserve("c" * 64)
        self.assertEqual(1, first["number"])
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            self.reserve("c" * 64)
        self.assertEqual(["intent-1.json"], sorted(item.name for item in self.path.iterdir()))

    def test_recorded_controller_result_reconciles_unconfirmed_launch(self):
        self.reserve("c" * 64)
        self.assertEqual(2, fence.reserve(self.path, **self.common, **self.binding,
                                          status_sha256="d" * 64, reconcile=True)["number"])
        result = json.loads((self.path / "result-1.json").read_text())
        self.assertEqual(("reconciled", "d" * 64), (result["outcome"], result["status_sha256"]))

    def test_known_spawn_failure_can_retry_without_new_status(self):
        first = self.reserve()
        fence.confirm(self.path, first, None, **self.common, outcome="failed", recovery={"status": "running"})
        self.assertEqual(2, self.reserve()["number"])

    def test_exhausted_spawn_failure_cannot_retry(self):
        first = self.reserve()
        fence.confirm(self.path, first, None, **self.common, outcome="failed", recovery={"status": "blocked"})
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.reserve()

    def test_new_launch_requires_a_new_recorded_status(self):
        first = self.reserve("c" * 64)
        fence.confirm(self.path, first, 123, **self.common)
        with self.assertRaisesRegex(ValueError, "no new recorded result"):
            self.reserve("c" * 64)
        second = self.reserve("d" * 64)
        self.assertEqual(2, second["number"])
        self.assertEqual(3, len(list(self.path.iterdir())))

    def test_confirmed_cancellation_can_be_retried_without_a_new_status(self):
        first = self.reserve("c" * 64)
        fence.confirm(self.path, first, 123, **self.common, outcome="cancelled")
        observed = fence.observe(self.path, **{key: value for key, value in self.common.items() if key != "verify"},
                                 **self.binding, status_sha256="c" * 64)
        self.assertEqual("cancelled", observed["status"])
        self.assertEqual(2, self.reserve("c" * 64)["number"])

    def test_changed_result_or_deadline_is_not_adopted(self):
        first = self.reserve()
        fence.confirm(self.path, first, 123, **self.common)
        result = self.path / "result-1.json"
        original = result.read_bytes()
        record = json.loads(original)
        record["intent_sha256"] = "0" * 64
        result.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "result changed"):
            self.reserve("d" * 64)
        result.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "intent changed"):
            fence.reserve(self.path, **self.common, **{**self.binding, "deadline_at": "2031-01-01T00:00:00+00:00"},
                          status_sha256="d" * 64)

    def test_failure_after_intent_publication_remains_unconfirmed(self):
        calls = []
        def verify():
            calls.append(None)
            if len(calls) == 2:
                raise ValueError("Controller changed")
        with self.assertRaisesRegex(ValueError, "Controller changed"):
            fence.reserve(self.path, **{**self.common, "verify": verify}, **self.binding, status_sha256=None)
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            self.reserve()

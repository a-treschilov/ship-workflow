"""Route attributed check failures only to their observed original writers."""

import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest

from lifecycle_context import workflow


spec = importlib.util.spec_from_file_location("slice_failed_check_routing", Path(__file__).resolve().parents[2]
                                              / "lib" / "slice_failed_check_routing.py")
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)


class SliceFailedCheckRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.names = workflow.state.PathNames(Path(self.temp.name))
        self.items = {"core": {"write_scope": ["src/core.py"], "depends_on": []},
                      "api": {"write_scope": ["src/api.py"], "depends_on": ["core"]},
                      "ui": {"write_scope": ["ui/view.py"], "depends_on": ["api"]}}
        self.observations = [{"check_id": "gate.tests", "status": "attributed", "paths": ["src/core.py"],
                              "assertion": "The failure follows this source change", "sites": ["failure.log", "src/core.py"]}]
        self.owners = {self.names.key("src/core.py"): ["core"]}
        self.scope = set(self.names.keys(["src/core.py", "src/api.py", "ui/view.py"]))

    def route(self):
        return routing.route(self.observations, {"gate.tests"}, self.items, self.owners, self.names, self.scope,
                             workflow=workflow)

    def test_single_writer_and_transitive_dependents(self):
        result = self.route()
        self.assertEqual("ready", result["status"])
        self.assertEqual(["core"], result["edited_slices"])
        self.assertEqual(["api", "ui"], result["dependent_slices"])
        self.assertEqual(["core"], result["findings"][0]["owner_slices"])
        self.assertEqual({"core": ["src/core.py"]}, result["edit_paths"])

    def test_execution_order_respects_the_checked_dependency_graph(self):
        result = routing.route(self.observations, {"gate.tests"}, self.items, self.owners, self.names, self.scope,
                               workflow=workflow, groups=[["core"], ["api"], ["ui"]])
        self.assertEqual(["core", "api", "ui"], result["execution_order"])
        with self.assertRaisesRegex(ValueError, "violates dependencies"):
            routing.route(self.observations, {"gate.tests"}, self.items, self.owners, self.names, self.scope,
                          workflow=workflow, groups=[["ui"], ["api"], ["core"]])

    def test_unowned_or_shared_file_is_not_routed(self):
        for owners in ([], ["core", "api"]):
            self.owners[self.names.key("src/core.py")] = owners
            if len(owners) > 1:
                self.items["api"]["write_scope"].append("src/core.py")
            self.assertEqual("needs-routing", self.route()["status"])

    def test_unverified_or_incomplete_attribution_is_not_routed(self):
        for change in ({"status": "unverified"}, {"paths": []}, {"sites": []}):
            original = copy.deepcopy(self.observations)
            self.observations[0].update(change)
            self.assertEqual("needs-routing", self.route()["status"])
            self.observations = original

    def test_owner_outside_approved_scope_or_unsafe_path_is_rejected(self):
        self.owners[self.names.key("src/core.py")] = ["api"]
        with self.assertRaisesRegex(ValueError, "outside its approved slice"):
            self.route()
        self.observations[0]["paths"] = ["../escape"]
        with self.assertRaises(ValueError):
            self.route()

    def test_all_failed_checks_require_distinct_observations(self):
        with self.assertRaisesRegex(ValueError, "every failed check"):
            routing.route(self.observations, {"gate.tests", "gate.lint"}, self.items, self.owners, self.names,
                          self.scope, workflow=workflow)
        self.observations.append(copy.deepcopy(self.observations[0]))
        with self.assertRaisesRegex(ValueError, "Invalid independent"):
            self.route()


if __name__ == "__main__":
    unittest.main()

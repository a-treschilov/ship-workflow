"""Keep archive index changes limited to independently classified candidates."""

import importlib.util
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_index_selection.py"
spec = importlib.util.spec_from_file_location("test_archive_index_selection", MODULE)
selection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selection)
spec = importlib.util.spec_from_file_location("test_index_review", MODULE.with_name("autonomous_index_review.py"))
index_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(index_review)


class ArchiveIndexSelectionTests(unittest.TestCase):
    def setUp(self):
        self.digest = "a" * 64
        self.inventory = {"documents": [{"path": "/project/README.md", "before_sha256": "b" * 64,
            "baseline_path": "/run/readme.bin", "baseline_sha256": "b" * 64,
            "preview_path": "/run/index-preview.md", "preview_sha256": "c" * 64, "links": 1},
            {"path": "/project/notes.md", "before_sha256": "d" * 64,
             "baseline_path": "/run/notes.bin", "baseline_sha256": "d" * 64, "unresolved": "plain mention"}]}
        self.report = {"schema_version": 1, "inventory_sha256": self.digest, "whole_inventory_inspected": True,
                       "documents": [{"path": "/project/README.md", "before_sha256": "b" * 64,
                                      "decision": "update", "reason": "Index link points to the plan."},
                                     {"path": "/project/notes.md", "before_sha256": "d" * 64,
                                      "decision": "ignore", "reason": "A code example, not an index."}]}

    def validate(self):
        return selection.validate(self.report, self.inventory, self.digest)

    def test_selects_only_actual_indexes_and_can_leave_unknowns_unresolved(self):
        self.assertEqual({"status": "ready", "update_paths": ["/project/README.md"],
                          "ignored_paths": ["/project/notes.md"], "unresolved_paths": []}, self.validate())
        self.report["documents"][1]["decision"] = "unresolved"
        self.assertEqual("unresolved", self.validate()["status"])

    def test_refuses_missing_stale_duplicate_or_unprepared_updates(self):
        self.inventory["documents"][0]["baseline_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.validate()
        self.inventory["documents"][0]["baseline_sha256"] = "b" * 64
        row = self.report["documents"].pop()
        with self.assertRaisesRegex(ValueError, "every candidate"):
            self.validate()
        self.report["documents"].append({**row, "before_sha256": "e" * 64})
        with self.assertRaisesRegex(ValueError, "stale"):
            self.validate()
        self.report["documents"][-1] = {**row, "decision": "update"}
        with self.assertRaisesRegex(ValueError, "resolved preview"):
            self.validate()
        self.report["documents"][-1] = row
        self.report["documents"].append(row)
        with self.assertRaisesRegex(ValueError, "duplicated"):
            self.validate()

    def test_empty_inventory_requires_an_explicit_empty_selection(self):
        self.inventory["documents"] = []
        self.report["documents"] = []
        self.assertEqual("ready", self.validate()["status"])
        self.report["whole_inventory_inspected"] = False
        with self.assertRaises(ValueError):
            self.validate()

    def test_recorded_task_has_one_canonical_binding_and_accepts_fenced_json(self):
        context = {"CONTRACT_PATH": "/run/contract.json", "INVENTORY_SHA256": self.digest}
        marker = index_review.marker(context)
        prompt = "RESULT_MODE=archive-index-selection\n" + marker + "\n"
        self.assertEqual(context, index_review.recorded_context(prompt))
        with self.assertRaisesRegex(ValueError, "unique binding"):
            index_review.recorded_context(prompt + marker + "\n")
        self.assertEqual({"schema_version": 1}, index_review.decode('```json\n{"schema_version":1}\n```'))


if __name__ == "__main__":
    unittest.main()

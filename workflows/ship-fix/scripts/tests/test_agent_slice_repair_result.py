import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib/agent_slice_repair_result.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repair_result", path)
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)


class SliceRepairResultTests(unittest.TestCase):
    def test_accepts_only_the_assigned_round_and_artifact_directories(self):
        handoff = {"applied": "/run/round/round-2-applied.json", "capsule": "/run/evidence/draft.json",
                   "matrix": "/run/evidence/matrix/new.json"}
        applied, draft, matrix = result.handoff_paths(handoff, "/run/evidence", "/run/round", 2)
        self.assertEqual(Path(handoff["applied"]), applied)
        self.assertEqual(Path(handoff["capsule"]), draft)
        self.assertEqual(Path(handoff["matrix"]), matrix)
        for field, path in (("applied", "/run/round/round-1-applied.json"),
                            ("capsule", "/run/evidence/../outside"),
                            ("capsule", "/run/evidence"),
                            ("matrix", "/run/evidence/matrix/../outside.json"),
                            ("matrix", "/run/evidence/matrix/bad\0.json")):
            with self.subTest(field=field, path=path), self.assertRaises(ValueError):
                result.handoff_paths({**handoff, field: path}, "/run/evidence", "/run/round", 2)

    def test_prompt_binds_the_original_author_and_exact_review(self):
        value = {"repo_paths": {"api": "/repo"}}
        previous = {"source_manifest": "/run/source", "review_path": "/run/review", "latest_review_round": 2,
                    "author_agent_id": "author-1"}
        prompt = result.bound_prompt(value, "api", "slice-a", "/run/state", previous, "/run/task", "sha")
        self.assertIn('"slice_id": "slice-a"', prompt)
        self.assertIn('"author_agent_id": "author-1"', prompt)
        self.assertIn('"review_path": "/run/review"', prompt)


if __name__ == "__main__":
    unittest.main()

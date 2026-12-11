"""Repo finding refreshes must stay within the assigned immutable round."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest


path = Path(__file__).resolve().parents[2] / "lib/slice_followup_refresh.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_followup_refresh", path)
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


class SliceFollowupRefreshTests(unittest.TestCase):
    def test_only_last_writer_refreshes_every_original_finding(self):
        auth = {"execution_order": ["a", "b"], "edit_paths": {"a": ["a.txt"], "b": ["b.txt"]},
                "finding_slices": {"api-1": ["a"], "api-2": ["b"]},
                "review_path": "/run/review.json", "review_sha256": "review"}
        reservation = {"authorization": auth, "record": {"authorization_path": "/run/auth.json",
                       "authorization_sha256": "auth"}, "path": "/run/reservation.json", "sha256": "reservation"}
        current = {"slice_id": "a", "authorization_path": "/run/auth.json", "authorization_sha256": "auth"}
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow = SimpleNamespace(require=require, guard_path=lambda *args: None,
                                   guarded_load=lambda *args: current,
                                   guarded_sha=lambda *args: "checkpoint")
        first = refresh.context("/run/contract.json", {}, "repo", "a", {"integration_path": "/run/checkpoint"},
                                "phase-a", workflow=workflow, reservation=reservation)
        self.assertEqual(["api-1"], first["finding_ids"])
        self.assertNotIn("refresh_all", first)
        current["slice_id"] = "b"
        legacy = refresh.context("/run/contract.json", {}, "repo", "b", {"integration_path": "/run/checkpoint"},
                                 "phase-b", workflow=workflow, reservation=reservation)
        self.assertNotIn("refresh_all", legacy)
        self.assertEqual(["api-2"], legacy["finding_ids"])
        last = refresh.context("/run/contract.json", {}, "repo", "b", {"integration_path": "/run/checkpoint"},
                               "phase-b", workflow=workflow, reservation=reservation, refresh_all=True)
        self.assertTrue(last["refresh_all"])
        self.assertEqual(["api-1", "api-2"], last["finding_ids"])
        current["slice_id"] = "a"
        with self.assertRaises(ValueError):
            refresh.context("/run/contract.json", {}, "repo", "a", {"integration_path": "/run/checkpoint"},
                            "phase-a", workflow=workflow, reservation=reservation, refresh_all=True)

    def test_rejects_foreign_round_and_path_escape(self):
        context = {"round_dir": "/run/repo-refresh-round"}
        expected = "/run/repo-refresh-round/round-2-applied.json"
        self.assertEqual(Path(expected), refresh.applied_path({"repo_applied": expected}, context, 2))
        for value in ("/run/repo-refresh-round/round-1-applied.json", "/run/repo-refresh-round/../other.json",
                      "relative.json", "/run/repo-refresh-round/bad\0.json"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                refresh.applied_path({"repo_applied": value}, context, 2)

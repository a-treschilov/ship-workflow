"""Slicer authorization decisions before any operation is created."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib/autonomous_slicer.py"
spec = importlib.util.spec_from_file_location("ship_test_slicer_unit", path)
slicer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(slicer)


class AutonomousSlicerUnitTests(unittest.TestCase):
    def test_slicer_does_not_accept_changed_authorization_or_context(self):
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = {"schema_version": 1, "workflow": "fix", "original_request": "fix behavior",
                   "repositories": [{"id": "api", "path": "/repo"}], "read_policy": policy}
        candidate = {"workflow": "fix", "repos": ["api"], "repo_paths": {"api": "/repo"},
                     **policy, "autonomy": {"approved_by": "user", "user_authorization": "different",
                                           "approved_at": "2026-01-01T00:00:00Z"}}
        planner = SimpleNamespace(context_module=SimpleNamespace(build=lambda *args, **kwargs: context))
        with patch.object(slicer, "planner_module", return_value=planner), \
             patch.object(slicer, "operation_identity") as operation:
            with self.assertRaisesRegex(ValueError, "authorized context"):
                slicer.advance("/project", context, candidate, "api", "codex", "/codex",
                               authorization="implement", approved_at="2026-01-01T00:00:00Z")
            operation.assert_not_called()

            candidate["autonomy"]["user_authorization"] = "implement"
            planner.context_module.build = lambda *args, **kwargs: {**context, "original_request": "changed"}
            with self.assertRaisesRegex(ValueError, "context no longer matches"):
                slicer.advance("/project", context, candidate, "api", "codex", "/codex",
                               authorization="implement", approved_at="2026-01-01T00:00:00Z")
            operation.assert_not_called()

            planner.context_module.build = lambda *args, **kwargs: context
            operation.side_effect = RuntimeError("operation boundary")
            with self.assertRaisesRegex(RuntimeError, "operation boundary"):
                slicer.advance("/project", context, candidate, "api", "codex", "/codex",
                               authorization="implement", approved_at="2026-01-01T00:00:00Z")
            operation.assert_called_once()

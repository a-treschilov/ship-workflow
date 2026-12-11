"""An active writer may change pending status while the checkpoint stays immutable."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "ship_test_checkpoint_race_dispatch", Path(__file__).resolve().parents[2] / "lib" / "slice_repo_repair_dispatch.py")
dispatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dispatch)


class SliceRepoCheckpointRaceTests(unittest.TestCase):
    def prepare_with_second(self, *, changed_checkpoint=False):
        record = {"authorization_path": "/run/auth.json", "authorization_sha256": "a" * 64,
                  "mode": "repair", "author_agent_id": "author"}
        ready = {"status": "ready", "path": "/run/checkpoint.json", "sha256": "b" * 64, "record": record}
        pending = {**ready, "status": "pending-edits"}
        if changed_checkpoint:
            pending["sha256"] = "d" * 64
        auth = {"review_path": "/run/review.json", "review_sha256": "c" * 64}
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow = SimpleNamespace(
            contract=lambda _: {}, require=require,
            history=lambda *_: [(None, None, {"author_agent_id": "author", "implementation_phase_id": "impl"})],
            guard_path=lambda *_: None,
            guarded_load=lambda path, _: ({"status": "passed", "agent_id": "author"}
                                          if str(path).endswith("-end.json") else {}),
            guarded_sha=lambda *_: "c" * 64,
        )
        observed = {"status": "result", "agent": {"status": "completed", "session_id": "author"}}
        with patch.object(dispatch.checkpoint, "publish", side_effect=[ready, pending]), \
             patch.object(dispatch.authorization, "verify_historical", return_value=auth), \
             patch.object(dispatch.agent, "load_task", return_value={"role": "implementer", "host": "codex", "role_sha256": "role"}), \
             patch.object(dispatch.agent, "inspect", return_value=observed), \
             patch.object(dispatch, "bound_prompt", return_value="prompt"):
            result = dispatch.prepare(Path("/run/contract.json"), "repo", "a", "codex", workflow=workflow, journal=None)
        return result

    def test_unchanged_checkpoint_with_new_pending_edits_yields(self):
        self.assertEqual("running", self.prepare_with_second()["status"])

    def test_changed_checkpoint_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "checkpoint changed"):
            self.prepare_with_second(changed_checkpoint=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceRepoCheckpointRaceTests(name) for name in (
        "test_unchanged_checkpoint_with_new_pending_edits_yields", "test_changed_checkpoint_is_rejected"))

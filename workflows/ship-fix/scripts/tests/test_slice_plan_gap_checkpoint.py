"""A plan-gap checkpoint binds accepted authors, siblings and source."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_checkpoint.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_checkpoint", path)
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


class SlicePlanGapCheckpointTests(unittest.TestCase):
    def test_requires_reserved_pass_and_unchanged_accepted_siblings(self):
        value = {"run_id": "r"}
        original = {"a": {"state_path": "/run/api/slices/a/state.json", "state_sha256": "a-sha"},
                    "b": {"state_path": "/run/api/slices/b/state.json", "state_sha256": "b-sha"}}
        auth = {"execution_order": ["a", "b"], "starting_slices": original, "previous_state_path": "/run/api/state.json",
                "previous_state_sha256": "state-sha", "start_manifest_path": "/run/start.json", "write_scopes": {"a": ["a.txt"]},
                "user_authorization": "run plan", "contract_sha256": "contract-sha", "schedule_sha256": "schedule-sha"}
        reserved = {"path": "/run/reservation", "sha256": "reservation-sha", "record": {
            "authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
            "state_path": "/run/api/state.json", "state_sha256": "state-sha"}}
        previous = {"scope": ["a.txt", "b.txt"], "source_scope": [], "excludes": []}
        events = {"api": (Path("/run/api/state.json"), previous),
                  "a": (Path(original["a"]["state_path"]), {"status": "accepted", "author_agent_id": "author-a",
                           "source_manifest": "/run/a.json", "touched": ["a.txt"]}),
                  "b": (Path(original["b"]["state_path"]), {"status": "accepted", "author_agent_id": "author-b",
                           "source_manifest": "/run/b.json", "touched": ["b.txt"]})}
        workflow = Mock()
        workflow.VERSION = 2
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = value
        value["repo_paths"] = {"api": "/repo"}
        workflow.history.side_effect = lambda path, _value: [(1, *events[Path(path).name])]
        hashes = {"/run/api/state.json": "state-sha", original["a"]["state_path"]: "a-sha",
                  original["b"]["state_path"]: "b-sha", "/run/new.json": "start-sha"}
        workflow.guarded_sha.side_effect = lambda path, _value: hashes[str(path)]
        workflow.guarded_resolve.side_effect = lambda path, _value: Path(path)
        source = {"head": "head", "files": {"a.txt": "a", "b.txt": "b"}}
        workflow.manifest.return_value = source
        names = workflow.source_names.return_value
        names.changed.return_value = set()
        names.keys.side_effect = lambda values: set(values)
        names.files.side_effect = lambda files: files
        authorization = Mock()
        authorization.verify_historical.return_value = auth
        reservation = Mock()
        reservation.pending.return_value = reserved
        with patch.object(checkpoint, "load", side_effect=lambda name: authorization if name.endswith("authorization") else reservation):
            result = checkpoint.derive("/run/contract.json", "api", "/run/auth", "auth-sha", "a", "/run/new.json", workflow=workflow)
            self.assertEqual("repair", result["mode"])
            self.assertEqual("author-a", result["author_agent_id"])
            workflow.fresh.assert_called_once()
            current = {"head": "head", "files": {"a.txt": "new", "b.txt": "b"}}
            workflow.state.capture.return_value = current
            names.changed.side_effect = lambda first, second, **kwargs: {"a.txt"} if second is current else set()
            workflow.in_scope.return_value = True
            active = checkpoint.derive("/run/contract.json", "api", "/run/auth", "auth-sha", "a", "/run/new.json",
                                       workflow=workflow, pending_paths=["a.txt"])
            self.assertEqual("author-a", active["author_agent_id"])
            with self.assertRaisesRegex(ValueError, "unprepared or unauthorized"):
                checkpoint.derive("/run/contract.json", "api", "/run/auth", "auth-sha", "a", "/run/new.json",
                                  workflow=workflow, pending_paths=[])
            hashes[original["b"]["state_path"]] = "changed"
            with self.assertRaisesRegex(ValueError, "changed before its turn"):
                checkpoint.derive("/run/contract.json", "api", "/run/auth", "auth-sha", "a", "/run/new.json", workflow=workflow)


if __name__ == "__main__":
    unittest.main()

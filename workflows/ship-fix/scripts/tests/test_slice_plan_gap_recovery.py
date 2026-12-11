"""Repository recovery requires real reaccepted contributors and rejects foreign edits."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_recovery.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_recovery", path)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class SlicePlanGapRecoveryTests(unittest.TestCase):
    def test_only_reaccepted_contributor_changes_can_enter_recovery(self):
        value = {"run_id": "r"}
        auth = {"previous_state_path": "/run/api/repo-state", "previous_state_sha256": "repo-sha",
                "start_manifest_path": "/run/original", "start_manifest_sha256": "original-sha",
                "assessment_path": "/run/gap", "assessment_sha256": "gap-sha", "write_scopes": {"a": ["a.txt"]},
                "execution_order": ["a", "b"], "recertify_slices": ["b"], "criterion_slices": {"c1": ["a"]},
                "starting_slices": {"a": {"state_path": "/run/a0", "state_sha256": "a0-sha"},
                                    "b": {"state_path": "/run/b0", "state_sha256": "b0-sha"}}}
        reserved = {"path": "/run/reserved", "sha256": "reserved-sha", "record": {
            "authorization_path": "/run/auth", "authorization_sha256": "auth-sha"}}
        events = {"api": (Path("/run/api/repo-state"), {"status": "gates-passed"}),
                  "a": (Path("/run/a1"), {"status": "accepted", "integration_path": "/run/check-a",
                        "source_manifest": "/run/final", "touched": ["a.txt"]}),
                  "b": (Path("/run/b1"), {"status": "accepted", "integration_path": "/run/check-b",
                        "source_manifest": "/run/final", "touched": ["b.txt"]})}
        checkpoint_records = {"a": {"authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
                                     "previous_state_path": "/run/a0", "previous_state_sha256": "a0-sha"},
                              "b": {"authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
                                     "previous_state_path": "/run/b0", "previous_state_sha256": "b0-sha"}}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = value
        workflow.history.side_effect = lambda path, _value: [(1, *events[Path(path).name])]
        hashes = {"/run/api/repo-state": "repo-sha", "/run/original": "original-sha",
                  "/run/a1": "a1-sha", "/run/b1": "b1-sha", "/run/check-a": "check-a-sha", "/run/check-b": "check-b-sha"}
        workflow.guarded_sha.side_effect = lambda path, _value: hashes[str(path)]
        workflow.state.MISSING = {"kind": "missing"}
        original = {"repo_path": "/repo", "head": None, "files": {"a.txt": "old", "b.txt": "same"}}
        final = {"repo_path": "/repo", "head": None, "files": {"a.txt": "new", "b.txt": "same"}}
        workflow.manifest.side_effect = lambda _value, _repo, path: original if str(path) == "/run/original" else final
        names = workflow.source_names.return_value
        names.files.side_effect = lambda files: files
        names.keys.side_effect = lambda paths: set(paths)
        names.changed.side_effect = lambda before, after, **kwargs: {
            path for path in set(before["files"]) | set(after["files"]) if before["files"].get(path) != after["files"].get(path)}
        authorization, reservation, checkpoint = Mock(), Mock(), Mock()
        authorization.verify_historical.return_value = auth
        reservation.pending.return_value = reserved
        checkpoint.verify_historical.side_effect = lambda _contract, _repo, identifier, *args, **kwargs: checkpoint_records[identifier]
        modules = {"slice_plan_gap_authorization": authorization, "slice_plan_gap_reservation": reservation,
                   "slice_plan_gap_checkpoint": checkpoint}
        with patch.object(recovery, "load", side_effect=lambda name: modules[name]):
            result = recovery.prepare("/run/contract.json", "api", "/run/auth", "auth-sha", final, workflow=workflow)
            self.assertEqual(["a.txt"], result["changed_paths"])
            final["files"]["foreign.txt"] = "unexpected"
            with self.assertRaisesRegex(ValueError, "outside reaccepted contributing slices"):
                recovery.prepare("/run/contract.json", "api", "/run/auth", "auth-sha", final, workflow=workflow)


if __name__ == "__main__":
    unittest.main()

"""Gate repairs retain the source that integration acceptance must recheck."""

import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest


PATH = Path(__file__).resolve().parents[2] / "lib" / "autonomous_slice_gate_repair.py"
SPEC = importlib.util.spec_from_file_location("slice_gate_capture_test", PATH)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
PROOF_SPEC = importlib.util.spec_from_file_location("slice_gate_capsule_test", PATH.with_name("agent_slice_gate_proof.py"))
proof = importlib.util.module_from_spec(PROOF_SPEC)
PROOF_SPEC.loader.exec_module(proof)


class SliceGateCaptureTests(unittest.TestCase):
    def test_integration_capture_keeps_sibling_and_detects_later_change(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "a.txt").write_text("repaired\n")
            (repo / "b.txt").write_text("accepted sibling\n")
            state = gate.workflow.state
            original = state.capture(repo, ["a.txt", "b.txt"])
            records = {"checkpoint": {"authorization_path": "authority", "start_manifest": "start"},
                       "authority": {"kind": "autonomous-slice-plan-gap-v1"}}
            workflow = SimpleNamespace(state=state, guarded_load=lambda path, value: records[path],
                manifest=lambda value, repo, path: original, repo_read_excludes=lambda value, repo: [],
                read_policy=lambda value: [])
            value = {"repo_paths": {"repo": str(repo)}}
            for kind in ("autonomous-slice-plan-gap-v1", "autonomous-slice-failed-check-v2"):
                with self.subTest(kind=kind):
                    records["authority"]["kind"] = kind
                    result = gate.capture_repair_source(value, "repo", {"integration_path": "checkpoint"}, ["a.txt"], workflow=workflow)
                    self.assertEqual(original, result)
            (repo / "b.txt").write_text("intervening edit\n")
            changed = state.capture(repo, ["a.txt", "b.txt"])
            with self.assertRaises(ValueError):
                state.match_source(result, changed)

    def test_scoped_capsule_rejects_changed_or_missing_author_files(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "a.txt").write_text("author result\n")
            (repo / "b.txt").write_text("sibling result\n")
            state = gate.workflow.state
            manifest = state.capture(repo, ["a.txt"])
            final = state.capture(repo, ["a.txt", "b.txt"])
            names = state.PathNames(repo, [])
            workflow = SimpleNamespace(state=state, require=state.require)
            def validate(capsule, source, touched):
                proof.validate_capsule_source(capsule, source, touched, workflow=workflow, names=names,
                                              integration=True, read_excludes=[])
            validate(manifest, final, ["a.txt"])
            with self.assertRaises(ValueError):
                validate({**manifest, "repo_path": "/other/repository"}, final, ["a.txt"])
            with self.assertRaises(ValueError):
                validate({**manifest, "head": "different-head"}, final, ["a.txt"])
            with self.assertRaises(ValueError):
                proof.validate_capsule_source(manifest, final, ["a.txt"], workflow=workflow, names=names,
                                              integration=False, read_excludes=[])
            with self.assertRaises(ValueError):
                validate(manifest, final, ["a.txt", "b.txt"])
            (repo / "a.txt").write_text("intervening edit\n")
            with self.assertRaises(ValueError):
                validate(manifest, state.capture(repo, ["a.txt", "b.txt"]), ["a.txt"])


if __name__ == "__main__":
    unittest.main()

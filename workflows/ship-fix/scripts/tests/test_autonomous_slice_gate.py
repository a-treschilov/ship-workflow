"""Exercise the whole-repository gate over real accepted slice histories."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from test_agent_review import SliceAgentReviewTests, workflow

path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate.py"
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_gate", path)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
spec = importlib.util.spec_from_file_location("ship_test_slice_integration", path.with_name("slice_integration_matrix.py"))
integration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(integration)


class AutonomousSliceGateTests(SliceAgentReviewTests):
    def prepare_accepted(self):
        self.repo_move("initialized", source_manifest=self.initial_repo)
        proof = self.evidence("env.runtime", "static", source=self.initial_repo)
        self.repo_move("ready", source_manifest=self.initial_repo, preflight_path=self.save(
            "preflight.json", self.artifact(status="passed", evidence_paths=[proof])))
        self.accept("a", "a.txt")
        self.accept("b", "b.txt")

    def test_gate_requires_current_accepted_slices_and_reuses_identical_result(self):
        self.prepare_accepted()
        first = gate.advance(self.project, self.contract, "api")
        self.assertEqual("slice-gate-passed", first["status"])
        self.assertEqual(first, gate.advance(self.project, self.contract, "api"))
        record = json.loads(Path(first["gate_path"]).read_text())
        self.assertEqual({"a", "b"}, set(record["slice_authors"]))
        altered = dict(record)
        altered["slice_authors"] = {"a": "forged", "b": "author-b"}
        Path(first["gate_path"]).write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "Existing slice gate differs"):
            gate.advance(self.project, self.contract, "api")
        Path(first["gate_path"]).write_text(json.dumps(record))
        (self.repo / "a.txt").write_text("unrecorded change\n")
        with self.assertRaises(ValueError):
            gate.advance(self.project, self.contract, "api")

    def test_integration_matrix_is_bound_to_the_accepted_gate_and_matrices(self):
        self.prepare_accepted()
        captured = gate.advance(self.project, self.contract, "api")
        value = workflow.contract(self.contract)
        now = datetime.now(timezone.utc).isoformat()
        matrix, sealed = integration.from_gate(self.contract, value, "api", captured["gate_path"], now,
                                               workflow=workflow)
        self.assertEqual("unverified", matrix["criteria"][0]["status"])
        self.assertEqual([], matrix["criteria"][0]["evidence_paths"])
        self.assertIn(captured["gate_path"], sealed)
        self.assertIn(str(self.run / "matrix-a.json"), sealed)
        with self.assertRaisesRegex(ValueError, "not accepted at integration boundary"):
            integration.from_gate(self.contract, value, "api", captured["gate_path"],
                                  "2026-01-01T00:00:00Z", workflow=workflow)
        Path(self.run / "matrix-a.json").write_text("{}")
        with self.assertRaises(ValueError):
            integration.from_gate(self.contract, value, "api", captured["gate_path"], now, workflow=workflow)

    def test_integration_audit_keeps_selected_contract_hash(self):
        self.prepare_accepted()
        captured = gate.advance(self.project, self.contract, "api")
        expected = workflow.sha(self.contract)
        value = workflow.contract(self.contract, expected_sha256=expected)
        original_audit = workflow.audit_slice_history
        def substitute(*args, **kwargs):
            path = Path(self.contract)
            path.write_bytes(path.read_bytes() + b" ")
            return original_audit(*args, **kwargs)
        with patch.object(workflow, "audit_slice_history", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "Historical slice contract changed before audit"):
                integration.from_gate(self.contract, value, "api", captured["gate_path"],
                                      datetime.now(timezone.utc).isoformat(), workflow=workflow)

    def test_gate_preserves_unchanged_files_from_the_initial_repository_scope(self):
        (self.repo / "unchanged.txt").write_text("leave as is\n")
        workflow.state.baseline(self.repo, self.base, "unchanged.txt")
        self.repo_scope = self.save("repo-scope-expanded.json", ["a.txt", "b.txt", "unchanged.txt"])
        self.initial_repo = self.cap(["a.txt", "b.txt", "unchanged.txt"], "repo-initial-expanded.json")
        self.prepare_accepted()
        result = gate.advance(self.project, self.contract, "api")
        self.assertEqual("slice-gate-passed", result["status"])
        source = json.loads(Path(result["source_manifest"]).read_text())
        self.assertIn("unchanged.txt", source["files"])
        (self.repo / "unchanged.txt").write_text("unowned modification\n")
        with self.assertRaisesRegex(ValueError, "not owned"):
            gate.advance(self.project, self.contract, "api")

    def test_historical_gate_replay_does_not_skip_later_state_in_full_audit(self):
        self.prepare_accepted()
        captured = gate.advance(self.project, self.contract, "api")
        value = workflow.contract(self.contract)
        boundary = datetime.now(timezone.utc).isoformat()
        self.move_slice("a", "blocked", ["a.txt"], reason="later interruption")
        later = workflow.history(self.run / "api/slices/a")[-1][1]
        record = json.loads(later.read_text())
        later.write_text(json.dumps({**record, "status": "forged"}))
        with integration.historical_gate_boundary():
            matrix, _ = integration.from_gate(self.contract, value, "api", captured["gate_path"], boundary,
                                              workflow=workflow)
        self.assertEqual("unverified", matrix["criteria"][0]["status"])
        with self.assertRaisesRegex(ValueError, "Invalid continuity slice transition"):
            integration.from_gate(self.contract, value, "api", captured["gate_path"], boundary, workflow=workflow)

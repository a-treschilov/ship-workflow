"""Verify source-bound producer observations for future repository handoffs."""

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[2] / "lib/repo_handoffs.py"
spec = importlib.util.spec_from_file_location("test_repo_handoffs", MODULE)
handoffs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoffs)
transition_spec = importlib.util.spec_from_file_location("test_handoff_transition", MODULE.with_name("repo_transition.py"))
transition = importlib.util.module_from_spec(transition_spec)
transition_spec.loader.exec_module(transition)
lock_spec = importlib.util.spec_from_file_location("test_handoff_journal", MODULE.with_name("operation_journal.py"))
journal = importlib.util.module_from_spec(lock_spec)
lock_spec.loader.exec_module(journal)
state_spec = importlib.util.spec_from_file_location("test_handoff_state", MODULE.parent.parent / "scripts/ship_state.py")
state = importlib.util.module_from_spec(state_spec)
state_spec.loader.exec_module(state)


class HandoffObservationTests(unittest.TestCase):
    def test_supported_shared_criterion_requires_each_direct_handoff_and_known_contract_shape(self):
        value = {"initialize_all_repos": True, "repos": ["a", "b", "c"],
                 "telemetry_policy": {"agent_handoff_binding_required": True, "agent_implementation_required": True,
                                      "agent_checker_required": True, "cross_repo_checker_binding_required": True},
                 "repo_handoffs": [{"producer": "a", "consumer": "c"}, {"producer": "b", "consumer": "c"}],
                 "criteria": [{"id": "shared", "mandatory": True, "repos": ["a", "b", "c"], "assessment_repo": "c"}],
                 "cross_repo_contracts": [{"criterion_id": "shared"}]}
        self.assertTrue(handoffs.supports_autonomous(value))
        value["repo_handoffs"].pop()
        self.assertFalse(handoffs.supports_autonomous(value))
        value["repo_handoffs"].append({"producer": "b", "consumer": "c"})
        value["cross_repo_contracts"][0]["unimplemented"] = True
        self.assertFalse(handoffs.supports_autonomous(value))
        value["cross_repo_contracts"][0].pop("unimplemented")
        value["telemetry_policy"].pop("cross_repo_checker_binding_required")
        self.assertFalse(handoffs.supports_autonomous(value))

    def test_consumption_requires_verified_criterion_and_exact_producer_input(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "consumer").mkdir()
            (root / "telemetry").mkdir()
            sha = lambda path, _value: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            ready_path = root / "consumer/state-1.json"
            ready = {"status": "ready"}
            ready_path.write_text(json.dumps(ready))
            implementation = {"status": "implemented", "implementation_phase_id": "impl-1"}
            phase = root / "telemetry/impl-1-start.json"
            phase.write_text(json.dumps({"phase": "implement", "repo": "consumer", "phase_id": "impl-1",
                                         "event": "phase-start", "at": datetime.now(timezone.utc).isoformat()}))
            assessment = root / "assessment.json"
            assessment.write_text(json.dumps({"criteria": [{"criterion_id": "ac-sync", "implementation": "met",
                "verification": "verified", "evidence_paths": ["proof.json"]}]}))
            producer_path = str(root / "package.bin")
            registry = root / "registry.json"
            registry.write_text(json.dumps([{"path": producer_path, "sha256": "a" * 64}]))
            gate = root / "gate.json"
            gate.write_text(json.dumps({"claims": [{"id": "gate.sync"}],
                                        "local_input_binding": {"path": str(registry), "sha256": sha(registry, None)}}))
            capture_path = root / "handoff.json"
            capture_path.write_text("handoff")
            implementation["artifact_hashes"] = {str(path): sha(path, None) for path in (phase, capture_path)}
            verified = {"status": "verified", "scope": [], "source_scope": [], "source_manifest": "source",
                        "assessment_path": str(assessment), "gate_evidence_paths": [str(gate)],
                        "artifact_hashes": {str(path): sha(path, None) for path in (phase, assessment, gate, capture_path, registry)}}
            declaration = {"producer": "producer", "consumer": "consumer", "deliverable_id": "package",
                           "producer_gate_id": "gate.build", "consumer_gate_id": "gate.sync",
                           "consumer_criterion_id": "ac-sync", "consumer_paths": ["out.bin"]}
            value = {"_contract_path": str(root / "contract.json"), "repo_handoffs": [declaration],
                     "telemetry_policy": {"agent_handoff_binding_required": True}}
            capture = {"handoff_path": str(capture_path), "handoff_sha256": sha(capture_path, None),
                       "sealed_paths": [str(capture_path)], "handoff_observations": [{
                       "deliverable": {"path": producer_path, "sha256": "a" * 64}}]}
            workflow = Mock()
            workflow.history.return_value = [(1, ready_path, ready), (2, root / "consumer/state-2.json", implementation),
                                             (3, root / "consumer/state-3.json", verified)]
            workflow.absolute_file.side_effect = lambda path, _value: Path(path)
            workflow.guarded_load.side_effect = lambda path, _value: json.loads(Path(path).read_text())
            workflow.guarded_sha.side_effect = sha
            workflow.deliverable_binding.return_value = (None, [])
            workflow.checked_reference.return_value = registry
            workflow.proof.return_value = [str(gate), str(registry)]
            def require(condition, message):
                if not condition:
                    raise ValueError(message)
            workflow.require.side_effect = require
            with patch.object(handoffs, "validate_capture", return_value=capture):
                reference = handoffs.repair_reference(value, "consumer", workflow=workflow, journal=journal)
                self.assertEqual({"path": str(capture_path), "sha256": sha(capture_path, None)}, reference)
                implementation["artifact_hashes"].pop(str(capture_path))
                with self.assertRaisesRegex(ValueError, "implementation handoff is not sealed"):
                    handoffs.repair_reference(value, "consumer", workflow=workflow, journal=journal)
                implementation["artifact_hashes"][str(capture_path)] = sha(capture_path, None)
                paths = handoffs.validate_consumption(value, "consumer", verified, workflow=workflow, journal=journal)
                self.assertIn(str(gate), paths)
                access = SimpleNamespace(
                    validate_repo_handoff_consumption=lambda v, r, event: handoffs.validate_consumption(
                        v, r, event, workflow=workflow, journal=journal),
                    guarded_sha=sha, require=require)
                transition.validate_handoff_candidate(value, "consumer", verified, access=access)
                verified["artifact_hashes"].pop(str(registry))
                with self.assertRaisesRegex(ValueError, "does not seal its handoff evidence"):
                    transition.validate_handoff_candidate(value, "consumer", verified, access=access)
                verified["artifact_hashes"][str(registry)] = sha(registry, None)
                original_assessment = assessment.read_text()
                assessment.write_text(json.dumps({"criteria": [{"criterion_id": "ac-sync", "implementation": "met",
                    "verification": "unverified", "evidence_paths": ["proof.json"]}]}))
                verified["artifact_hashes"][str(assessment)] = sha(assessment, None)
                with self.assertRaisesRegex(ValueError, "criterion is not verified"):
                    handoffs.validate_consumption(value, "consumer", verified, workflow=workflow, journal=journal)
                assessment.write_text(original_assessment)
                verified["artifact_hashes"][str(assessment)] = sha(assessment, None)
                verified["artifact_hashes"].pop(str(capture_path))
                with self.assertRaisesRegex(ValueError, "history is not sealed"):
                    handoffs.validate_consumption(value, "consumer", verified, workflow=workflow, journal=journal)
                verified["artifact_hashes"][str(capture_path)] = sha(capture_path, None)
                registry.write_text(json.dumps([{"path": producer_path, "sha256": "b" * 64}]))
                with self.assertRaisesRegex(ValueError, "did not bind"):
                    handoffs.validate_consumption(value, "consumer", verified, workflow=workflow, journal=journal)
            with patch.object(handoffs, "validate_capture", side_effect=ValueError("producer is stale")) as audit:
                with self.assertRaisesRegex(ValueError, "producer is stale"):
                    handoffs.repair_reference(value, "consumer", workflow=workflow, journal=journal)
                self.assertTrue(audit.call_args.kwargs["current"])
    def test_validate_capture_audits_snapshot_and_producer_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            producer, consumer, run = root / "producer", root / "consumer", root / "run"
            producer.mkdir()
            consumer.mkdir()
            (run / "producer").mkdir(parents=True)
            (run / "consumer").mkdir()
            contract = run / "contract.json"
            declaration = {"producer": "producer", "consumer": "consumer", "deliverable_id": "package",
                "producer_gate_id": "gate.build", "consumer_gate_id": "gate.sync",
                "consumer_criterion_id": "ac-sync", "consumer_paths": ["out.bin"]}
            value = {"schema_version": 2, "run_id": "run", "workflow": "fix", "repos": ["producer", "consumer"],
                     "repo_paths": {"producer": str(producer), "consumer": str(consumer)},
                     "repo_handoffs": [declaration], "_contract_path": str(contract)}
            contract.write_text(json.dumps({key: item for key, item in value.items() if not key.startswith("_")}))
            consumer_state = {"status": "ready", "scope": [], "source_scope": [], "source_manifest": "source"}
            consumer_path = run / "consumer/state-1.json"
            consumer_path.write_text(json.dumps(consumer_state))
            snapshot = run / "snapshot.bin"
            snapshot.write_bytes(b"output")
            sha = lambda path, _value: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            row = {"id": "package", "path": str(producer / "output.bin"), "snapshot": str(snapshot),
                   "sha256": sha(snapshot, None)}
            manifest = run / "manifest.json"
            manifest.write_text(json.dumps({"deliverables": [row]}))
            gate = run / "gate.json"
            gate.write_text(json.dumps({"claims": [{"id": "gate.build"}]}))
            produced_at = datetime.now(timezone.utc) - timedelta(seconds=2)
            producer_state = {"status": "verified", "at": produced_at.isoformat(), "source_manifest": "source",
                "deliverable_manifest_path": str(manifest), "gate_evidence_paths": [str(gate)],
                "artifact_hashes": {str(path): sha(path, None) for path in (snapshot, manifest, gate)}}
            producer_path = run / "producer/state-1.json"
            producer_path.write_text(json.dumps(producer_state))
            observation = {"producer": "producer", "consumer": "consumer", "state_path": str(producer_path),
                "state_sha256": sha(producer_path, None), "deliverable": row,
                "deliverable_manifest": {"path": str(manifest), "sha256": sha(manifest, None)},
                "producer_gate_path": str(gate), "producer_gate_sha256": sha(gate, None),
                "consumer_gate_id": "gate.sync", "consumer_criterion_id": "ac-sync", "consumer_paths": ["out.bin"]}
            workflow = Mock()
            workflow.state = state
            workflow.read_policy.return_value = ()
            workflow.history.side_effect = lambda path, _value: ([(1, consumer_path, consumer_state)] if Path(path).name == "consumer"
                                                                  else [(1, producer_path, producer_state)])
            workflow.guarded_sha.side_effect = sha
            workflow.absolute_file.side_effect = lambda path, _value: Path(path)
            workflow.guarded_load.side_effect = lambda path, _value: json.loads(Path(path).read_text())
            workflow.validate_deliverables.return_value = [str(manifest), str(snapshot)]
            workflow.proof.return_value = [str(gate)]
            workflow.event_manifest.return_value = {"files": {}}
            workflow.timestamp.side_effect = state.timestamp
            def require(condition, message):
                if not condition:
                    raise ValueError(message)
            workflow.require.side_effect = require
            with patch.object(handoffs, "observe_producers", return_value=[observation]):
                captured = handoffs.capture(value, "consumer", consumer_path, consumer_state, workflow=workflow, journal=journal)
                audited = handoffs.validate_capture(value, "consumer", consumer_path, consumer_state,
                    workflow=workflow, journal=journal, current=True, as_of=datetime.now(timezone.utc).isoformat())
            self.assertEqual(captured["handoff_sha256"], audited["handoff_sha256"])
            self.assertIn(str(snapshot), audited["sealed_paths"])
            snapshot.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "snapshot is not sealed"):
                handoffs.validate_capture(value, "consumer", consumer_path, consumer_state, workflow=workflow, journal=journal)

    def test_capture_is_bound_to_consumer_state_and_cannot_rebase(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            producer, consumer, run = root / "producer", root / "consumer", root / "run"
            producer.mkdir()
            consumer.mkdir()
            (run / "consumer").mkdir(parents=True)
            contract = run / "contract.json"
            value = {"schema_version": 2, "run_id": "run", "workflow": "fix", "repos": ["producer", "consumer"],
                     "repo_paths": {"producer": str(producer), "consumer": str(consumer)},
                     "repo_handoffs": [{"producer": "producer", "consumer": "consumer"}], "_contract_path": str(contract)}
            contract.write_text(json.dumps({key: item for key, item in value.items() if not key.startswith("_")}))
            previous = {"status": "ready", "scope": [], "source_scope": [], "excludes": [], "source_manifest": "source"}
            state_path = run / "consumer/state-1.json"
            state_path.write_text(json.dumps(previous))
            workflow = Mock()
            workflow.state = state
            workflow.read_policy.return_value = ()
            workflow.history.return_value = [(1, state_path, previous)]
            workflow.guarded_sha.side_effect = lambda path, _value: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            def require(condition, message):
                if not condition:
                    raise ValueError(message)
            workflow.require.side_effect = require
            observed = [{"producer": "producer", "consumer": "consumer", "state_sha256": "a" * 64}]
            with patch.object(handoffs, "observe_producers", return_value=observed):
                first = handoffs.capture(value, "consumer", state_path, previous, workflow=workflow, journal=journal)
                self.assertEqual(first, handoffs.capture(value, "consumer", state_path, previous, workflow=workflow, journal=journal))
            with patch.object(handoffs, "observe_producers", return_value=[{**observed[0], "state_sha256": "b" * 64}]):
                with self.assertRaisesRegex(ValueError, "differs from its original observation"):
                    handoffs.capture(value, "consumer", state_path, previous, workflow=workflow, journal=journal)

    def test_consumer_locks_producer_for_reading_and_consumer_for_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            producer, consumer = root / "producer", root / "consumer"
            producer.mkdir()
            consumer.mkdir()
            value = {"repo_paths": {"producer": str(producer), "consumer": str(consumer)},
                     "repo_handoffs": [{"producer": "producer", "consumer": "consumer"}]}
            workflow = Mock()
            workflow.read_policy.return_value = ()
            actual = handoffs.consumer_locks(value, "consumer", workflow=workflow, journal=journal)
            expected = sorted([*journal.repository_locks.paths([str(producer)], write=False),
                               *journal.repository_locks.paths([str(consumer)], write=True)], key=lambda row: row["path"])
            self.assertEqual(expected, actual)
            self.assertEqual({"shared", "exclusive"}, {row["mode"] for row in actual})

    def test_observation_requires_verified_producer_and_sealed_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state_path = root / "state.json"
            manifest_path = root / "manifest.json"
            evidence_path = root / "gate.json"
            state_path.write_text("state")
            manifest_path.write_text(json.dumps({"deliverables": [{"id": "package", "sha256": "a" * 64}]}))
            evidence_path.write_text(json.dumps({"claims": [{"id": "gate.build"}]}))
            sha = lambda path, value: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            delivery = {"path": str(manifest_path), "sha256": sha(manifest_path, None)}
            event = {"status": "verified", "scope": [], "source_scope": [], "excludes": [],
                     "source_manifest": "source.json", "deliverable_manifest_path": str(manifest_path),
                     "gate_evidence_paths": [str(evidence_path)],
                     "artifact_hashes": {str(manifest_path): delivery["sha256"], str(evidence_path): sha(evidence_path, None)}}
            workflow = Mock()
            workflow.history.return_value = [(1, state_path, event)]
            workflow.fresh.return_value = {"files": {}}
            workflow.deliverable_binding.return_value = (delivery, [])
            workflow.absolute_file.side_effect = lambda path, value: Path(path)
            workflow.guarded_load.side_effect = lambda path, value: json.loads(Path(path).read_text())
            workflow.guarded_sha.side_effect = sha
            def require(condition, message):
                if not condition:
                    raise ValueError(message)
            workflow.require.side_effect = require
            value = {"_contract_path": str(root / "contract.json"), "repo_handoffs": [{"producer": "api",
                "consumer": "service", "deliverable_id": "package", "producer_gate_id": "gate.build",
                "consumer_gate_id": "gate.sync", "consumer_criterion_id": "ac-sync", "consumer_paths": ["out.bin"]}]}
            result = handoffs.observe_producers(value, "service", workflow=workflow)
            self.assertEqual(delivery, result[0]["deliverable_manifest"])
            workflow.validate_history.assert_called_once()
            workflow.fresh.assert_called_once()
            workflow.proof.assert_called_once()
            evidence_path.write_text(json.dumps({"claims": [{"id": "gate.build"}], "changed": True}))
            with self.assertRaisesRegex(ValueError, "gate evidence is not sealed"):
                handoffs.observe_producers(value, "service", workflow=workflow)
            event["status"] = "reviewed"
            with self.assertRaisesRegex(ValueError, "verified producer"):
                handoffs.observe_producers(value, "service", workflow=workflow)

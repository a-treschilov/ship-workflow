"""Source-bound, read-only worker phase for independent static checks."""

import importlib.util
import copy
import json
from pathlib import Path
import sys
import time
import unittest

from lifecycle_context import workflow
from lifecycle_fixtures import LifecycleFixture


LIB = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("static_check_phase", LIB / "agent_phase.py")
phase = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase)
spec = importlib.util.spec_from_file_location("static_check_dispatch", LIB / "autonomous_static_checks.py")
dispatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dispatch)
spec = importlib.util.spec_from_file_location("static_check_proof", LIB / "static_check_proof.py")
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


class StaticCheckPhaseTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root, self.run = self.root.resolve(), self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(LIB.parent, target_is_directory=True)
        role = self.project / ".codex/agents/plan-checker.toml"
        role.parent.mkdir(parents=True)
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        if self._testMethodName in {"test_local_input_is_snapshotted_and_stale_evidence_is_rejected",
                                    "test_passing_inspection_must_cite_each_input_snapshot"}:
            self.local_input = self.root / "declared-input.txt"
            self.local_input.write_text("input before inspection\n")
            self.c["preflight_checks"]["api"][0]["input_paths"] = [str(self.local_input)]
        if self._testMethodName == "test_static_check_with_unavailable_input_does_not_start":
            self.c["preflight_checks"]["api"][0]["input_paths"] = [str(self.root / "missing-input")]
        if self._testMethodName in {"test_static_store_input_binds_both_boundaries_and_rejects_stale_version",
                                    "test_store_change_during_inspection_cannot_pass"}:
            store = self.root / "store"
            store.mkdir()
            self.store_input = store / "input.txt"
            self.store_input.write_text("approved data\n")
            info = store.stat()
            self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
            self.c["preflight_checks"]["api"][0]["input_paths"] = [str(self.store_input)]
            self.c["preflight_checks"]["api"][0]["external_input_stores"] = {str(self.store_input): "data"}
            if self._testMethodName == "test_static_store_input_binds_both_boundaries_and_rejects_stale_version":
                self.local_input = self.root / "local-input.txt"
                self.local_input.write_text("local data\n")
                self.c["preflight_checks"]["api"][0]["input_paths"].insert(0, str(self.local_input))
        self.save("contract.json", self.c)
        self.move("initialized")
        self.executable = self.project / "checker"
        messages = [{"type": "thread.started", "thread_id": "static-inspector"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "inspection result"}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        self.executable.chmod(0o755)

    def test_static_phase_uses_read_only_checker_and_binds_source(self):
        phase.start(self.project, self.contract, "static-test", "static-check", "api", "codex",
                    str(self.executable), "Inspect the declared condition", phase_fields={"action": "preflight"})
        limit = time.monotonic() + 30
        result = {"status": "running"}
        while result.get("status") != "recorded" and time.monotonic() < limit:
            time.sleep(.05)
            result = phase.finish(self.project, self.contract, "static-test", status="passed")
        self.assertEqual("recorded", result["status"], result)
        task = json.loads((self.run / "operations/static-test-task.json").read_text())
        start = json.loads((self.run / "telemetry/static-test-start.json").read_text())
        end = json.loads((self.run / "telemetry/static-test-end.json").read_text())
        self.assertEqual("plan-checker", task["role"])
        self.assertEqual("read-only", task["argv"][task["argv"].index("-s") + 1])
        self.assertEqual("preflight", start["action"])
        self.assertEqual(start["previous_state_sha256"], end["previous_state_sha256"])
        self.assertEqual(start["review_source"]["manifest"], end["review_source"]["manifest"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.source.write_text("changed after inspection")
        with self.assertRaises(ValueError):
            phase.agent_operation.verify_repair_source(task)

    def test_wrong_stage_does_not_start(self):
        for action in ("pre-review", "gates", "unknown"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                phase.start(self.project, self.contract, "wrong-" + action, "static-check", "api", "codex",
                            str(self.executable), "Inspect", phase_fields={"action": action})
        self.assertFalse((self.run / "telemetry/wrong-gates-start.json").exists())

    def test_static_check_with_unavailable_input_does_not_start(self):
        with self.assertRaises((ValueError, OSError)):
            dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                             stage="preflight", verify_models=False)
        operations = self.run / "operations"
        self.assertFalse(any(operations.glob("auto-static-*-task.json")))
        self.assertFalse(any(operations.glob("auto-static-*-intent.json")))

    def test_source_change_during_inspection_cannot_publish_a_passed_boundary(self):
        script = self.executable.read_text()
        self.executable.write_text(script.replace("sys.stdin.read()\n", "sys.stdin.read()\nfrom pathlib import Path\n"
                                                 + "Path(" + repr(str(self.source)) + ").write_text('changed')\n"))
        phase.start(self.project, self.contract, "mutating-static", "static-check", "api", "codex",
                    str(self.executable), "Inspect", phase_fields={"action": "preflight"})
        limit = time.monotonic() + 30
        result = {"status": "running"}
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < limit:
            time.sleep(.05)
            result = phase.agent_operation.inspect(self.run / "operations", "mutating-static")
        self.assertIn(result["status"], {"result", "recovered-result"})
        with self.assertRaises(ValueError):
            phase.finish(self.project, self.contract, "mutating-static", status="passed")
        self.assertFalse((self.run / "telemetry/mutating-static-end.json").exists())

    def test_declared_static_check_is_independently_observed_without_advancing(self):
        response = {"checks": [{"id": "env.runtime", "status": "passed", "assertion": "Captured source is present",
                                 "sites": ["source.txt"], "reason": "The inspected source is present"}]}
        messages = [{"type": "thread.started", "thread_id": "independent-static"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 30
        observed = {"status": "running"}
        while observed["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            observed = dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                        stage="preflight", verify_models=False)
            time.sleep(.05)
        self.assertEqual("observed", observed["status"], observed)
        self.assertEqual(response["checks"], observed["checks"])
        evidence_path = observed["evidence_paths"]["env.runtime"]
        evidence = json.loads(Path(evidence_path).read_text())
        self.assertEqual(("static", "checker", "passed"), (evidence["kind"], evidence["producer"], evidence["status"]))
        value = workflow.contract(self.contract)
        proof.require_independent_author(value, None)
        initial = workflow.manifest(value, "api", workflow.history(self.run / "api")[-1][2]["source_manifest"])
        workflow.proof(value, "api", evidence_path, initial, "env.runtime", "checker")
        self.assertIn(evidence_path, proof.validate(value, "api", evidence_path, initial, "env.runtime"))
        with_inputs = copy.deepcopy(value)
        with_inputs["preflight_checks"]["api"][0]["input_paths"] = [str(self.source)]
        with self.assertRaisesRegex(ValueError, "input snapshot is unavailable"):
            proof.validate(with_inputs, "api", evidence_path, initial, "env.runtime")
        inspection = json.loads(Path(evidence["static_check_inspection_path"]).read_text())
        self.assertEqual({"source.txt"}, set(inspection["sites"]))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(observed, dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                    stage="preflight", verify_models=False))
        inspection_path = Path(evidence["static_check_inspection_path"])
        original_inspection = inspection_path.read_bytes()
        inspection_path.write_text('{}')
        with self.assertRaises(ValueError):
            dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                             stage="preflight", verify_models=False)
        with self.assertRaises(ValueError):
            proof.validate(value, "api", evidence_path, initial, "env.runtime")
        inspection_path.write_bytes(original_inspection)
        stdout = self.run / "operations" / (observed["phase_id"] + "-stdout")
        original = stdout.read_bytes()
        stdout.write_bytes(original + b" ")
        with self.assertRaises(ValueError):
            dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                             stage="preflight", verify_models=False)
        stdout.write_bytes(original)
        self.source.write_text("changed")
        with self.assertRaises(ValueError):
            dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                             stage="preflight", verify_models=False)
        seals = {**evidence["artifact_hashes"], evidence_path: workflow.sha(evidence_path)}
        self.assertIn(evidence_path, proof.validate(value, "api", evidence_path, initial, "env.runtime",
                                                     historical_seals=seals))
        with self.assertRaisesRegex(ValueError, "not sealed"):
            proof.validate(value, "api", evidence_path, initial, "env.runtime", historical_seals={})
        self.source.write_text("before\n")
        report = self.save("static-preflight.json", self.artifact(status="passed", evidence_paths=[evidence_path]))
        self.move("ready", preflight_path=report)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection_path.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection_path.write_bytes(original_inspection)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "independent of static preflight"):
            workflow.require_independent_author(self.contract, value, "independent-static")
        with self.assertRaises(ValueError):
            proof.require_independent_author(value, None)
        workflow.require_independent_author(self.contract, value, "different-author")

    def test_unverified_static_inspection_does_not_create_passing_evidence(self):
        response = {"checks": [{"id": "env.runtime", "status": "unverified", "assertion": "The mount is safe",
                                 "sites": ["source.txt"], "reason": "The mount cannot be established from the source"}]}
        messages = [{"type": "thread.started", "thread_id": "independent-static"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 30
        observed = {"status": "running"}
        while observed["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            observed = dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                        stage="preflight", verify_models=False)
            time.sleep(.05)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("unverified", observed["checks"][0]["status"])
        self.assertFalse((self.run / "static-checks/api" / observed["phase_id"]).exists())
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_local_input_is_snapshotted_and_stale_evidence_is_rejected(self):
        value = workflow.contract(self.contract)
        state_path, state = workflow.history(self.run / "api", value)[-1][1:]
        identifier = "auto-static-preflight-" + workflow.guarded_sha(state_path, value)
        snapshot = self.run / "static-checks" / "api" / identifier / (workflow.state.digest("env.runtime") + "-inputs") / "0.input"
        response = {"checks": [{"id": "env.runtime", "status": "passed", "assertion": "The declared input is present",
                                 "sites": [str(snapshot)], "reason": "The captured input was inspected"}]}
        messages = [{"type": "thread.started", "thread_id": "input-inspector"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 45
        observed = {"status": "running"}
        while observed["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            observed = dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                        stage="preflight", verify_models=False)
            time.sleep(.05)
        self.assertEqual("observed", observed["status"], observed)
        evidence_path = observed["evidence_paths"]["env.runtime"]
        evidence = json.loads(Path(evidence_path).read_text())
        self.assertEqual(self.local_input.read_bytes(), snapshot.read_bytes())
        initial = workflow.manifest(value, "api", state["source_manifest"])
        proof.validate(value, "api", evidence_path, initial, "env.runtime")
        report = self.save("static-input-preflight.json", self.artifact(status="passed", evidence_paths=[evidence_path]))
        self.move("ready", preflight_path=report)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.local_input.write_text("changed input\n")
        with self.assertRaises(ValueError):
            proof.validate(value, "api", evidence_path, initial, "env.runtime")
        seals = {**evidence["artifact_hashes"], evidence_path: workflow.sha(evidence_path)}
        proof.validate(value, "api", evidence_path, initial, "env.runtime", historical_seals=seals)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_passing_inspection_must_cite_each_input_snapshot(self):
        response = {"checks": [{"id": "env.runtime", "status": "passed", "assertion": "The input is safe",
                                 "sites": ["source.txt"], "reason": "Only source was inspected"}]}
        messages = [{"type": "thread.started", "thread_id": "input-inspector"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 45
        with self.assertRaisesRegex(ValueError, "did not inspect every declared input"):
            while time.monotonic() < deadline:
                dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                 stage="preflight", verify_models=False)
                time.sleep(.05)

    def test_static_store_input_binds_both_boundaries_and_rejects_stale_version(self):
        value = workflow.contract(self.contract)
        state_path, state = workflow.history(self.run / "api", value)[-1][1:]
        identifier = "auto-static-preflight-" + workflow.guarded_sha(state_path, value)
        snapshot = self.run / "static-checks" / "api" / identifier / (workflow.state.digest("env.runtime") + "-inputs") / "0.input"
        response = {"checks": [{"id": "env.runtime", "status": "passed", "assertion": "Approved data is present",
                                 "sites": [str(self.store_input), str(snapshot)], "reason": "Inspected the declared inputs"}]}
        messages = [{"type": "thread.started", "thread_id": "store-inspector"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                                   + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 45
        observed = {"status": "running"}
        while observed["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            observed = dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                        stage="preflight", verify_models=False)
            time.sleep(.05)
        self.assertEqual("observed", observed["status"], observed)
        path = observed["evidence_paths"]["env.runtime"]
        evidence = json.loads(Path(path).read_text())
        self.assertEqual({"before", "after"}, set(evidence["input_bindings"]))
        initial = workflow.manifest(value, "api", state["source_manifest"])
        proof.validate(value, "api", path, initial, "env.runtime")
        final_observation = Path(evidence["input_bindings"]["after"]["path"])
        original_observation = final_observation.read_bytes()
        final_observation.write_text('{}')
        with self.assertRaises(ValueError):
            proof.validate(value, "api", path, initial, "env.runtime")
        final_observation.write_bytes(original_observation)
        report = self.save("static-store-preflight.json", self.artifact(status="passed", evidence_paths=[path]))
        self.move("ready", preflight_path=report)
        self.store_input.write_text("changed data\n")
        with self.assertRaises(ValueError):
            proof.validate(value, "api", path, initial, "env.runtime")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_store_change_during_inspection_cannot_pass(self):
        response = {"checks": [{"id": "env.runtime", "status": "passed", "assertion": "Data is valid",
                                 "sites": [str(self.store_input)], "reason": "Inspected data"}]}
        messages = [{"type": "thread.started", "thread_id": "store-inspector"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}},
                    {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nfrom pathlib import Path\n'
                                   + 'sys.stdin.read()\nPath(' + repr(str(self.store_input)) + ").write_text('changed')\n"
                                   + 'for item in ' + repr(messages) + ': print(json.dumps(item))\n')
        deadline = time.monotonic() + 45
        with self.assertRaisesRegex(ValueError, "STORE (input|path) changed"):
            while time.monotonic() < deadline:
                dispatch.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                 stage="preflight", verify_models=False)
                time.sleep(.05)
        self.assertFalse(list((self.run / "static-checks").rglob("*-evidence.json")))


if __name__ == "__main__":
    unittest.main()

"""Exercise the autonomous gate step against the real check and state helpers."""

import importlib.util
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_gates", HERE / "autonomous_gates.py")
gates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gates)


class AutonomousGateTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)

    def reviewed(self, code):
        self.c["required_gates"]["api"][0].pop("command")
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", code]
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())

    def implemented(self, code=None):
        if code is not None:
            self.c["pre_review_checks"]["api"][0].pop("command")
            self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", code]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix)

    def finish_pre_review(self):
        args = (self.project, self.contract, "api")
        outcome = gates.advance(*args, kind="pre-review")
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args, kind="pre-review")
        return outcome

    def finish_preflight(self):
        args = (self.project, self.contract, "api")
        outcome = gates.advance(*args, kind="preflight")
        deadline = time.monotonic() + 120
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args, kind="preflight")
        return outcome

    def test_pre_review_snapshots_and_binds_staged_deliverables(self):
        output = self.repo / "output.bin"
        output.write_bytes(b"published result")
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(output),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.implemented("print('pre-review passed')")
        result = self.finish_pre_review()
        self.assertEqual("pre-review-passed", result["status"], result)
        latest = workflow.history(self.run / "api")[-1][2]
        manifest_path = Path(latest["deliverable_manifest_path"])
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual("result", manifest["deliverables"][0]["id"])
        evidence = json.loads(Path(result["evidence_paths"][0]).read_text())
        self.assertEqual(str(manifest_path), evidence["deliverable_binding"]["path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        events = workflow.history(self.run / "api")
        previous_path, previous = events[-2][1:]
        output.write_bytes(b"changed result")
        with self.assertRaisesRegex(ValueError, "differs from snapshot"):
            gates.deliverable_snapshot(self.project, Path(self.contract), workflow.contract(self.contract), "api",
                                       previous, workflow.guarded_sha(previous_path, workflow.contract(self.contract)), create=False)

    def test_pre_review_does_not_snapshot_into_excluded_directory(self):
        output = self.repo / "output.bin"
        output.write_bytes(b"published result")
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(output),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.c["inherited_read_policy"] = {"repo_paths": {"workspace": str(self.root)},
                                           "read_excludes": {"workspace": ["run-1/deliverables"]}}
        self.implemented("print('pre-review passed')")
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertFalse((self.run / "deliverables").exists())


    def test_preflight_executes_declared_probe_before_ready(self):
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("passed", json.loads(Path(result["evidence_paths"][0]).read_text())["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_recovered_preflight_seals_autonomous_prerequisite_recovery(self):
        marker = self.project / "environment-ready"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "environment is ready", "argv": [sys.executable, "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 1)"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "independent check", "autonomous_check": True,
            "argv": [sys.executable, "-c", "print('ok')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.assertEqual("blocked", self.finish_preflight()["status"])
        marker.touch()
        policy = ((str(self.repo.resolve()), ("private",)),)
        contract = Path(self.contract)
        original_contract = contract.read_bytes()
        digest = workflow.sha(self.contract)
        publish = gates.journal.publish
        changed = []

        def change_before_publication(path, value, **kwargs):
            if Path(path).name.endswith("-recovery-1.json"):
                contract.write_bytes(original_contract + b" ")
                changed.append(True)
            return publish(path, value, **kwargs)

        try:
            with patch.object(gates.journal, "publish", side_effect=change_before_publication):
                with self.assertRaises(ValueError):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                    inherited_policy=policy, expected_contract_sha256=digest)
        finally:
            contract.write_bytes(original_contract)
        self.assertTrue(changed)
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-recovery-*.json")))
        recovery = gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                   inherited_policy=policy, expected_contract_sha256=digest)
        with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
            self.assertEqual("ready", self.finish_preflight()["status"])
        record = Path(recovery["recovery_path"])
        original = record.read_bytes()
        changed = json.loads(original)
        changed["reason"] = "Different correction"
        record.write_text(json.dumps(changed))
        try:
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            record.write_bytes(original)

    def test_preflight_executes_and_binds_autonomous_prerequisite(self):
        dependency = self.project / "preflight-input.txt"
        dependency.write_text("original")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "local_input_binding_required": True}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('runtime')"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "fixture is available", "autonomous_check": True,
            "input_paths": [str(dependency)],
            "argv": [sys.executable, "-c", f"assert open({str(dependency)!r}).read() == 'original'"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        ready = workflow.history(self.run / "api")[-1][2]
        report = json.loads(Path(ready["preflight_path"]).read_text())
        evidence = json.loads(Path(report["prerequisite_evidence_paths"]["prereq.safe"]).read_text())
        self.assertEqual(("passed", 0), (evidence["status"], evidence["exit_code"]))
        self.assertIn("local_input_binding", evidence)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        value = workflow.contract(self.contract)
        initial = workflow.manifest(value, "api", workflow.history(self.run / "api")[0][2]["source_manifest"])
        retry_report = self.run / "other-attempt.json"
        retry_report.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "bind this preflight attempt"):
            workflow.preflight(value, "api", str(retry_report), initial, verify_autonomous_operation=False)
        dependency.write_text("changed")
        with self.assertRaisesRegex(ValueError, "input changed"):
            workflow.preflight(value, "api", ready["preflight_path"], initial, verify_autonomous_operation=False)
        dependency.write_text("original")
        output = next((self.run / "operations").glob("auto-preflight-*-stdout"))
        self.assertIn(str(output), ready["artifact_hashes"])
        output.write_text("altered worker output")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")

    def test_preflight_keeps_legacy_prerequisite_evidence_alongside_new_probe(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime')"]}
        legacy = self.evidence("legacy.runtime", "static")
        self.c["prerequisites"] = [
            {"id": "legacy.runtime", "repo": "api", "kind": "static",
             "verification": "legacy environment evidence remains valid", "evidence_paths": [legacy],
             "autonomous_check": True},
            {"id": "prereq.new", "repo": "api", "kind": "empirical",
             "verification": "new runtime probe succeeds", "autonomous_check": True,
             "argv": [sys.executable, "-I", "-B", "-c", "print('available')"]},
        ]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        ready = workflow.history(self.run / "api")[-1][2]
        report = json.loads(Path(ready["preflight_path"]).read_text())
        self.assertEqual({"prereq.new"}, set(report["prerequisite_evidence_paths"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_autonomous_prerequisite_blocks_before_implementation(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('runtime')"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "fixture is available", "autonomous_check": True,
            "argv": [sys.executable, "-c", "raise SystemExit(7)"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("failed", result["checks"]["prereq.safe"]["status"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_unavailable_prerequisite_does_not_create_success_evidence(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('runtime')"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "required tool exists", "autonomous_check": True,
            "argv": [str(self.project / "missing-tool")]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertNotIn("prereq.safe", result["evidence_paths"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_autonomous_prerequisite_declarations_are_explicit_and_unambiguous(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        prerequisite = {"id": "prereq.safe", "repo": "api", "kind": "empirical",
                        "verification": "fixture is available", "autonomous_check": True,
                        "argv": [sys.executable, "-c", "print('ready')"]}
        for changes, reason in [({"argv": []}, "non-empty list"),
                                ({"command": "true"}, "exactly one"),
                                ({"id": "env.runtime"}, "ID overlaps")]:
            with self.subTest(changes=changes):
                candidate = copy.deepcopy(prerequisite)
                candidate.update(changes)
                self.c["prerequisites"] = [candidate]
                self.save("contract.json", self.c)
                with self.assertRaisesRegex(ValueError, reason):
                    workflow.contract(self.contract)

    def test_autonomous_prerequisite_cannot_use_fabricated_unexecuted_evidence(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        command = [sys.executable, "-c", "print('runtime')"]
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": command}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "fixture is available", "autonomous_check": True, "argv": command}]
        self.save("contract.json", self.c)
        self.move("initialized")
        state_path, initial_state = workflow.history(self.run / "api")[-1][1:]
        output = self.run / "preflight/api" / ("auto-preflight-" + workflow.sha(state_path))
        output.mkdir(parents=True)
        evidence = {}
        for identifier in ("env.runtime", "prereq.safe"):
            source = Path(self.evidence(identifier))
            record = json.loads(source.read_text())
            record["command"] = __import__("shlex").join(command)
            target = output / (identifier + "-record.json")
            target.write_text(json.dumps(record))
            evidence[identifier] = str(target)
        report = output / "preflight-candidate.json"
        report.write_text(json.dumps(self.artifact(status="passed", evidence_paths=[evidence["env.runtime"]],
            prerequisite_evidence_paths={"prereq.safe": evidence["prereq.safe"]})))
        value = workflow.contract(self.contract)
        initial = workflow.manifest(value, "api", initial_state["source_manifest"])
        with self.assertRaises((ValueError, OSError)):
            workflow.preflight(value, "api", str(report), initial)
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_autonomous_prerequisite_retry_uses_fresh_attempt_evidence(self):
        marker = self.project / "prerequisite-attempt"
        code = ("import pathlib,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                "exists=p.exists(); p.touch(); sys.exit(0 if exists else 7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('runtime')"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "fixture becomes available", "autonomous_check": True,
            "argv": [sys.executable, "-I", "-B", "-c", code]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        records = list((self.run / "preflight/api").glob("*/prereq.safe-record.json"))
        self.assertEqual(["failed", "passed"], sorted(json.loads(path.read_text())["status"] for path in records))
        ready = workflow.history(self.run / "api")[-1][2]
        report = json.loads(Path(ready["preflight_path"]).read_text())
        self.assertEqual("passed", json.loads(Path(report["prerequisite_evidence_paths"]["prereq.safe"]).read_text())["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        failed_record = next(path for path in records if json.loads(path.read_text())["status"] == "failed")
        self.assertIn(str(failed_record), ready["artifact_hashes"])
        original = failed_record.read_text()
        failed_record.write_text(original + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")
        failed_record.write_text(original)
        failed_end = next(path for path in (self.run / "telemetry").glob("auto-preflight-*-end.json")
                          if json.loads(path.read_text())["status"] == "failed")
        self.assertIn(str(failed_end), ready["artifact_hashes"])
        failed_end.write_text(failed_end.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")

    def test_autonomous_prerequisite_recovers_worker_loss_without_reexecution(self):
        marker, release, counter = (self.project / name for name in ("prereq-started", "prereq-release", "prereq-count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('runtime')"]}
        self.c["prerequisites"] = [{"id": "prereq.safe", "repo": "api", "kind": "empirical",
            "verification": "fixture is available", "autonomous_check": True,
            "argv": [sys.executable, "-I", "-B", "-c", code]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        started = gates.advance(self.project, self.contract, "api", kind="preflight")
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_available_dependency_does_not_hide_a_failed_gate(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", "pass"], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("failed", failed["phase_status"], failed)
        self.assertNotIn("blocker", failed)
        self.assertEqual("failed", failed["gate_results"]["gate.tests"]["status"])

    def test_dependency_observation_is_disabled_for_historical_contracts(self):
        result = {"status": "blocked", "phase_status": "failed"}
        for policy in (None, {}, {"technical_retries": 1}, {"recovery_retries": 0}):
            self.assertIs(result, gates.observe_failed_dependencies(Path(self.contract), {"autonomy": policy},
                                                                      "api", "gates", result))

    def test_failed_preflight_does_not_dispatch_implementation(self):
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(4)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("failed", result["phase_status"])
        self.assertEqual("failed", json.loads(Path(result["evidence_paths"]["env.runtime"]).read_text())["status"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_unsupported_preflight_cannot_be_treated_as_passed(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("unsupported", result["checks"]["env.runtime"]["status"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(0, result["technical_retries_used"])
        self.assertEqual(1, len(list((self.run / "telemetry").glob("auto-preflight-*-end.json"))))

    def test_failed_preflight_probe_is_retried_with_a_new_recorded_attempt(self):
        marker = self.project / "first-preflight-attempt"
        code = ("import pathlib,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                "exists=p.exists(); p.touch(); sys.exit(0 if exists else 7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        ends = sorted((self.run / "telemetry").glob("auto-preflight-*-end.json"))
        self.assertEqual(["failed", "passed"], sorted(json.loads(path.read_text())["status"] for path in ends))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_passing_probe_cannot_bypass_missing_prerequisite_evidence(self):
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        self.c["prerequisites"] = [{"id": "prereq.fixture", "repo": "api", "kind": "static",
                                    "verification": "fixture exists", "evidence_paths": [str(self.run / "missing.json")]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("prerequisite validation failed", result["reason"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_preflight_retry_limit_does_not_reset_on_resume(self):
        counter = self.project / "preflight-count"
        code = ("import pathlib,sys; p=pathlib.Path(" + repr(str(counter)) + "); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); sys.exit(5)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
        self.assertEqual("xx", counter.read_text())
        again = gates.advance(self.project, self.contract, "api", kind="preflight")
        self.assertEqual("blocked", again["status"], again)
        self.assertEqual("xx", counter.read_text())
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            gates.record_preflight_recovery(self.project, self.contract, "api", "Cannot extend a legacy contract")

    def test_preflight_recovery_binding_rejects_excluded_or_changed_contract_before_read(self):
        path = Path(self.contract)
        digest = workflow.sha(path)
        policy = ((str(path.parent), (path.name,)),)
        with patch.object(gates.workflow.state, "capture_open", side_effect=AssertionError("excluded contract opened")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                gates.record_preflight_recovery(self.project, path, "api", "Fixed the environment",
                                                inherited_policy=policy, expected_contract_sha256=digest)
        with self.assertRaisesRegex(ValueError, "requires the selected contract hash"):
            gates.record_preflight_recovery(self.project, path, "api", "Fixed the environment", inherited_policy=policy)
        with patch.object(gates.workflow, "history") as history:
            with self.assertRaisesRegex(ValueError, "changed"):
                gates.record_preflight_recovery(self.project, path, "api", "Fixed the environment",
                                                expected_contract_sha256="0" * 64)
            history.assert_not_called()
        self.assertIsNone(gates.runtime.state.controller_binding.current())

    def test_recovery_rechecks_fixed_environment_after_retry_exhaustion(self):
        marker = self.project / "environment-ready"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 1)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "preflight_recovery_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        with self.assertRaisesRegex(ValueError, "completed failed operation"):
            gates.record_preflight_recovery(self.project, self.contract, "api", "No failed check exists")
        self.assertEqual("blocked", self.finish_preflight()["status"])
        self.source.write_text("unregistered edit\n")
        with self.assertRaises(ValueError):
            gates.record_preflight_recovery(self.project, self.contract, "api", "Source changed")
        self.source.write_text("before\n")
        marker.touch()
        again = gates.advance(self.project, self.contract, "api", kind="preflight")
        self.assertEqual("blocked", again["status"], again)
        task = next((self.run / "operations").glob("*-gate-task.json"))
        excluded = ((str(self.run), ("operations/" + task.name,)),)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                            inherited_policy=excluded, expected_contract_sha256=workflow.sha(self.contract))
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-recovery-*.json")))
        events = workflow.history(self.run / "api")
        state_hash = workflow.sha(events[-1][1])
        identifier = gates.preflight_recovery.identifier(state_hash, 0)
        with patch.object(gates.journal, "inspect", wraps=gates.journal.inspect) as inspect:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                inherited_policy=((str(self.run), ("operations/" + identifier + ".lock",)),),
                                                expected_contract_sha256=workflow.sha(self.contract))
            self.assertFalse(any(call.args[1] == identifier for call in inspect.call_args_list))
        task = self.run / "operations" / (identifier + "-gate-task.json")
        original_task = task.read_bytes()
        secret = self.run / "private.json"
        secret.write_text('{}')
        decision = gates.preflight_recovery.decision
        read = gates.journal.read
        swapped = []

        def retarget_after_decision(*args, **kwargs):
            result = decision(*args, **kwargs)
            task.unlink()
            task.symlink_to(secret)
            swapped.append(True)
            return result

        def reject_late_task_read(path, *args, **kwargs):
            if swapped and Path(path) == task:
                raise AssertionError("Excluded task was opened")
            return read(path, *args, **kwargs)

        try:
            with patch.object(gates.preflight_recovery, "decision", side_effect=retarget_after_decision), \
                    patch.object(gates.journal, "read", side_effect=reject_late_task_read):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                    inherited_policy=((str(self.run), ("private.json",)),),
                                                    expected_contract_sha256=workflow.sha(self.contract))
        finally:
            if swapped:
                task.unlink()
                task.write_bytes(original_task)
        self.assertTrue(swapped)
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-recovery-*.json")))
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "recover-preflight",
                   "--contract", self.contract, "--repo", "api", "--reason", "Repaired the environment"]
        completed = subprocess.run(command, cwd=self.project, check=True, capture_output=True, text=True)
        recovery = json.loads(completed.stdout)
        self.assertEqual("recorded", recovery["status"])
        rejoined = gates.record_preflight_recovery(self.project, self.contract, "api", "Repeated without a new attempt")
        self.assertEqual((recovery["recovery_path"], True), (rejoined["recovery_path"], rejoined["rejoined"]))
        policy = ((str(self.repo.resolve()), ("private",)),)
        bound = gates.record_preflight_recovery(self.project, self.contract, "api", "Original correction",
                                                inherited_policy=policy, expected_contract_sha256=workflow.sha(self.contract))
        self.assertEqual((recovery["recovery_path"], True), (bound["recovery_path"], bound["rejoined"]))
        recovery_record = Path(recovery["recovery_path"])
        original_recovery = recovery_record.read_bytes()
        altered_recovery = json.loads(original_recovery)
        altered_recovery["state_sha256"] = "0" * 64
        recovery_record.write_text(json.dumps(altered_recovery))
        try:
            with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
                with self.assertRaisesRegex(ValueError, "recovery evidence changed"):
                    gates.advance(self.project, self.contract, "api", kind="preflight")
        finally:
            recovery_record.write_bytes(original_recovery)
        # A legacy recover-preflight record must remain usable when the
        # supervising controller resumes with a selected contract hash.
        with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
            self.assertEqual("ready", self.finish_preflight()["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

        self.source.write_text("later implementation\n")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        state = workflow.history(self.run / "api")[0][1]
        first_stdout = self.run / "operations" / ("auto-preflight-" + workflow.sha(state) + "-stdout")
        original_stdout = first_stdout.read_bytes()
        first_stdout.write_bytes(original_stdout + b"tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        first_stdout.write_bytes(original_stdout)
        recovery_path = Path(recovery["recovery_path"])
        original = recovery_path.read_bytes()
        altered = json.loads(original)
        altered["reason"] = "A different correction"
        recovery_path.write_text(json.dumps(altered))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        altered = json.loads(original)
        altered["state_sha256"] = "0" * 64
        recovery_path.write_text(json.dumps(altered))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_bound_preflight_recovery_resumes_historical_worker(self):
        marker = self.project / "environment-ready"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "preflight_recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "environment is ready", "argv": [sys.executable, "-I", "-B", "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        supervisor = gates.load("autonomous_supervisor")
        self.save("run.json", {"schema_version": 2, "run_id": self.c["run_id"], "workflow": self.c["workflow"],
                               "repos": self.c["repos"], "started_at": datetime.now(timezone.utc).isoformat(),
                               "description": "Historical run"})
        supervisor.schedule.binding(Path(self.contract), self.c, datetime.now(timezone.utc))
        failed = self.finish_preflight()
        self.assertEqual("blocked", failed["status"], failed)
        operations = self.run / "operations"
        request = json.loads((operations / (failed["phase_id"] + "-worker-request.json")).read_text())
        self.assertNotIn("worker_binding_sha256", request)
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock"):
            (operations / name).touch(mode=0o600)
        controller, control = (operations / "supervisor.lock").stat(), (operations / "supervisor-control.lock").stat()
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": self.contract,
                  "contract_sha256": workflow.sha(self.contract), "host": "codex", "executable": sys.executable,
                  "lock_device": controller.st_dev, "lock_inode": controller.st_ino,
                  "control_device": control.st_dev, "control_inode": control.st_ino}
        gates.journal.publish(operations / "supervisor-config.json", config)
        gates.journal.publish(operations / "supervisor-status.json", {**failed, "repo": "api", "stage": "preflight"})
        protected = [operations / "supervisor-config.json", operations / "scheduler-start.json",
                     operations / (failed["phase_id"] + "-worker-request.json"),
                     self.run / "telemetry" / (failed["phase_id"] + "-end.json")]
        original = {path: path.read_bytes() for path in protected}
        marker.touch()
        selected = workflow.sha(self.contract)
        configuration = workflow.sha(operations / "supervisor-config.json")
        result = supervisor.bound_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
            inherited_policy=(), expected_contract_sha256=selected, expected_config_sha256=configuration)
        self.assertEqual("recorded", result["status"], result)
        selection = ["--contract", self.contract, "--contract-sha256", selected,
                     "--controller-config-sha256", configuration,
                     "--repositories", json.dumps([{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]),
                     "--read-policy", json.dumps({"read_excludes": self.c.get("read_excludes", {}),
                                                 "inherited_read_policy": self.c.get("inherited_read_policy")})]
        recover = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "recover-preflight",
                   "--repo", "api", "--reason", "Fixed the environment", *selection]
        joined = subprocess.run(recover, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, joined.returncode, joined.stderr)
        joined_result = json.loads(joined.stdout)
        self.assertEqual("recorded", joined_result["status"], joined_result)
        self.assertEqual(result["recovery_path"], joined_result["recovery_path"])
        excluded = ((str(self.run), ("operations/" + failed["phase_id"] + "-stdout",)),)
        saved = json.loads((operations / "supervisor-status.json").read_text())
        with workflow.state.controller_binding.scope(self.contract, excluded, selected), \
             patch.object(supervisor.journal, "inspect", wraps=supervisor.journal.inspect) as inspect:
            refused = supervisor.start(self.project, self.contract, "codex", sys.executable,
                expected_status=saved, inherited_policy=excluded, expected_contract_sha256=selected,
                expected_config_sha256=configuration)
        self.assertEqual("uncertain", refused["status"], refused)
        self.assertIn("read_excludes", refused["reason"])
        self.assertFalse(any(call.args[1] == failed["phase_id"] for call in inspect.call_args_list))
        resume = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "resume", *selection]
        resumed = subprocess.run(resume, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertEqual("running", json.loads(resumed.stdout)["status"], resumed.stdout)
        try:
            until = time.monotonic() + 60
            while time.monotonic() < until:
                if workflow.history(self.run / "api")[-1][2]["status"] == "ready":
                    break
                time.sleep(.05)
            else:
                self.fail("Historical controller did not recheck preflight")
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            self.assertEqual(original, {path: path.read_bytes() for path in protected})
        finally:
            supervisor.stop(self.contract)
            until = time.monotonic() + 30
            while time.monotonic() < until:
                if supervisor.status(self.contract).get("status") not in {"running", "stopping"}:
                    break
                time.sleep(.05)

    def test_preflight_recoveries_remain_bounded_and_seal_both_failures(self):
        marker = self.project / "environment-ready"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 1)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 2, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        self.assertEqual("blocked", self.finish_preflight()["status"])
        first = gates.record_preflight_recovery(self.project, self.contract, "api", "First attempted correction")
        bound = json.loads(Path(first["recovery_path"]).read_text())
        stdout = Path(next(path for path in bound["artifact_hashes"] if path.endswith("-stdout")))
        original_stdout = stdout.read_bytes()
        stdout.write_bytes(original_stdout + b"tampered")
        with self.assertRaises(ValueError):
            gates.advance(self.project, self.contract, "api", kind="preflight")
        stdout.write_bytes(original_stdout)
        failed_record = Path(next(path for path in bound["artifact_hashes"] if path.endswith("-record.json")))
        original_record = failed_record.read_bytes()
        failed_record.write_bytes(original_record + b"tampered")
        with self.assertRaises(ValueError):
            gates.advance(self.project, self.contract, "api", kind="preflight")
        failed_record.write_bytes(original_record)
        self.assertEqual("blocked", self.finish_preflight()["status"])
        second = gates.record_preflight_recovery(self.project, self.contract, "api", "Second attempted correction")
        self.assertEqual((1, 2), (first["recovery"], second["recovery"]))
        marker.touch()
        self.assertEqual("ready", self.finish_preflight()["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        first_path = Path(first["recovery_path"])
        first_path.write_text(first_path.read_text().replace("First attempted correction", "changed"))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preflight_recovery_does_not_replace_a_live_probe(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c",
                                                                  "import time,sys; time.sleep(8); sys.exit(1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        started = gates.advance(self.project, self.contract, "api", kind="preflight")
        self.assertEqual("running", started["status"])
        with self.assertRaisesRegex(ValueError, "completed failed operation"):
            gates.record_preflight_recovery(self.project, self.contract, "api", "Probe is still running")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual([], list((self.run / "operations").glob("auto-preflight-*-recovery-*.json")))

    def test_preflight_recovery_rejects_a_gap_in_the_recorded_chain(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 2, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.move("initialized")
        state_path = workflow.history(self.run / "api")[-1][1]
        marker = gates.preflight_recovery.marker_path(Path(self.contract), workflow.sha(state_path), 2)
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("{}")
        with self.assertRaisesRegex(ValueError, "recovery history has a gap"):
            gates.advance(self.project, self.contract, "api", kind="preflight")

    def test_preflight_recovery_accepts_failed_check_after_worker_loss(self):
        started_file, release, fixed = (self.project / name for name in ("probe-started", "probe-release", "environment-fixed"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time,sys; started=pathlib.Path(" + repr(str(started_file)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); fixed=pathlib.Path(" + repr(str(fixed)) + "); "
                "started.touch(); exec('while not release.exists():\\n time.sleep(.02)'); sys.exit(0 if fixed.exists() else 1)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        started = gates.advance(self.project, self.contract, "api", kind="preflight")
        deadline = time.monotonic() + 120
        while not started_file.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started_file.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        failure = self.finish_preflight()
        self.assertEqual("blocked", failure["status"], failure)
        self.assertEqual("failed", failure["phase_status"], failure)
        self.assertFalse((self.run / "operations" / (started["phase_id"] + "-result.json")).exists())
        fixed.touch()
        recovery = gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment")
        self.assertEqual("recorded", recovery["status"])
        self.assertEqual("ready", self.finish_preflight()["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        end = self.run / "operations" / (started["phase_id"] + "-process-end.json")
        end.write_bytes(end.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preflight_refuses_a_later_attempt_when_the_first_boundary_is_missing(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.move("initialized")
        previous = workflow.history(self.run / "api")[-1][1]
        telemetry = self.run / "telemetry"
        telemetry.mkdir(exist_ok=True)
        (telemetry / ("auto-preflight-" + workflow.sha(previous) + "-retry-1-start.json")).write_text("{}")
        with self.assertRaisesRegex(ValueError, "missing earlier boundary"):
            gates.advance(self.project, self.contract, "api", kind="preflight")

    def test_preflight_recovers_completed_probe_after_worker_loss(self):
        marker, release, counter = (self.project / name for name in ("preflight-started", "preflight-release", "preflight-count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        started = gates.advance(self.project, self.contract, "api", kind="preflight")
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_legacy_worker_is_not_repeated_while_binding_is_unverified(self):
        marker, release, counter = (self.project / name for name in ("legacy-started", "legacy-release", "legacy-count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        started = gates.advance(self.project, self.contract, "api", kind="preflight")
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        with workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)):
            live = gates.advance(self.project, self.contract, "api", kind="preflight")
            self.assertEqual("running", live["status"])
            os.kill(started["worker_pid"], signal.SIGKILL)
            release.touch()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                result = gates.advance(self.project, self.contract, "api", kind="preflight")
                if result["status"] == "blocked":
                    break
                time.sleep(.02)
            self.assertEqual("blocked", result["status"], result)
            self.assertIn("binding", result["reason"])
            while time.monotonic() < deadline:
                observed = gates.journal.inspect(self.run / "operations", started["phase_id"])
                if observed.get("status") == "finished" or observed.get("process", {}).get("status") == "exited":
                    break
                time.sleep(.02)
            self.assertTrue(observed.get("status") == "finished" or observed.get("process", {}).get("status") == "exited", observed)
        self.assertEqual("x", counter.read_text())
        self.assertFalse(any((self.run / "operations").glob(started["phase_id"] + "-retry-*-intent.json")))

    def test_preflight_resumes_after_phase_end_without_repeating_probe(self):
        counter = self.project / "preflight-count"
        code = "import pathlib; p=pathlib.Path(" + repr(str(counter)) + "); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        args = (self.project, self.contract, "api")
        result = gates.advance(*args, kind="preflight")
        deadline = time.monotonic() + 40
        with patch.object(gates.review, "helper", side_effect=OSError("controller interrupted")):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    result = gates.advance(*args, kind="preflight")
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Preflight did not finish: {result}")
        result = gates.advance(*args, kind="preflight")
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_passing_pre_review_checks_advance_with_actual_evidence(self):
        self.implemented("print('checked')")
        outcome = self.finish_pre_review()
        self.assertEqual("pre-review-passed", outcome["status"])
        self.assertEqual("passed", json.loads(Path(outcome["evidence_paths"][0]).read_text())["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_pre_review_check_does_not_advance(self):
        self.implemented("import sys; sys.exit(1)")
        outcome = self.finish_pre_review()
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("failed", outcome["phase_status"])
        self.assertEqual((0, 0), (outcome["technical_retries_used"], outcome["technical_retries_limit"]))
        self.assertEqual("failed", json.loads(Path(outcome["evidence_paths"]["early.tests"]).read_text())["status"])
        self.assertEqual(["early.tests"], [failure["id"] for failure in outcome["repairable_failures"]])
        self.assertEqual(outcome["evidence_paths"]["early.tests"], outcome["repairable_failures"][0]["path"])
        self.assertEqual("implemented", workflow.history(self.run / "api")[-1][2]["status"])

    def test_static_pre_review_check_is_not_treated_as_passed_without_inspection(self):
        self.c["pre_review_checks"]["api"][0] = {"id": "early.tests", "kind": "static",
                                                       "verification": "inspect source"}
        self.implemented()
        outcome = self.finish_pre_review()
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("unsupported", outcome["checks"]["early.tests"]["status"])
        self.assertEqual([], outcome["repairable_failures"])
        self.assertEqual("implemented", workflow.history(self.run / "api")[-1][2]["status"])

    def test_all_failed_pre_review_checks_are_bound_to_actual_evidence(self):
        extra = dict(self.c["pre_review_checks"]["api"][0])
        extra.pop("command")
        extra.update(id="../early-other", argv=[sys.executable, "-I", "-B", "-c", "raise SystemExit(7)"])
        self.c["pre_review_checks"]["api"].append(extra)
        self.implemented("raise SystemExit(4)")
        outcome = self.finish_pre_review()
        failures = outcome["repairable_failures"]
        self.assertEqual(["../early-other", "early.tests"], [failure["id"] for failure in failures])
        for failure in failures:
            record = json.loads(Path(failure["path"]).read_text())
            self.assertEqual(failure["id"], record["criterion_id"])
            self.assertNotEqual(0, record["exit_code"])

    def test_changed_pre_review_failure_cannot_be_reused_as_repair_input(self):
        self.implemented("raise SystemExit(4)")
        outcome = self.finish_pre_review()
        failure = Path(outcome["repairable_failures"][0]["path"])
        failure.write_text(failure.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "evidence changed"):
            gates.advance(self.project, self.contract, "api", kind="pre-review")

    def test_pre_review_continues_after_worker_loss_without_repeating_check(self):
        marker, release, counter = (self.project / name for name in ("early-started", "early-release", "early-count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.implemented(code)
        args = (self.project, self.contract, "api")
        started = gates.advance(*args, kind="pre-review")
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 30
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args, kind="pre-review")
        self.assertEqual("pre-review-passed", outcome["status"])
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_pre_review_recovers_after_phase_end_before_transition(self):
        counter = self.project / "early-count"
        code = "import pathlib; p=pathlib.Path(" + repr(str(counter)) + "); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        self.implemented(code)
        args = (self.project, self.contract, "api")
        outcome = gates.advance(*args, kind="pre-review")
        deadline = time.monotonic() + 30
        with patch.object(gates.review, "helper", side_effect=OSError("controller interrupted")):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = gates.advance(*args, kind="pre-review")
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Pre-review did not finish: {outcome}")
        outcome = gates.advance(*args, kind="pre-review")
        self.assertEqual("pre-review-passed", outcome["status"])
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def finish(self):
        args = (self.project, self.contract, "api")
        outcome = gates.advance(*args)
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args)
        return outcome

    def test_passing_gate_is_recorded_once_and_advances_lifecycle(self):
        counter = self.project / "count"
        code = "import pathlib; p=pathlib.Path(" + repr(str(counter)) + "); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        self.reviewed(code)
        result = self.finish()
        self.assertEqual("gates-passed", result["status"])
        self.assertEqual("x", counter.read_text())
        self.assertEqual("passed", json.loads(Path(result["evidence_paths"][0]).read_text())["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_bound_gate_carries_policy_to_runner_and_evidence_helper(self):
        self.reviewed("import os; assert 'SHIP_CONTROLLER_BINDING_FD' not in os.environ")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        args = (self.project, self.contract, "api")
        outcome, deadline = {"status": "running"}, time.monotonic() + 60
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
                outcome = gates.advance(*args)
            if outcome["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("gates-passed", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                            expected_sha256=selected)["status"])

    def test_failed_bound_handoff_stops_gate_without_starting_another_attempt(self):
        self.reviewed("print('gate')")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        operations = self.run / "operations"
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            with patch.object(gates.journal, "start_worker", return_value=None):
                started = gates.advance(self.project, self.contract, "api")
            identifier = started["phase_id"]
            task = json.loads((operations / (identifier + "-gate-task.json")).read_text())
            with patch.object(gates.journal, "write_handoff", side_effect=BrokenPipeError("forced handoff failure")):
                with self.assertRaisesRegex(BrokenPipeError, "forced handoff failure"):
                    gates.journal.execute(operations, identifier, task["argv"], self.project,
                                          locks=task["locks"], policy_contract=self.contract)
            observed = gates.advance(self.project, self.contract, "api")
        self.assertEqual("blocked", observed["status"], observed)
        self.assertIn("handoff failed", observed["reason"])
        self.assertEqual(1, len(list(operations.glob("auto-gates-*-intent.json"))))
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_failed_handoff_marker_publication_still_prevents_gate_retry(self):
        self.reviewed("print('gate')")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        operations = self.run / "operations"
        publish = gates.journal.publish_at
        def fail_marker(directory, name, value, **kwargs):
            if name.endswith(("-handoff-failure.json", "-handoff-complete.json")):
                raise OSError("marker publication failed")
            return publish(directory, name, value, **kwargs)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            with patch.object(gates.journal, "start_worker", return_value=None):
                started = gates.advance(self.project, self.contract, "api")
            identifier = started["phase_id"]
            task = json.loads((operations / (identifier + "-gate-task.json")).read_text())
            with patch.object(gates.journal, "write_handoff", side_effect=BrokenPipeError("closed")), \
                 patch.object(gates.journal, "publish_at", side_effect=fail_marker):
                with self.assertRaisesRegex(OSError, "marker publication failed"):
                    gates.journal.execute(operations, identifier, task["argv"], self.project,
                                          locks=task["locks"], policy_contract=self.contract)
            observed = gates.advance(self.project, self.contract, "api")
        self.assertEqual("blocked", observed["status"], observed)
        self.assertIn("handoff was not confirmed", observed["reason"])
        self.assertEqual(1, len(list(operations.glob("auto-gates-*-intent.json"))))

    def test_failed_gate_is_preserved_and_does_not_advance(self):
        self.reviewed("import sys; sys.exit(1)")
        result = self.finish()
        self.assertEqual("blocked", result["status"])
        self.assertEqual("failed", result["phase_status"])
        self.assertEqual((0, 0), (result["technical_retries_used"], result["technical_retries_limit"]))
        failed_evidence = Path(result["evidence_paths"]["gate.tests"])
        self.assertEqual("failed", json.loads(failed_evidence.read_text())["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("blocked", gates.advance(self.project, self.contract, "api")["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("*-intent.json"))))

    def test_recovery_probe_records_real_failed_gate_and_changed_dependency(self):
        marker = self.project / "dependency-ready"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("blocked", failed["status"], failed)
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        state = workflow.history(self.run / "api")[-1][1]
        probe = gates.load("recovery_probe")

        def finish_observation(boundary, reason=""):
            until = time.monotonic() + 30
            while time.monotonic() < until:
                result = probe.observe(self.contract, "api", state, failed["phase_id"], "gate.tests", boundary, reason)
                if result["status"] not in {"running", "uncertain"}:
                    return result
                time.sleep(.02)
            self.fail("Recovery observation did not finish")

        before = finish_observation("before")
        self.assertEqual("unavailable", before["status"], before)
        self.assertEqual(before, finish_observation("before"))
        marker.touch()
        after = finish_observation("after", "Dependency restored")
        self.assertEqual("available", after["status"], after)
        self.assertEqual(after, finish_observation("after", "Dependency restored"))
        self.assertNotEqual(before["operation"], after["operation"])

        prior_task = self.run / "operations" / (failed["phase_id"] + "-gate-task.json")
        original = prior_task.read_text()
        altered = json.loads(original)
        altered["argv"] = ["false"]
        prior_task.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "differs from its declared check"):
            finish_observation("before")
        prior_task.write_text(original)

    def test_recovery_probe_binds_real_pre_review_failure(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["pre_review_checks"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(7)"], "unavailable_exit_code": 7}
        self.implemented("raise SystemExit(1)")
        failed = self.finish_pre_review()
        self.assertEqual("blocked", failed["status"], failed)
        state = workflow.history(self.run / "api")[-1][1]
        probe = gates.load("recovery_probe")
        until = time.monotonic() + 30
        while time.monotonic() < until:
            result = probe.observe(self.contract, "api", state, failed["phase_id"],
                                   self.c["pre_review_checks"]["api"][0]["id"], "before")
            if result["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result["status"], result)

    def test_unstarted_recovery_probe_survives_controller_restart(self):
        counter = self.project / "restart-probe-count"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        code = ("import pathlib; p=pathlib.Path(" + repr(str(counter)) + "); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); raise SystemExit(7)")
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("blocked", failed["status"], failed)
        state = workflow.history(self.run / "api")[-1][1]
        started = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.save("run.json", {"started_at": started.isoformat()})
        _, run_sha = gates.journal.read(self.run / "run.json")
        _, contract_sha = gates.journal.read(self.contract)
        original_deadline = started + timedelta(seconds=86400)
        gates.journal.publish(self.run / "operations/scheduler-start.json", {
            "schema_version": 1, "run_id": self.c["run_id"], "contract_path": self.contract,
            "contract_sha256": contract_sha, "run_sha256": run_sha, "started_at": started.isoformat(),
            "deadline_at": original_deadline.isoformat()})
        probe = gates.load("recovery_probe")

        class Earlier(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(timezone.utc) - timedelta(seconds=20)

        args = (self.contract, "api", state, failed["phase_id"], "gate.tests", "after", "Service corrected")
        with patch.object(probe, "gates_module", return_value=gates), \
             patch.object(probe, "datetime", Earlier), \
             patch.object(gates.journal, "start_worker", side_effect=RuntimeError("controller stopped")):
            with self.assertRaisesRegex(RuntimeError, "controller stopped"):
                probe.observe(*args)
        before_count = counter.read_text()
        with ThreadPoolExecutor(max_workers=6) as pool:
            concurrent = list(pool.map(lambda _: probe.observe(*args), range(6)))
        self.assertTrue(all(item["status"] in {"running", "unavailable"} for item in concurrent), concurrent)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            result = probe.observe(*args)
            if result["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.05)
        self.assertEqual("unavailable", result["status"], result)
        self.assertEqual(before_count + "x", counter.read_text())
        task = json.loads((self.run / "operations" / (result["operation"] + "-recovery-probe-task.json")).read_text())
        self.assertEqual(original_deadline.isoformat(), task["deadline"])

    def test_concurrent_recovery_probe_calls_share_one_operation(self):
        counter = self.project / "recovery-probe-count"
        code = ("import pathlib,time; p=pathlib.Path(" + repr(str(counter)) + "); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); time.sleep(.2); raise SystemExit(7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        counter.unlink()
        state = workflow.history(self.run / "api")[-1][1]
        probe = gates.load("recovery_probe")
        def observe():
            return probe.observe(self.contract, "api", state, failed["phase_id"], "gate.tests", "after", "Dependency corrected")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: observe(), range(8)))
        self.assertTrue(all(result["status"] == "running" for result in results), results)
        self.assertEqual(1, len({result["operation"] for result in results}))
        until = time.monotonic() + 30
        while time.monotonic() < until:
            result = observe()
            if result["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result["status"], result)
        self.assertEqual("x", counter.read_text())

        inspect = gates.journal.inspect
        def lost_result(directory, identifier):
            if identifier == result["operation"]:
                return {"status": "uncertain", "process": {"status": "exited"}}
            return inspect(directory, identifier)
        with patch.object(probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "inspect", side_effect=lost_result):
            lost = observe()
        self.assertEqual("blocked", lost["status"], lost)
        self.assertIn("without a confirmed result", lost["reason"])
        self.assertEqual("x", counter.read_text())
        for observed, expected in (({"status": "uncertain"}, "uncertain"), ({"status": "absent"}, "blocked")):
            with self.subTest(observed=observed), patch.object(probe, "gates_module", return_value=gates), \
                 patch.object(gates.journal, "inspect", return_value=observed):
                self.assertEqual(expected, observe()["status"])
            self.assertEqual("x", counter.read_text())
        ledger = gates.load("recovery_ledger")
        with self.assertRaisesRegex(ValueError, "predates its request"):
            ledger.recover(self.contract, failed["blocker"], "Dependency corrected")
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))

    def test_concurrent_first_observation_waits_for_lock_anchor(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        probe = gates.load("recovery_probe")
        entered, release = threading.Event(), threading.Event()
        original_link = os.link

        def delayed_link(*args, **kwargs):
            if args[1] == "same-run-recovery.lock-anchor":
                entered.set()
                if not release.wait(30):
                    raise TimeoutError("Test did not release lock initialization")
            return original_link(*args, **kwargs)

        class Runtime:
            @staticmethod
            def guard(*args, **kwargs):
                pass

        with patch.object(probe.os, "link", side_effect=delayed_link), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(probe.ensure_history_lock, self.contract, workflow=gates.workflow,
                                journal=gates.journal, runtime=Runtime())
            try:
                self.assertTrue(entered.wait(30))
                self.assertEqual("initializing", probe.ensure_history_lock(self.contract, workflow=gates.workflow,
                                                                            journal=gates.journal, runtime=Runtime()))
            finally:
                release.set()
            self.assertTrue(first.result(timeout=30))
        self.assertTrue(probe.ensure_history_lock(self.contract, workflow=gates.workflow,
                                                 journal=gates.journal, runtime=Runtime()))

    def test_lock_initialization_guards_existing_probe_history(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        protected = operations / ("recovery-probe-" + "0" * 64 + "-recovery-probe-task.json")
        protected.write_text("protected fixture")
        probe = gates.load("recovery_probe")

        class Runtime:
            @staticmethod
            def guard(contract, paths):
                if protected in paths:
                    raise ValueError("read_excludes")

        with self.assertRaisesRegex(ValueError, "history cannot be verified.*read_excludes"):
            probe.ensure_history_lock(self.contract, workflow=gates.workflow, journal=gates.journal, runtime=Runtime())
        self.assertFalse((operations / "same-run-recovery.lock").exists())

    def test_initialization_completed_before_shared_lock_is_rechecked(self):
        (self.run / "operations").mkdir(exist_ok=True)
        probe = gates.load("recovery_probe")
        entered, release = threading.Event(), threading.Event()
        original_link, original_flock = os.link, fcntl.flock

        def delayed_link(*args, **kwargs):
            if args[1] == "same-run-recovery.lock-anchor":
                entered.set()
                if not release.wait(30):
                    raise TimeoutError("Test did not release lock initialization")
            return original_link(*args, **kwargs)

        def finish_before_shared(fd, flags):
            if flags == fcntl.LOCK_SH | fcntl.LOCK_NB:
                release.set()
                self.assertTrue(first.result(timeout=30))
            return original_flock(fd, flags)

        class Runtime:
            @staticmethod
            def guard(*args, **kwargs):
                pass

        with patch.object(probe.os, "link", side_effect=delayed_link), \
             patch.object(probe.fcntl, "flock", side_effect=finish_before_shared), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(probe.ensure_history_lock, self.contract, workflow=gates.workflow,
                                journal=gates.journal, runtime=Runtime())
            try:
                self.assertTrue(entered.wait(30))
                self.assertTrue(probe.ensure_history_lock(self.contract, workflow=gates.workflow,
                                                         journal=gates.journal, runtime=Runtime()))
            finally:
                release.set()

    def test_initialization_cleanup_failure_releases_lock(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        probe = gates.load("recovery_probe")
        original_unlink = os.unlink

        def fail_temporary(name, *args, **kwargs):
            if str(name).startswith(".same-run-recovery-init-"):
                raise PermissionError("fixture cleanup failure")
            return original_unlink(name, *args, **kwargs)

        class Runtime:
            @staticmethod
            def guard(*args, **kwargs):
                pass

        with patch.object(probe.os, "unlink", side_effect=fail_temporary):
            with self.assertRaisesRegex(ValueError, "cleanup failed"):
                probe.ensure_history_lock(self.contract, workflow=gates.workflow, journal=gates.journal, runtime=Runtime())
        with (operations / "same-run-recovery.lock").open("r+") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_status_observes_recovery_writer_before_its_request_is_published(self):
        marker = self.project / "dependency-restored"
        code = ("import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        diagnosis = gates.load("status_diagnosis")
        lock_path = self.run / "operations/same-run-recovery.lock"
        self.assertTrue(lock_path.is_file())
        # A missing lock must not be recreated while an old writer may hold it.
        saved = lock_path.with_name("saved-recovery.lock")
        lock_path.rename(saved)
        try:
            legacy = diagnosis.attach_budget(failed, self.contract, gates.workflow, gates.journal, gates.runtime)
            self.assertIn("Recovery serialization lock is missing", legacy["diagnosis"]["budget_error"])
            self.assertFalse(lock_path.exists(), "Read-only status created a legacy lock")
            ledger = gates.load("recovery_ledger")
            missing = ledger.recover(self.contract, failed["blocker"], "Restored service")
            self.assertEqual("uncertain", missing["status"], missing)
            self.assertTrue(missing["observation"]["possibly_live"])
            self.assertFalse(lock_path.exists(), "Recovery recreated a missing legacy lock")
            value = gates.workflow.contract(self.contract)
            anchor = lock_path.with_name("same-run-recovery.lock-anchor")
            saved_anchor = anchor.with_name("saved-recovery-anchor")
            anchor.rename(saved_anchor)
            try:
                for raises in (False, True):
                    def start_writer(*args, **kwargs):
                        lock_path.touch()
                        if raises:
                            raise ValueError("Incomplete history")
                        return [object()]
                    try:
                        with patch.object(ledger, "history", side_effect=start_writer), self.assertRaises(BlockingIOError):
                            diagnosis.recovery_history_snapshot(self.contract, value, ledger, gates.workflow,
                                                                gates.journal, gates.runtime, bound=False)
                    finally:
                        lock_path.unlink(missing_ok=True)
            finally:
                saved_anchor.rename(anchor)
        finally:
            saved.rename(lock_path)
        # A second observer must not manufacture a new lock while a writer
        # retains the unlinked inode, and a replacement name is not its anchor.
        with lock_path.open("r+") as old_lock:
            fcntl.flock(old_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_path.rename(saved)
            try:
                with self.assertRaisesRegex(ValueError, "serialization lock is missing"):
                    ledger.probe.ensure_history_lock(self.contract, workflow=gates.workflow,
                                                     journal=gates.journal, runtime=gates.runtime)
                lock_path.touch()
                replaced = ledger.recover(self.contract, failed["blocker"], "Restored service")
                self.assertEqual("uncertain", replaced["status"], replaced)
                self.assertIn("serialization lock changed", replaced["reason"])
            finally:
                lock_path.unlink(missing_ok=True)
                saved.rename(lock_path)
        marker.touch()
        ledger = gates.load("recovery_ledger")
        held, release = threading.Event(), threading.Event()
        original_history = ledger.history
        def wait_before_history(*args, **kwargs):
            held.set()
            if not release.wait(30):
                raise TimeoutError("Test did not release recovery writer")
            return original_history(*args, **kwargs)
        with patch.object(ledger, "history", side_effect=wait_before_history), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(ledger.recover, self.contract, failed["blocker"], "Restored service")
            try:
                self.assertTrue(held.wait(30), "Recovery writer did not reach its locked history read")
                for result in (failed, {"status": "completed"}):
                    observed = diagnosis.attach_budget(result, self.contract, gates.workflow, gates.journal, gates.runtime)
                    self.assertEqual("observe", observed["diagnosis"]["next_action"])
                    self.assertEqual("Recovery history is being updated", observed["diagnosis"]["budget_error"])
                    if result["status"] == "completed":
                        self.assertEqual("uncertain", observed["status"])
                self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))
            finally:
                release.set()
            recovery = pending.result(timeout=30)
        self.assertEqual(1, recovery["recovery"])
        held.clear()
        release.clear()
        original_observe = ledger.probe.observe
        def wait_before_after_probe(*args, **kwargs):
            if len(args) > 5 and args[5] == "after":
                held.set()
                if not release.wait(30):
                    raise TimeoutError("Test did not release pending recovery writer")
            return original_observe(*args, **kwargs)
        with patch.object(ledger.probe, "observe", side_effect=wait_before_after_probe), ThreadPoolExecutor(max_workers=1) as pool:
            joined = pool.submit(ledger.recover, self.contract, failed["blocker"], "Restored service")
            try:
                self.assertTrue(held.wait(30), "Recovery writer did not reach its after-observation")
                observed = diagnosis.attach_budget(failed, self.contract, gates.workflow, gates.journal, gates.runtime)
                self.assertEqual("observe", observed["diagnosis"]["next_action"])
                self.assertEqual("Recovery history is being updated", observed["diagnosis"]["budget_error"])
            finally:
                release.set()
            self.assertEqual(1, joined.result(timeout=30)["recovery"])
        def verify_snapshot_lock(entries):
            self.assertEqual(1, len(entries))
            with lock_path.open("r") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "observed under lock"
        _, proof = diagnosis.recovery_history_snapshot(self.contract, gates.workflow.contract(self.contract), ledger,
                                                        gates.workflow, gates.journal, gates.runtime, bound=False,
                                                        observe=verify_snapshot_lock)
        self.assertEqual("observed under lock", proof)
        observed = diagnosis.attach_budget(failed, self.contract, gates.workflow, gates.journal, gates.runtime)
        self.assertNotEqual("Recovery history is being updated", observed["diagnosis"].get("budget_error"))
        self.assertEqual(1, observed["diagnosis"]["budgets"]["recovery_retries"]["used"])
        lock_path.rename(saved)
        try:
            observed = diagnosis.attach_budget(failed, self.contract, gates.workflow, gates.journal, gates.runtime)
            self.assertIn("Recovery serialization lock is missing", observed["diagnosis"]["budget_error"])
            self.assertNotEqual("recover", observed["diagnosis"]["next_action"])
            self.assertFalse(lock_path.exists(), "Read-only status recreated the missing lock")
            missing = ledger.recover(self.contract, failed["blocker"], "Restored service")
            self.assertEqual("uncertain", missing["status"], missing)
            self.assertTrue(missing["observation"]["possibly_live"])
            self.assertFalse(lock_path.exists(), "Recovery recreated a missing lock with recorded history")
        finally:
            saved.rename(lock_path)

    def race_recovery_requests(self, ledger, requests):
        """Hold the winner until the other caller has actually contended for its lock."""
        barrier = threading.Barrier(2)
        contender = threading.Event()
        owner_acquired = threading.Event()
        counter_lock = threading.Lock()
        attempts = 0
        owner_thread = None
        original_flock, original_observe, original_history = fcntl.flock, ledger.probe.observe, ledger.history
        lock_path = self.run / "operations/same-run-recovery.lock"
        def lock_with_contention(fd, flags):
            nonlocal attempts, owner_thread
            if flags in (fcntl.LOCK_EX, fcntl.LOCK_EX | fcntl.LOCK_NB):
                try:
                    same = os.path.samestat(os.fstat(fd), os.stat(lock_path))
                except FileNotFoundError:
                    same = False
                if same:
                    if flags & fcntl.LOCK_NB:
                        with counter_lock:
                            attempts += 1
                            position = attempts
                        if position == 1:
                            result = original_flock(fd, flags)
                            owner_thread = threading.get_ident()
                            owner_acquired.set()
                            return result
                        if position == 2:
                            self.assertTrue(owner_acquired.wait(60), "First recovery did not acquire the run lock")
                            try:
                                original_flock(fd, flags)
                            except BlockingIOError:
                                contender.set()
                                raise
                            else:
                                original_flock(fd, fcntl.LOCK_UN)
                                raise AssertionError("Second recovery did not encounter the held run lock")
                    result = original_flock(fd, flags)
                    owner_thread = threading.get_ident()
                    owner_acquired.set()
                    return result
            return original_flock(fd, flags)
        def history_under_lock(*args, **kwargs):
            self.assertEqual(owner_thread, threading.get_ident(), "Recovery history was read without the run lock")
            return original_history(*args, **kwargs)
        def observe_after_contender(*args, **kwargs):
            if len(args) > 5 and args[5] == "after":
                self.assertTrue(contender.wait(60), "Second recovery did not contend for the run lock")
            return original_observe(*args, **kwargs)
        def recover(pair):
            barrier.wait(timeout=60)
            return ledger.recover(self.contract, pair[0], pair[1])
        with patch.object(ledger.fcntl, "flock", side_effect=lock_with_contention), \
             patch.object(ledger.probe, "observe", side_effect=observe_after_contender), \
             patch.object(ledger, "history", side_effect=history_under_lock), \
             ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(recover, requests))

    def test_concurrent_recovery_requests_share_run_wide_reservation(self):
        marker, counter = (self.project / name for name in ("dependency-restored", "recovery-attempts"))
        code = ("import pathlib,time,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                "c=pathlib.Path(" + repr(str(counter)) + "); "
                "c.write_text(c.read_text()+'x' if c.exists() else 'x'); time.sleep(.2); "
                "sys.exit(0 if p.exists() else 7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        marker.touch()
        ledger = gates.load("recovery_ledger")
        def recover(reason):
            return ledger.recover(self.contract, failed["blocker"], reason)
        joined = self.race_recovery_requests(ledger, [(failed["blocker"], "Restored service")] * 2)
        self.assertEqual({1}, {result["recovery"] for result in joined})
        self.assertEqual(1, len({result["recovery_path"] for result in joined}))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(recover, ["Restored service"] * 8))
        self.assertTrue(all(result["recovery"] == 1 for result in results), results)
        until = time.monotonic() + 30
        while time.monotonic() < until:
            result = recover("Restored service")
            if result["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", result["status"], result)
        self.assertEqual((1, 2), (result["recovery_retries_used"], result["recovery_retries_limit"]))
        self.assertEqual("xx", counter.read_text())
        self.assertEqual(1, recover("Another description")["recovery"])
        before_path = Path(json.loads(Path(result["recovery_path"]).read_text())["before_path"])
        before_path.write_text(before_path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "does not bind its blocker"):
            recover("Restored service")

    def test_recovery_refuses_replaced_serialization_lock_before_history(self):
        code = "raise SystemExit(7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        ledger = gates.load("recovery_ledger")
        lock_path = self.run / "operations/same-run-recovery.lock"
        saved_path = lock_path.with_name("saved-recovery.lock")
        original_flock, replaced = fcntl.flock, []
        def replace_after_lock(fd, flags):
            result = original_flock(fd, flags)
            if (not replaced and flags == fcntl.LOCK_EX | fcntl.LOCK_NB
                    and os.path.samestat(os.fstat(fd), os.stat(lock_path))):
                lock_path.rename(saved_path)
                lock_path.touch(mode=0o600)
                replaced.append(True)
            return result
        try:
            with patch.object(ledger.fcntl, "flock", side_effect=replace_after_lock):
                unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
                self.assertEqual("uncertain", unresolved["status"], unresolved)
                self.assertIsNone(unresolved["recovery_retries_used"])
        finally:
            if replaced:
                lock_path.unlink()
                saved_path.rename(lock_path)
        self.assertEqual([True], replaced)
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))

    def test_recovery_reports_lock_loss_at_request_and_result_publication(self):
        code = "raise SystemExit(7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        ledger = gates.load("recovery_ledger")
        lock_path = self.run / "operations/same-run-recovery.lock"
        saved_path = lock_path.with_name("saved-recovery.lock")
        original_publish = gates.journal.publish_at
        def inject(target, after):
            def publish(directory, name, value, **kwargs):
                if name != target:
                    return original_publish(directory, name, value, **kwargs)
                def replace():
                    lock_path.rename(saved_path)
                    lock_path.touch(mode=0o600)
                if not after:
                    prior = kwargs.get("before_link")
                    def replace_before_link():
                        replace()
                        prior()
                    kwargs["before_link"] = replace_before_link
                    return original_publish(directory, name, value, **kwargs)
                result = original_publish(directory, name, value, **kwargs)
                replace()
                return result
            return publish
        def restore():
            if saved_path.exists():
                lock_path.unlink()
                saved_path.rename(lock_path)
        request = self.run / "operations/same-run-recovery-1-request.json"
        result_path = self.run / "operations/same-run-recovery-1-result.json"
        try:
            with patch.object(gates.journal, "publish_at", side_effect=inject(request.name, False)):
                unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
                self.assertEqual("uncertain", unresolved["status"], unresolved)
                self.assertIsNone(unresolved["recovery_retries_used"])
            self.assertFalse(request.exists())
        finally:
            restore()
        try:
            with patch.object(gates.journal, "publish_at", side_effect=inject(request.name, True)):
                uncertain = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual(("uncertain", None, 0, str(request)),
                             (uncertain["status"], uncertain["recovery_retries_used"],
                              uncertain["recovery_retries_used_at_least"], uncertain["publication_path"]))
            self.assertIsNone(uncertain["recovery_retries_remaining"])
            self.assertTrue(uncertain["reconciliation_required"])
            self.assertTrue(request.exists())
        finally:
            restore()
        original_observe = ledger.probe.observe
        def lose_lock_after_start(*args, **kwargs):
            observed = original_observe(*args, **kwargs)
            if len(args) > 5 and args[5] == "after":
                lock_path.rename(saved_path)
                lock_path.touch(mode=0o600)
            return observed
        try:
            with patch.object(ledger.probe, "observe", side_effect=lose_lock_after_start):
                started = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual(("uncertain", "observe", None, 1),
                             (started["status"], started["next_action"], started["recovery_retries_used"],
                              started["recovery_retries_used_at_least"]))
            self.assertTrue(started["reconciliation_required"])
        finally:
            restore()
        operation = started["observation"]["operation"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = gates.journal.inspect(self.run / "operations", operation)
            if observed["status"] == "finished":
                break
            time.sleep(.02)
        self.assertEqual("finished", observed["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob(operation + "-intent.json"))))
        try:
            with patch.object(gates.journal, "publish_at", side_effect=inject(result_path.name, False)):
                unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
                self.assertEqual("uncertain", unresolved["status"], unresolved)
                self.assertIsNone(unresolved["recovery_retries_used"])
            self.assertFalse(result_path.exists())
        finally:
            restore()
        try:
            with patch.object(gates.journal, "publish_at", side_effect=inject(result_path.name, True)):
                uncertain = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual(("uncertain", None, 1, str(result_path)),
                             (uncertain["status"], uncertain["recovery_retries_used"],
                              uncertain["recovery_retries_used_at_least"], uncertain["publication_path"]))
            self.assertIsNone(uncertain["recovery_retries_remaining"])
            self.assertTrue(uncertain["reconciliation_required"])
            self.assertTrue(result_path.exists())
        finally:
            restore()
        joined = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
        self.assertEqual(("blocked", 1), (joined["status"], joined["recovery"]))
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))
        tasks = [json.loads(path.read_text()) for path in (self.run / "operations").glob("*-recovery-probe-task.json")]
        self.assertEqual([operation], [task["id"] for task in tasks if task.get("boundary") == "after"])

    def test_recovery_keeps_live_probe_after_launch_error_and_lock_loss(self):
        hold = self.project / "hold-recovery-probe"
        started = self.project / "recovery-probe-started"
        code = ("import pathlib,time; p=pathlib.Path(%r); " % str(hold)
                + "p.exists() and pathlib.Path(%r).touch(); " % str(started)
                + "exec('while p.exists():\\n time.sleep(.05)'); raise SystemExit(7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        ledger = gates.load("recovery_ledger")
        supervisor_spec = importlib.util.spec_from_file_location("ship_test_lock_loss_supervisor", HERE / "autonomous_supervisor.py")
        supervisor = importlib.util.module_from_spec(supervisor_spec)
        supervisor_spec.loader.exec_module(supervisor)
        directory = self.run / "operations"
        controller_lock, control_lock = directory / "supervisor.lock", directory / "supervisor-control.lock"
        controller_lock.touch(mode=0o600)
        control_lock.touch(mode=0o600)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": sys.executable,
                  "lock_device": controller_lock.stat().st_dev, "lock_inode": controller_lock.stat().st_ino,
                  "control_device": control_lock.stat().st_dev, "control_inode": control_lock.stat().st_ino}
        blocker_task = json.loads((directory / (failed["blocker"] + "-recovery-probe-task.json")).read_text())
        raw_failure = {**failed, "phase_status": failed["failed_phase_status"]}
        hold.touch()
        self.addCleanup(lambda: hold.unlink(missing_ok=True))
        original_observe = ledger.probe.observe
        def fail_after_launch(*args, **kwargs):
            result = original_observe(*args, **kwargs)
            if len(args) > 5 and args[5] == "after":
                raise RuntimeError("Waiter could not start")
            return result
        with patch.object(ledger.probe, "observe", side_effect=fail_after_launch):
            first = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
        self.assertEqual(("uncertain", "observe", None, 1),
                         (first["status"], first["next_action"], first["recovery_retries_used"],
                          first["recovery_retries_used_at_least"]))
        self.assertIn("Waiter could not start", first["reason"])
        operation = first["observation"]["operation"]
        start_deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < start_deadline:
            time.sleep(.02)
        self.assertTrue(started.exists(), "Recovery probe did not start")
        lock_path = self.run / "operations/same-run-recovery.lock"
        saved_path = lock_path.with_name("saved-recovery.lock")
        anchor = lock_path.with_name("same-run-recovery.lock-anchor")
        # A symlink cannot stand in for the lock, and neither status nor the
        # scheduler may mistake the unsafe open for a retryable failure.
        lock_path.rename(saved_path)
        lock_path.symlink_to(saved_path)
        try:
            supervisor.journal.publish(directory / "supervisor-config.json", config)
            descriptor = os.open(controller_lock, os.O_RDWR)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                calls = []
                def step(*args, **kwargs):
                    calls.append(None)
                    if len(calls) > 1:
                        return {"status": "blocked", "reason": "Unexpected supervisor retry"}
                    with workflow.state.controller_binding.scope(self.contract, (), config["contract_sha256"]):
                        return gates.observe_failed_dependencies(Path(self.contract), gates.workflow.contract(self.contract),
                                                                 "api", "gates", raw_failure)
                self.assertEqual("running", gates.journal.inspect(directory, operation)["status"])
                with patch.object(supervisor.schedule, "step", side_effect=step):
                    supervisor.worker(config, descriptor)
                self.assertEqual("running", gates.journal.inspect(directory, operation)["status"])
            finally:
                os.close(descriptor)
            controller_status = supervisor.status(self.contract)
            self.assertTrue(controller_status.get("reconciliation_required"), controller_status)
            self.assertEqual("uncertain", controller_status["status"], controller_status)
            self.assertEqual(1, len(calls))
            self.assertFalse(list((directory / "controller-recovery").glob("*/attempt-*.json")))
            # The supervisor above is an isolated control-path fixture. Drop
            # its synthetic config before returning to the unbound ledger
            # fixture, which has no scheduler-start binding.
            (directory / "supervisor-config.json").unlink()
            unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual("uncertain", unresolved["status"], unresolved)
            self.assertEqual(operation, unresolved["observation"].get("operation"), unresolved)
            before = ledger.probe.observe(self.contract, blocker_task["repo"], blocker_task["state_path"],
                                          blocker_task["phase_id"], blocker_task["check_id"], "before")
            self.assertEqual("uncertain", before["status"], before)
            stopped = gates.observe_failed_dependencies(Path(self.contract), gates.workflow.contract(self.contract),
                                                        "api", "gates", raw_failure)
            self.assertEqual("uncertain", stopped["status"], stopped)
            self.assertTrue(stopped["reconciliation_required"], stopped)
            self.assertIn("serialization lock", stopped["reason"])
            status = gates.load("status_diagnosis").attach_budget(failed, self.contract, gates.workflow,
                                                                  gates.journal, gates.runtime)
            self.assertEqual("observe", status["diagnosis"]["next_action"], status)
            self.assertEqual(operation, status["diagnosis"]["evidence"]["pending_recovery"]["observation"].get("operation"), status)
        finally:
            lock_path.unlink()
            saved_path.rename(lock_path)
        for missing_path in (lock_path, anchor):
            missing_path.rename(saved_path)
            try:
                unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
                self.assertEqual("uncertain", unresolved["status"], unresolved)
                self.assertEqual(operation, unresolved["observation"].get("operation"), unresolved)
                self.assertTrue(unresolved["observation"]["possibly_live"])
                self.assertIsNone(unresolved["recovery_retries_used"])
                status = gates.load("status_diagnosis").attach_budget(failed, self.contract, gates.workflow,
                                                                      gates.journal, gates.runtime)
                self.assertEqual("observe", status["diagnosis"]["next_action"], status)
                pending = status["diagnosis"]["evidence"]["pending_recovery"]
                self.assertEqual(operation, pending["observation"].get("operation"), status)
                self.assertIsNone(status["diagnosis"]["budgets"]["recovery_retries"]["used"])
            finally:
                saved_path.rename(missing_path)
        lock_path.chmod(0o644)
        try:
            unresolved = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual("uncertain", unresolved["status"], unresolved)
            self.assertEqual(operation, unresolved["observation"].get("operation"), unresolved)
        finally:
            lock_path.chmod(0o600)
        original_check = ledger.require_confirmed_check
        def replace_before_observation(*args, **kwargs):
            result = original_check(*args, **kwargs)
            lock_path.rename(saved_path)
            lock_path.touch(mode=0o600)
            return result
        try:
            with patch.object(ledger, "require_confirmed_check", side_effect=replace_before_observation):
                second = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            self.assertEqual(("uncertain", "observe", operation),
                             (second["status"], second["next_action"], second["observation"]["operation"]))
            self.assertTrue(second["reconciliation_required"])
        finally:
            if saved_path.exists():
                lock_path.unlink()
                saved_path.rename(lock_path)
            hold.unlink(missing_ok=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            finished = ledger.recover(self.contract, failed["blocker"], "Corrected condition")
            if finished["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual(("blocked", 1), (finished["status"], finished["recovery"]))
        tasks = [json.loads(path.read_text()) for path in (self.run / "operations").glob("*-recovery-probe-task.json")]
        self.assertEqual([operation], [task["id"] for task in tasks if task.get("boundary") == "after"])

    def test_contending_corrections_join_finished_unsuccessful_recovery(self):
        counter = self.project / "recovery-attempts"
        code = ("import pathlib,sys; p=pathlib.Path(" + repr(str(counter)) + "); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); sys.exit(7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        ledger = gates.load("recovery_ledger")
        first = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("running", first["status"], first)
        operation = first["observation"]["operation"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = gates.journal.inspect(self.run / "operations", operation)
            if observed["status"] == "finished":
                break
            time.sleep(.02)
        self.assertEqual("finished", observed["status"])
        results = self.race_recovery_requests(ledger, [(failed["blocker"], "Second correction"),
                                                        (failed["blocker"], "Third correction")])
        self.assertEqual({1}, {result["recovery"] for result in results})
        self.assertTrue(all(result["status"] in {"blocked", "uncertain"} for result in results), results)
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))
        self.assertEqual("xx", counter.read_text())
        # A status reader can hold the same lock without creating a reservation.
        # Waiting for it must not join the already completed unsuccessful one.
        reader_lock = self.run / "operations/same-run-recovery.lock"
        contended = threading.Event()
        original_flock = fcntl.flock
        def watch_flock(fd, flags):
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                if flags == fcntl.LOCK_EX | fcntl.LOCK_NB and os.path.samestat(os.fstat(fd), os.stat(reader_lock)):
                    contended.set()
                raise
        with reader_lock.open("rb") as reader:
            original_flock(reader.fileno(), fcntl.LOCK_SH)
            with patch.object(ledger.fcntl, "flock", side_effect=watch_flock), ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(ledger.recover, self.contract, failed["blocker"], "A later correction")
                try:
                    self.assertTrue(contended.wait(30), "Recovery did not wait for the status reader")
                finally:
                    original_flock(reader.fileno(), fcntl.LOCK_UN)
                ambiguous = pending.result(timeout=30)
        self.assertEqual(("uncertain", 1, "inspect-evidence"),
                         (ambiguous["status"], ambiguous["recovery"], ambiguous["next_action"]))
        self.assertEqual("First correction", ambiguous["recorded_reason"])
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))
        next_request = ledger.recover(self.contract, failed["blocker"], "A later correction")
        self.assertEqual(2, next_request["recovery"])
        self.assertEqual(2, next_request["recovery_retries_used"])

    def test_recovery_joins_result_published_after_snapshot_before_lock(self):
        code = "raise SystemExit(7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        ledger = gates.load("recovery_ledger")
        first = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("running", first["status"])
        operation = first["observation"]["operation"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = gates.journal.inspect(self.run / "operations", operation)
            if observed["status"] == "finished":
                break
            time.sleep(.02)
        self.assertEqual("finished", observed["status"])
        ready, released, scanning, owner_contended, shared = (threading.Event() for _ in range(5))
        original_flock, original_scandir, delayed_thread = fcntl.flock, os.scandir, []
        lock_path = self.run / "operations/same-run-recovery.lock"
        def wait_before_lock(fd, flags):
            same = os.path.samestat(os.fstat(fd), os.stat(lock_path))
            delayed = delayed_thread and threading.get_ident() == delayed_thread[0]
            if same and delayed and flags == fcntl.LOCK_SH | fcntl.LOCK_NB:
                result = original_flock(fd, flags)
                shared.set()
                return result
            if same and delayed and flags == fcntl.LOCK_UN:
                shared.clear()
            if same and delayed and flags == fcntl.LOCK_EX | fcntl.LOCK_NB:
                ready.set()
                self.assertTrue(released.wait(30), "First request did not complete")
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                if same and not delayed and flags == fcntl.LOCK_EX | fcntl.LOCK_NB:
                    owner_contended.set()
                raise
        def wait_during_snapshot(path):
            if (delayed_thread and threading.get_ident() == delayed_thread[0] and shared.is_set()
                    and isinstance(path, int) and os.path.samestat(os.fstat(path), os.stat(self.run / "operations"))):
                scanning.set()
                self.assertTrue(owner_contended.wait(30), "First request did not wait for the snapshot")
            return original_scandir(path)
        def delayed():
            delayed_thread.append(threading.get_ident())
            return ledger.recover(self.contract, failed["blocker"], "Concurrent correction")
        with patch.object(ledger.fcntl, "flock", side_effect=wait_before_lock), \
             patch.object(ledger.os, "scandir", side_effect=wait_during_snapshot), ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(delayed)
            try:
                self.assertTrue(scanning.wait(30), "Concurrent recovery did not start its snapshot")
                owner = ledger.recover(self.contract, failed["blocker"], "First correction")
                self.assertTrue(ready.wait(30), "Concurrent recovery did not reach the lock")
            finally:
                released.set()
            joined = waiting.result(timeout=30)
        self.assertEqual((1, 1), (owner["recovery"], joined["recovery"]))
        self.assertEqual("First correction", joined["reason"])
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))

    def test_concurrent_recovery_joins_after_result_publication_before_unlock(self):
        code = "raise SystemExit(7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        ledger = gates.load("recovery_ledger")
        first = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("running", first["status"])
        operation = first["observation"]["operation"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = gates.journal.inspect(self.run / "operations", operation)
            if observed["status"] == "finished":
                break
            time.sleep(.02)
        self.assertEqual("finished", observed["status"])
        published, contender = threading.Event(), threading.Event()
        original_publish, original_flock = gates.journal.publish_at, fcntl.flock
        lock_path = self.run / "operations/same-run-recovery.lock"
        def wait_after_publish(directory, name, *args, **kwargs):
            result = original_publish(directory, name, *args, **kwargs)
            if name == "same-run-recovery-1-result.json":
                published.set()
                self.assertTrue(contender.wait(30), "Concurrent recovery did not wait for the lock")
            return result
        def watch_flock(fd, flags):
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                if flags == fcntl.LOCK_EX | fcntl.LOCK_NB and os.path.samestat(os.fstat(fd), os.stat(lock_path)):
                    contender.set()
                raise
        with patch.object(gates.journal, "publish_at", side_effect=wait_after_publish), \
             patch.object(ledger.fcntl, "flock", side_effect=watch_flock), ThreadPoolExecutor(max_workers=2) as pool:
            owner = pool.submit(ledger.recover, self.contract, failed["blocker"], "First correction")
            self.assertTrue(published.wait(30), "Recovery result was not published")
            waiting = pool.submit(ledger.recover, self.contract, failed["blocker"], "Concurrent correction")
            first_result, second_result = owner.result(timeout=30), waiting.result(timeout=30)
        self.assertEqual((1, 1), (first_result["recovery"], second_result["recovery"]))
        self.assertEqual(("uncertain", "First correction", "inspect-evidence"),
                         (second_result["status"], second_result["recorded_reason"], second_result["next_action"]))
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))

    def test_controller_contention_joins_an_unsuccessful_recovery_without_spending_another_attempt(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(7)"], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        ledger = gates.load("recovery_ledger")
        until = time.monotonic() + 30
        while time.monotonic() < until:
            first = ledger.recover(self.contract, failed["blocker"], "First correction")
            if first["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual(("blocked", 1), (first["status"], first["recovery"]))
        joined = ledger.recover(self.contract, failed["blocker"], "Concurrent correction", controller_contended=True)
        self.assertEqual(("uncertain", 1, "First correction"),
                         (joined["status"], joined["recovery"], joined["recorded_reason"]))
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))
        later = ledger.recover(self.contract, failed["blocker"], "A new correction")
        self.assertEqual(2, later["recovery"])

    def prepare_two_unavailable_dependencies(self, code="raise SystemExit(7)"):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 3, "deadline_seconds": 86400}
        first = self.c["required_gates"]["api"][0]
        first["recovery_probe"] = {"argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        second = copy.deepcopy(first)
        second.update(id="gate.second", argv=[sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"])
        second.pop("command", None)
        self.c["required_gates"]["api"].append(second)
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        state = workflow.history(self.run / "api")[-1][1]
        probe = gates.load("recovery_probe")
        other_check = "gate.tests" if failed["check_id"] == "gate.second" else "gate.second"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            other = probe.observe(self.contract, "api", state, failed["phase_id"], other_check, "before")
            if other["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("unavailable", other["status"])
        ledger = gates.load("recovery_ledger")
        return failed, other, other_check, ledger

    def test_unrelated_pending_recovery_is_not_hidden_by_old_result(self):
        failed, other, other_check, ledger = self.prepare_two_unavailable_dependencies()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            old = ledger.recover(self.contract, failed["blocker"], "First correction")
            if old["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual(("blocked", 1), (old["status"], old["recovery"]))
        other_started, contender = threading.Event(), threading.Event()
        original_observe, original_flock = ledger.probe.observe, fcntl.flock
        lock_path = self.run / "operations/same-run-recovery.lock"
        def wait_for_contender(*args, **kwargs):
            if len(args) > 5 and args[4] == other_check and args[5] == "after":
                other_started.set()
                self.assertTrue(contender.wait(30), "Other recovery did not contend")
            return original_observe(*args, **kwargs)
        def observe_lock(fd, flags):
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                if flags == fcntl.LOCK_EX | fcntl.LOCK_NB and os.path.samestat(os.fstat(fd), os.stat(lock_path)):
                    contender.set()
                raise
        with patch.object(ledger.probe, "observe", side_effect=wait_for_contender), \
             patch.object(ledger.fcntl, "flock", side_effect=observe_lock), ThreadPoolExecutor(max_workers=2) as pool:
            other_request = pool.submit(ledger.recover, self.contract, other["operation"], "Other correction")
            self.assertTrue(other_started.wait(30), "Other recovery did not reserve the lock")
            requested = pool.submit(ledger.recover, self.contract, failed["blocker"], "A new correction")
            other_result, result = other_request.result(timeout=30), requested.result(timeout=30)
        self.assertEqual(2, other_result["recovery"])
        self.assertEqual("Another recovery observation is unresolved", result["reason"])
        self.assertEqual(other["operation"], result["blocker"])
        self.assertEqual(2, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))

    def test_newly_completed_join_does_not_hide_another_pending_blocker(self):
        failed, other, _, ledger = self.prepare_two_unavailable_dependencies()
        first = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("running", first["status"])
        operation = first["observation"]["operation"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = gates.journal.inspect(self.run / "operations", operation)
            if observed["status"] == "finished":
                break
            time.sleep(.02)
        self.assertEqual("finished", observed["status"])
        ready, released = threading.Event(), threading.Event()
        original_flock, delayed_thread = fcntl.flock, []
        lock_path = self.run / "operations/same-run-recovery.lock"
        def wait_before_lock(fd, flags):
            if (delayed_thread and threading.get_ident() == delayed_thread[0]
                    and flags == fcntl.LOCK_EX | fcntl.LOCK_NB
                    and os.path.samestat(os.fstat(fd), os.stat(lock_path))):
                ready.set()
                self.assertTrue(released.wait(30), "Other recoveries did not complete their lock operations")
            return original_flock(fd, flags)
        def delayed():
            delayed_thread.append(threading.get_ident())
            return ledger.recover(self.contract, failed["blocker"], "Concurrent correction")
        with patch.object(ledger.fcntl, "flock", side_effect=wait_before_lock), ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(delayed)
            try:
                self.assertTrue(ready.wait(30), "Concurrent recovery did not reach the lock")
                completed = ledger.recover(self.contract, failed["blocker"], "First correction")
                self.assertEqual(("blocked", 1), (completed["status"], completed["recovery"]))
                pending = ledger.recover(self.contract, other["operation"], "Other correction")
                self.assertEqual(("running", 2), (pending["status"], pending["recovery"]))
            finally:
                released.set()
            result = waiting.result(timeout=30)
        self.assertEqual("Another recovery observation is unresolved", result["reason"])
        self.assertEqual(other["operation"], result["blocker"])
        self.assertEqual(2, result["recovery_retries_used"])
        repeated = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("Another recovery observation is unresolved", repeated["reason"])
        self.assertEqual(other["operation"], repeated["blocker"])

    def test_available_recovery_does_not_hide_another_pending_blocker(self):
        marker = self.project / "dependency-restored"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(%r).exists() else 7)" % str(marker)
        failed, other, _, ledger = self.prepare_two_unavailable_dependencies(code)
        marker.touch()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            available = ledger.recover(self.contract, failed["blocker"], "First correction")
            if available["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual(("recorded", 1), (available["status"], available["recovery"]))
        pending = ledger.recover(self.contract, other["operation"], "Other correction")
        self.assertEqual(("running", 2), (pending["status"], pending["recovery"]))
        result = ledger.recover(self.contract, failed["blocker"], "First correction")
        self.assertEqual("Another recovery observation is unresolved", result["reason"])
        self.assertEqual(other["operation"], result["blocker"])
        self.assertEqual(2, result["recovery_retries_used"])

    def test_concurrent_distinct_blockers_share_run_wide_reservation(self):
        marker = self.project / "dependency-restored"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(%r).exists() else 7)" % str(marker)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        first = self.c["required_gates"]["api"][0]
        first["recovery_probe"] = {"argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        second = copy.deepcopy(first)
        second.update(id="gate.second", argv=[sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"])
        second.pop("command", None)
        self.c["required_gates"]["api"].append(second)
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"], failed)
        state = workflow.history(self.run / "api")[-1][1]
        probe = gates.load("recovery_probe")
        other_check = "gate.tests" if failed["check_id"] == "gate.second" else "gate.second"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            other = probe.observe(self.contract, "api", state, failed["phase_id"], other_check, "before")
            if other["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("unavailable", other["status"], other)
        self.assertNotEqual(failed["blocker"], other["operation"])
        marker.touch()
        ledger = gates.load("recovery_ledger")
        requests = [(failed["blocker"], "Restored first dependency"),
                    (other["operation"], "Restored second dependency")]
        results = self.race_recovery_requests(ledger, requests)
        winners = [(request, result) for request, result in zip(requests, results)
                   if result.get("status") in {"running", "uncertain"}]
        blocked = [result for result in results if result.get("status") == "blocked"]
        self.assertEqual(1, len(winners), results)
        self.assertEqual(1, len(blocked), results)
        winner, pending = winners[0]
        denied = blocked[0]
        self.assertIn(pending["status"], {"running", "uncertain"}, pending)
        self.assertEqual("Another recovery observation is unresolved", denied["reason"])
        self.assertEqual(pending["recovery_path"], denied["recovery_path"])
        self.assertEqual([pending["recovery_path"]], [str(path) for path in
            (self.run / "operations").glob("same-run-recovery-*-request.json")])
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-result.json")),
                         "A worker observation alone must not publish the recovery decision")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            pending = ledger.recover(self.contract, winner[0], winner[1])
            if pending["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", pending["status"], pending)
        self.assertEqual((1, 2), (pending["recovery_retries_used"], pending["recovery_retries_limit"]))

    def test_failed_corrections_consume_recovery_budget_without_repeating_probes(self):
        counter = self.project / "unavailable-count"
        code = ("import pathlib; p=pathlib.Path(" + repr(str(counter)) + "); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); raise SystemExit(7)")
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed("raise SystemExit(1)")
        failed = self.finish()
        ledger = gates.load("recovery_ledger")
        with patch.object(ledger.probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "autonomous_deadline", return_value=datetime.now(timezone.utc) - timedelta(seconds=1)):
            with self.assertRaisesRegex(ValueError, "Original autonomous deadline reached"):
                ledger.recover(self.contract, failed["blocker"], "Too late")
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))
        def finish(reason):
            until = time.monotonic() + 30
            while time.monotonic() < until:
                result = ledger.recover(self.contract, failed["blocker"], reason)
                if result["status"] not in {"running", "uncertain"}:
                    return result
                time.sleep(.02)
            self.fail("Recovery observation did not finish")
        first = finish("Restarted service")
        self.assertEqual("blocked", first["status"], first)
        self.assertEqual("unavailable", first["observation"]["status"])
        self.assertEqual(1, finish("Restarted service")["recovery"])
        second = finish("Replaced service credentials")
        self.assertEqual(("blocked", 2), (second["status"], second["recovery"]))
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            finish("A third correction")
        self.assertEqual("xxx", counter.read_text())

    def test_corrected_dependency_retries_gate_and_seals_recovery_history(self):
        marker = self.project / "gate-service-available"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 2,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.save("run.json", {"schema_version": 2, "run_id": self.c["run_id"], "workflow": self.c["workflow"],
                               "repos": self.c["repos"], "description": "Gate recovery fixture",
                               "started_at": datetime.now(timezone.utc).isoformat()})
        self.reviewed(code)
        (self.run / "operations").mkdir(exist_ok=True)
        deadline = gates.load("autonomous_schedule").binding(Path(self.contract), self.c, datetime.now(timezone.utc))
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        self.assertEqual((0, 2), (failed["technical_retries_used"], failed["technical_retries_limit"]))
        diagnosis = gates.load("status_diagnosis")
        diagnose = lambda: diagnosis.attach_budget({**failed, "repo": "api"}, self.contract, gates.workflow,
                                                    gates.journal, gates.runtime)["diagnosis"]
        diagnostic = diagnose()
        self.assertEqual("inspect-evidence", diagnostic["next_action"], diagnostic)
        self.assertIn("binding is unavailable", diagnostic["operation_binding_error"])
        self.assertEqual("scheduler-binding", diagnostic["deadline_source"])
        self.assertEqual(deadline.isoformat(), diagnostic["original_deadline_at"])
        self.assertEqual({"used": 0, "limit": 2, "remaining": 2}, diagnose()["budgets"]["recovery_retries"])
        ledger = gates.load("recovery_ledger")
        until = time.monotonic() + 30
        while time.monotonic() < until:
            unsuccessful = ledger.recover(self.contract, failed["blocker"], "Restarted gate service")
            if unsuccessful["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("blocked", unsuccessful["status"], unsuccessful)
        marker.touch()
        until = time.monotonic() + 30
        while time.monotonic() < until:
            recovery = ledger.recover(self.contract, failed["blocker"], "Restored gate service")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        diagnostic = diagnose()
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(deadline.isoformat(), diagnostic["original_deadline_at"])
        self.assertEqual({"used": 2, "limit": 2, "remaining": 0}, diagnose()["budgets"]["recovery_retries"])
        completed = self.finish()
        self.assertEqual("gates-passed", completed["status"], completed)
        self.assertEqual((0, 2), (completed["technical_retries_used"], completed["technical_retries_limit"]))
        state = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(recovery["recovery_path"], state["gate_retry"]["recovery_requests"][failed["phase_id"]])
        self.assertIn(recovery["result_path"], state["artifact_hashes"])
        self.assertIn(unsuccessful["result_path"], state["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        path = Path(unsuccessful["result_path"])
        path.write_text(path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")

    def test_concurrent_gate_resume_after_recovery_reuses_one_retry(self):
        marker, counter = (self.project / name for name in ("gate-dependency", "gate-executions"))
        probe = "import pathlib,sys; sys.exit(0 if pathlib.Path(%r).exists() else 7)" % str(marker)
        gate = ("import os,pathlib,sys,time; fd=os.open(%r,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600); "
                "os.write(fd,b'x'); os.close(fd); time.sleep(.2); "
                "sys.exit(0 if pathlib.Path(%r).exists() else 1)") % (str(counter), str(marker))
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", probe], "unavailable_exit_code": 7}
        self.reviewed(gate)
        failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        self.assertEqual("x", counter.read_text())
        marker.touch()
        ledger = gates.load("recovery_ledger")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            recovery = ledger.recover(self.contract, failed["blocker"], "Restored gate dependency")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: gates.advance(self.project, self.contract, "api"), range(4)))
        self.assertTrue(all(result["status"] in {"running", "uncertain", "gates-passed"} for result in results), results)
        completed = self.finish()
        self.assertEqual("gates-passed", completed["status"], completed)
        self.assertEqual("xx", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def exercise_pending_recovery_with_unconfirmed_failed_check(self, kind):
        marker = self.project / "pending-recovery-service"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        group = "pre_review_checks" if kind == "pre-review" else "required_gates"
        self.c[group]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        if kind == "pre-review":
            self.implemented(code)
            failed = self.finish_pre_review()
        else:
            self.reviewed(code)
            failed = self.finish()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        marker.touch()
        ledger = gates.load("recovery_ledger")
        original_observe = ledger.probe.observe
        def reserve_without_after(*args, **kwargs):
            if len(args) > 5 and args[5] == "after":
                return {"status": "running", "operation": "unstarted-test-probe"}
            return original_observe(*args, **kwargs)
        with patch.object(ledger.probe, "gates_module", return_value=gates), \
             patch.object(ledger.probe, "observe", side_effect=reserve_without_after):
            pending = ledger.recover(self.contract, failed["blocker"], "Restored service")
        self.assertEqual("running", pending["status"])
        request = Path(pending["recovery_path"])
        saved = request.read_bytes()
        operations = self.run / "operations"
        tasks = set(operations.glob("recovery-probe-*-recovery-probe-task.json"))
        original_inspect = gates.journal.inspect_current
        def lost_result(directory, identifier):
            if identifier == failed["phase_id"]:
                return {"status": "uncertain", "process": {"status": "exited"}}
            return original_inspect(directory, identifier)
        with patch.object(ledger.probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "inspect_current", side_effect=lost_result), \
             patch.object(ledger.probe, "observe", side_effect=AssertionError("Unexpected after-probe")):
            with self.assertRaisesRegex(ValueError, "requires a confirmed result"):
                ledger.recover(self.contract, failed["blocker"], "Restored service")
        self.assertEqual(saved, request.read_bytes())
        self.assertEqual(tasks, set(operations.glob("recovery-probe-*-recovery-probe-task.json")))
        self.assertFalse(list(operations.glob("same-run-recovery-*-result.json")))
        before, _, _, _ = ledger.observation(Path(self.contract), gates.workflow.contract(self.contract),
                                              failed["blocker"], "unavailable", workflow=gates.workflow,
                                              journal=gates.journal, runtime=gates.runtime)
        after_id = ledger.probe.identifier(before["state_sha256"], before["phase_id"], before["check_id"],
                                           "after", "Restored service")
        for observed in ({"status": "running"}, {"status": "running", "binding_status": "unverified"},
                         {"status": "uncertain", "process": {"status": "unconfirmed"}},
                         {"status": "uncertain", "process": {"status": "exited"}},
                         {"status": "uncertain", "binding_status": "unverified", "observation": {
                             "status": "uncertain", "process": {"status": "unconfirmed"}}}):
            def lost_result_with_live_probe(directory, identifier):
                return observed if identifier == after_id else lost_result(directory, identifier)
            with self.subTest(observed=observed), patch.object(ledger.probe, "gates_module", return_value=gates), \
                 patch.object(gates.journal, "inspect_current", side_effect=lost_result_with_live_probe), \
                 patch.object(ledger.probe, "observe", side_effect=AssertionError("Unexpected probe dispatch")):
                joined = ledger.recover(self.contract, failed["blocker"], "Restored service")
            self.assertEqual(("uncertain", pending["recovery"], after_id),
                             (joined["status"], joined["recovery"], joined["observation"]["operation"]))
            self.assertTrue(joined["reconciliation_required"])
            self.assertEqual(observed, {key: value for key, value in joined["observation"].items() if key != "operation"})
        # A busy operation lock alone cannot prove that its holder is this recovery worker.
        with (operations / (after_id + ".lock")).open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(ledger.probe, "gates_module", return_value=gates), \
                 patch.object(gates.journal, "inspect_current", side_effect=lost_result), \
                 patch.object(ledger.probe, "observe", side_effect=AssertionError("Unexpected probe dispatch")):
                ambiguous = ledger.recover(self.contract, failed["blocker"], "Restored service")
        self.assertEqual("uncertain", ambiguous["status"])
        self.assertTrue(ambiguous["reconciliation_required"])
        self.assertEqual("running", ambiguous["observation"]["status"])
        self.assertEqual(saved, request.read_bytes())
        self.assertEqual(tasks, set(operations.glob("recovery-probe-*-recovery-probe-task.json")))

    def test_pending_gate_recovery_does_not_run_after_failed_result_is_unconfirmed(self):
        self.exercise_pending_recovery_with_unconfirmed_failed_check("gates")

    def test_pending_pre_review_recovery_does_not_run_after_failed_result_is_unconfirmed(self):
        self.exercise_pending_recovery_with_unconfirmed_failed_check("pre-review")

    def test_recover_cli_continues_failed_pre_review(self):
        marker = self.project / "pre-review-service-available"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["pre_review_checks"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.implemented(code)
        failed = self.finish_pre_review()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        marker.touch()
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "recover",
                   "--contract", self.contract, "--blocker", failed["blocker"], "--reason", "Restored review service"]
        until = time.monotonic() + 30
        while time.monotonic() < until:
            output = subprocess.run(command, cwd=self.project, text=True, capture_output=True, check=True)
            recovery = json.loads(output.stdout)
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        ledger = gates.load("recovery_ledger")
        before_task, _, _, _ = ledger.observation(Path(self.contract), gates.workflow.contract(self.contract),
                                                  failed["blocker"], "unavailable", workflow=gates.workflow,
                                                  journal=gates.journal, runtime=gates.runtime)
        original_inspect = gates.journal.inspect_current
        def lost_failed_result(directory, identifier):
            if identifier == failed["phase_id"]:
                return {"status": "uncertain", "process": {"status": "exited"}}
            return original_inspect(directory, identifier)
        with patch.object(gates.journal, "inspect_current", side_effect=lost_failed_result):
            selected = (self.contract, gates.workflow.contract(self.contract), "api", before_task["state_sha256"],
                        failed["phase_id"])
            self.assertIsNotNone(ledger.successful(*selected, workflow=gates.workflow, journal=gates.journal,
                                                    runtime=gates.runtime, live=False))
            with self.assertRaisesRegex(ValueError, "requires a confirmed result"):
                ledger.successful(*selected, workflow=gates.workflow, journal=gates.journal, runtime=gates.runtime,
                                  live=True)
        completed = self.finish_pre_review()
        self.assertEqual("pre-review-passed", completed["status"], completed)
        state = workflow.history(self.run / "api")[-1][2]
        self.assertIn(recovery["result_path"], state["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.move("reviewed", review_path=self.review())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_bound_recovery_preserves_policy_and_rejoins_one_request(self):
        marker = self.project / "pre-review-service-available"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["pre_review_checks"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.implemented(code)
        digest = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, digest):
            failed = self.finish_pre_review()
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        ledger = gates.load("recovery_ledger")
        marker.touch()
        with patch.object(ledger.probe, "gates_module", return_value=gates):
            with self.assertRaisesRegex(ValueError, "requires a selected contract hash"):
                ledger.recover(self.contract, failed["blocker"], "Restored service", inherited_policy=policy)
            with patch.object(gates.workflow.state, "capture_open", side_effect=AssertionError("contract opened")):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    ledger.recover(self.contract, failed["blocker"], "Restored service",
                                   inherited_policy=((str(self.run), ("contract.json",)),),
                                   expected_contract_sha256=digest)
            with self.assertRaisesRegex(ValueError, "changed"):
                ledger.recover(self.contract, failed["blocker"], "Restored service",
                               inherited_policy=policy, expected_contract_sha256="0" * 64)
            self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))
            until = time.monotonic() + 30
            while time.monotonic() < until:
                recovery = ledger.recover(self.contract, failed["blocker"], "Restored service",
                                          inherited_policy=policy, expected_contract_sha256=digest)
                if recovery["status"] not in {"running", "uncertain"}:
                    break
                time.sleep(.02)
            self.assertEqual("recorded", recovery["status"], recovery)
            rejoined = ledger.recover(self.contract, failed["blocker"], "Repeated request",
                                      inherited_policy=policy, expected_contract_sha256=digest)
            different = ((str(self.repo.resolve()), ("private", "other-private")),)
            for binding in ({}, {"inherited_policy": different, "expected_contract_sha256": digest}):
                with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                    ledger.recover(self.contract, failed["blocker"], "Repeated request", **binding)
            operation = recovery["observation"]["operation"]
            value = gates.workflow.contract(self.contract)
            with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                ledger.observation(Path(self.contract), value, operation, "available", workflow=gates.workflow,
                                   journal=gates.journal, runtime=gates.runtime, verify_binding=True)
            with gates.runtime.state.controller_binding.scope(self.contract, different, digest):
                value = gates.workflow.contract(self.contract)
                with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                    ledger.observation(Path(self.contract), value, operation, "available", workflow=gates.workflow,
                                       journal=gates.journal, runtime=gates.runtime, verify_binding=True)
            with (self.run / "operations" / (operation + ".lock")).open("r") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                value = gates.workflow.contract(self.contract)
                with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                    ledger.observation(Path(self.contract), value, operation, "available", workflow=gates.workflow,
                                       journal=gates.journal, runtime=gates.runtime, verify_binding=True)
                with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                    with gates.runtime.state.controller_binding.scope(self.contract, different, digest):
                        value = gates.workflow.contract(self.contract)
                        ledger.observation(Path(self.contract), value, operation, "available", workflow=gates.workflow,
                                           journal=gates.journal, runtime=gates.runtime, verify_binding=True)
                task = json.loads((self.run / "operations" / (operation + "-recovery-probe-task.json")).read_text())
                with gates.runtime.state.controller_binding.scope(self.contract, different, digest):
                    observed = ledger.probe.observe(self.contract, task["repo"], task["state_path"], task["phase_id"],
                                                     task["check_id"], task["boundary"], task["reason"])
                self.assertEqual("running", observed["status"])
                self.assertIn("binding", observed["reason"])
                binding_path = self.run / "operations" / (operation + "-worker-binding.json")
                launch_path = self.run / "operations" / (operation + "-worker-request.json")
                old_binding, old_launch = binding_path.read_bytes(), launch_path.read_bytes()
                try:
                    with gates.runtime.state.controller_binding.scope(self.contract, different, digest):
                        current = gates.runtime.state.controller_binding.current()
                        replacement = gates.journal.worker_binding_record(operation, current)
                        binding_path.write_text(json.dumps(replacement, sort_keys=True, ensure_ascii=True) + "\n")
                        launch = json.loads(old_launch)
                        launch["worker_binding_sha256"] = gates.journal.worker_binding_record_hash(replacement)
                        launch_path.write_text(json.dumps(launch, sort_keys=True, ensure_ascii=True) + "\n")
                        value = gates.workflow.contract(self.contract)
                        with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                            ledger.observation(Path(self.contract), value, operation, "available", workflow=gates.workflow,
                                               journal=gates.journal, runtime=gates.runtime, verify_binding=True)
                finally:
                    binding_path.write_bytes(old_binding)
                    launch_path.write_bytes(old_launch)
        self.assertEqual(recovery["recovery_path"], rejoined["recovery_path"])
        self.assertEqual(1, len(list((self.run / "operations").glob("same-run-recovery-*-request.json"))))
        with gates.runtime.state.controller_binding.scope(self.contract, policy, digest):
            self.assertEqual("pre-review-passed", self.finish_pre_review()["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                             expected_sha256=digest)["status"])

    def test_static_gate_remains_blocked_until_independently_inspected(self):
        self.c["required_gates"]["api"] = [{"id": "gate.static", "kind": "static",
                                             "verification": "Inspect the deployed configuration"}]
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        result = self.finish()
        self.assertEqual("blocked", result["status"])
        self.assertEqual("blocked", result.get("phase_status"), result)
        self.assertEqual("unsupported", result["gate_results"]["gate.static"]["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_retry_evidence_allows_only_the_static_observation_for_the_same_state(self):
        self.c["required_gates"]["api"].append({"id": "gate.static", "kind": "static", "verification": "inspect"})
        digest = "a" * 64
        output = self.run / "gates/api" / ("auto-gates-" + digest + "-retry-1")
        static = self.run / "static-checks/api" / ("auto-static-gates-" + digest) / (workflow.state.digest("gate.static") + "-evidence.json")
        empirical = output / "gate.tests-record.json"
        check = lambda paths: workflow.retry_evidence_location(self.contract, self.c, "api", digest,
                                                                "required_gates", "gates", output, paths)
        self.assertTrue(check([str(empirical), str(static)]))
        self.assertFalse(check([str(static.parent.parent / ("auto-static-gates-" + "b" * 64) / static.name)]))
        self.assertFalse(check([str(static.parent / "unrelated-evidence.json")]))

    def test_changed_source_is_not_accepted(self):
        self.reviewed("print('ok')")
        self.source.write_text("unrecorded change\n")
        with self.assertRaises(ValueError):
            gates.advance(self.project, self.contract, "api")
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_source_change_while_waiting_for_repository_lock_prevents_gate_execution(self):
        marker = self.project / "gate-executed"
        self.reviewed("import pathlib; pathlib.Path(" + repr(str(marker)) + ").touch()")
        lock = gates.journal.repository_locks.paths([str(self.repo)], write=True)[0]["path"]
        gates.journal.repository_locks.directory(create=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = gates.advance(self.project, self.contract, "api")
        directory = self.run / "operations"
        deadline = time.monotonic() + 10
        while gates.journal.inspect(directory, started["phase_id"])["status"] != "running" and time.monotonic() < deadline:
            time.sleep(.02)
        self.source.write_text("changed while waiting\n")
        fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 15
        observation = {"status": "running"}
        while observation["status"] != "finished" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = gates.journal.inspect(directory, started["phase_id"])
        self.assertEqual("finished", observation["status"])
        self.assertIn("preflight failed", observation["result"]["error"])
        self.assertFalse(marker.exists())
        with self.assertRaises(ValueError):
            gates.advance(self.project, self.contract, "api")

    def test_running_gates_survive_worker_loss_and_are_not_repeated(self):
        marker, release, counter = (self.project / name for name in ("started", "release", "count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.reviewed(code)
        args = (self.project, self.contract, "api")
        started = gates.advance(*args)
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] == "running" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args)
        self.assertEqual("uncertain", outcome["status"])
        release.touch()
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = gates.advance(*args)
        self.assertEqual("gates-passed", outcome["status"])
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_recovered_gate_output_cannot_be_modified(self):
        marker, release = (self.project / name for name in ("started", "release"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)')")
        self.reviewed(code)
        args = (self.project, self.contract, "api")
        started = gates.advance(*args)
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        directory = self.run / "operations"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observation = gates.journal.inspect(directory, started["phase_id"])
            if observation.get("process", {}).get("status") == "exited":
                break
            time.sleep(.02)
        else:
            self.fail("Gate process group did not exit")
        stdout = directory / (started["phase_id"] + "-stdout")
        stdout.write_bytes(stdout.read_bytes() + b"tampered")
        with self.assertRaisesRegex(ValueError, "output changed"):
            gates.advance(*args)
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])


if __name__ == "__main__":
    unittest.main()

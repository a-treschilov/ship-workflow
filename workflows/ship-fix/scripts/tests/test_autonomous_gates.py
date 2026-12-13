"""Exercise the autonomous gate step against the real check and state helpers."""

import importlib.util
import copy
import fcntl
import json
import os
import signal
import subprocess
import sys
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

    def test_locked_consumer_preflight_rechecks_producer_before_execution(self):
        contract = Path(self.contract)
        previous_path = self.run / "api/state-1.json"
        identifier = "auto-preflight-" + "a" * 64
        argv = [sys.executable, "-c", "pass"]
        locks = [{"path": "/tmp/fake.lock", "mode": "exclusive"}]
        previous = {"status": "initialized", "scope_path": self.scope, "source_manifest": self.initial,
                    "scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}
        task = {"schema_version": 1, "id": identifier, "contract_path": str(contract), "cwd": str(self.project),
                "argv": argv, "locks": locks, "contract_sha256": "contract-hash", "state_path": str(previous_path),
                "state_sha256": "state-hash"}
        value = {"repos": ["api", "service"], "repo_paths": {"api": str(self.repo), "service": str(self.root)},
                 "repo_handoffs": [{"producer": "service", "consumer": "api"}]}
        def guarded_sha(path, _value):
            return "contract-hash" if Path(path) == contract else "state-hash"
        with patch.object(gates.runtime, "guard"), patch.object(gates.journal, "read", return_value=(task, "hash")), \
             patch.object(gates.workflow, "contract", return_value=value), \
             patch.object(gates.workflow, "guarded_sha", side_effect=guarded_sha), \
             patch.object(gates.workflow, "history", return_value=[(1, previous_path, previous)]), \
             patch.object(gates, "require_initial_scope"), \
             patch.object(gates, "parameters", return_value=(identifier, "preflight_checks", {"initialized"}, self.run, argv)), \
             patch.object(gates.workflow.repo_handoffs, "consumer_locks", return_value=locks), \
             patch.object(gates.workflow.repo_handoffs, "observe_producers", side_effect=ValueError("Producer changed")), \
             patch.object(gates.workflow, "fresh") as fresh:
            with self.assertRaisesRegex(ValueError, "Producer changed"):
                gates.preflight(str(contract), identifier, argv, str(self.project), None, locks)
        fresh.assert_not_called()

    def test_preflight_executes_declared_probe_before_ready(self):
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("passed", json.loads(Path(result["evidence_paths"][0]).read_text())["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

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
                                ({"id": "env.runtime"}, "ID overlaps"),
                                ({"evidence_paths": ["/invented"]}, "cannot predeclare evidence")]:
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
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "recover-preflight",
                   "--contract", self.contract, "--repo", "api", "--reason", "Repaired the environment"]
        completed = subprocess.run(command, cwd=self.project, check=True, capture_output=True, text=True)
        recovery = json.loads(completed.stdout)
        self.assertEqual("recorded", recovery["status"])
        rejoined = gates.record_preflight_recovery(self.project, self.contract, "api", "Repeated without a new attempt")
        self.assertEqual((recovery["recovery_path"], True), (rejoined["recovery_path"], rejoined["rejoined"]))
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
        altered["state_sha256"] = "0" * 64
        recovery_path.write_text(json.dumps(altered))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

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

    def test_failed_gate_is_preserved_and_does_not_advance(self):
        self.reviewed("import sys; sys.exit(1)")
        result = self.finish()
        self.assertEqual("blocked", result["status"])
        self.assertEqual("failed", result["phase_status"])
        failed_evidence = Path(result["evidence_paths"]["gate.tests"])
        self.assertEqual("failed", json.loads(failed_evidence.read_text())["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("blocked", gates.advance(self.project, self.contract, "api")["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("*-intent.json"))))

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

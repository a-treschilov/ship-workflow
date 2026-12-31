"""Exercise scheduler lifecycle scenarios and detached processes."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from autonomous_schedule_fixtures import author_script, gate_repair_script
from autonomous_gate_repair_fixtures import repair_script
from autonomous_schedule_fixtures import (
    AutonomousScheduleFixture, bootstrap, schedule, supervisor, workflow,
)


HERE = Path(__file__).resolve().parents[2] / "lib"


class AutonomousScheduleTests(AutonomousScheduleFixture, unittest.TestCase):
    def test_legacy_preflight_recovery_serializes_controller_start(self):
        operations = self.run / "operations"
        def recovery(project, contract, repo, reason, *, host_verifier, host_gate):
            control = os.open(operations / "supervisor-control.lock", os.O_RDWR | os.O_NOFOLLOW)
            request = os.open(operations / "supervisor-request.lock", os.O_RDWR | os.O_NOFOLLOW)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(request, fcntl.LOCK_UN)
                with host_gate():
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                host_verifier()
                (operations / "supervisor-status.json").write_text("{}")
                with self.assertRaisesRegex(ValueError, "controller selection"):
                    host_verifier()
                return {"status": "recorded"}
            finally:
                os.close(control)
                os.close(request)
        with patch.object(supervisor.schedule.gates, "record_preflight_recovery", side_effect=recovery):
            result = supervisor.legacy_preflight_recovery(self.project, self.contract, "api", "Correction")
        self.assertEqual("uncertain", result["status"])

    def test_legacy_recovery_does_not_recreate_missing_controller_locks(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        (operations / "supervisor-status.json").write_text("{}")
        result = supervisor.legacy_preflight_recovery(self.project, self.contract, "api", "Correction")
        self.assertEqual("uncertain", result["status"])
        self.assertFalse((operations / "supervisor-control.lock").exists())
        self.assertFalse((operations / "supervisor-request.lock").exists())

    def test_unbound_dependency_recovery_reports_its_actual_context(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        (operations / "supervisor-status.json").write_text("{}")
        result = supervisor.legacy_dependency_recovery(
            self.project, self.contract, "recovery-probe-" + "0" * 64, "Service restored")
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("Original controller selection is required before recovery", result["reason"])
        self.assertEqual("inspect-evidence", result["next_action"])

    def test_controller_start_does_not_replace_reconciliation_stop(self):
        directory = self.run / "operations"
        directory.mkdir(exist_ok=True)
        record = {"status": "uncertain", "reconciliation_required": True,
                  "authorization_path": str(self.run / "authorization.json"), "reason": "Publication outcome uncertain"}
        status_path = directory / "supervisor-status.json"
        status_path.write_text(json.dumps(record))
        controller_path = directory / "supervisor.lock"
        control_path = directory / "supervisor-control.lock"
        guard_path = directory / "supervisor-guard.lock"
        for path in (controller_path, control_path, guard_path):
            path.touch(mode=0o600)
        controller_info, control_info, guard_info = (path.stat() for path in (controller_path, control_path, guard_path))
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "control_device": control_info.st_dev, "control_inode": control_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("unexpected controller launch")):
            for expected in (None, record):
                result = supervisor.start(self.project, self.contract, "codex", str(self.executable), expected_status=expected)
                self.assertEqual(record, result)
        self.assertEqual(record, json.loads(status_path.read_text()))
        for command in ("status", "resume", "start"):
            argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                    command, "--contract", self.contract]
            if command == "start":
                argv.extend(["--host", "codex", "--executable", str(self.executable)])
            completed = subprocess.run(argv, cwd=self.project, capture_output=True, text=True)
            self.assertEqual(0, completed.returncode, completed.stderr)
            observed = json.loads(completed.stdout)
            self.assertEqual("uncertain", observed["status"], observed)
            self.assertTrue(observed["reconciliation_required"])
        self.assertEqual(record, json.loads(status_path.read_text()))

    def test_bound_scheduler_carries_policy_through_real_preflight_helpers(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "import os; assert 'SHIP_CONTROLLER_BINDING_FD' not in os.environ; print('ready')"],
            "verification": "runtime works without exposing the controller handoff"}]
        self.save("contract.json", self.c)
        self.move("initialized")
        private = self.repo / "private"
        private.mkdir()
        (private / "secret").write_text("excluded")
        policy = ((str(self.repo.resolve()), ("private",)),)
        selected = workflow.sha(self.contract)
        result, deadline = {"status": "running"}, time.monotonic() + 60
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step(inherited_policy=policy, expected_contract_sha256=selected)
            time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                              expected_sha256=selected)["status"])

    def test_bound_check_rejects_contract_replacement_before_after_capture(self):
        code = "from pathlib import Path; p=Path(%r); p.write_bytes(p.read_bytes()+b' ')" % self.contract
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", code], "verification": "fixture"}]
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        first = self.step(inherited_policy=policy, expected_contract_sha256=selected)
        self.assertEqual("running", first["status"], first)
        deadline = time.monotonic() + 60
        failures = []
        while time.monotonic() < deadline:
            failures = [path for path in (self.run / "operations").glob("auto-preflight-*-worker-stderr")
                        if "Runtime contract changed" in path.read_text(errors="replace")]
            if failures:
                break
            time.sleep(.05)
        self.assertEqual(1, len(failures), failures)
        self.assertNotEqual(selected, workflow.sha(self.contract))
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-result.json")))
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-preflight-*-process-end.json"))))
        self.assertFalse(list((self.run / "preflight").rglob("*-after.json")))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_bound_prerequisite_seals_handoff_records_in_ready_history(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "environment ready"}]
        self.c["prerequisites"] = [{"id": "prereq.exec", "repo": "api", "kind": "empirical",
            "verification": "fixture ready", "autonomous_check": True,
            "argv": [sys.executable, "-c", "print('fixture ready')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        result, deadline = {"status": "running"}, time.monotonic() + 60
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step(inherited_policy=policy, expected_contract_sha256=selected)
            if result.get("status") in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        ready = workflow.history(self.run / "api")[-1][2]
        markers = list((self.run / "operations").glob("auto-preflight-*-handoff-complete.json"))
        self.assertEqual(1, len(markers))
        self.assertEqual(workflow.sha(markers[0]), ready["artifact_hashes"][str(markers[0])])
        markers[0].write_bytes(markers[0].read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api", inherited_policy=policy, expected_sha256=selected)

    def test_bound_prerequisite_retry_preserves_prior_handoff_history(self):
        counter = self.project / "preflight-count"
        code = ("from pathlib import Path; import sys; p=Path(%r); "
                "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); sys.exit(1 if n == 1 else 0)" % str(counter))
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", code], "verification": "environment ready"}]
        self.c["prerequisites"] = [{"id": "prereq.exec", "repo": "api", "kind": "empirical",
            "verification": "fixture ready", "autonomous_check": True,
            "argv": [sys.executable, "-c", "print('fixture ready')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step(inherited_policy=policy, expected_contract_sha256=selected)
            if result.get("status") in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        self.assertEqual("2", counter.read_text())
        ready = workflow.history(self.run / "api")[-1][2]
        markers = list((self.run / "operations").glob("auto-preflight-*-handoff-complete.json"))
        self.assertEqual(2, len(markers))
        for marker in markers:
            self.assertEqual(workflow.sha(marker), ready["artifact_hashes"][str(marker)])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                              expected_sha256=selected)["status"])
        prior = next(marker for marker in markers if "-retry-" not in marker.name)
        prior.write_bytes(prior.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api", inherited_policy=policy, expected_sha256=selected)

    def test_scheduler_blocks_unverified_static_prerequisite(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "runtime works"}]
        self.c["prerequisites"] = [{"id": "prereq.static", "repo": "api", "kind": "static",
            "verification": "inspect configuration", "autonomous_check": True}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "prereq.static", "status": "unverified",
            "assertion": "Configuration is safe", "sites": ["source.txt"], "reason": "Source cannot establish this"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 60
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("blocked", result.get("status"), result)
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-gate-task.json")))
        self.assertFalse(list((self.run / "static-checks").rglob("*-evidence.json")))

    def test_static_prerequisite_dispatches_with_only_empirical_preflight_checks(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "runtime works"}]
        self.c["prerequisites"] = [{"id": "prereq.static", "repo": "api", "kind": "static",
            "verification": "inspect source", "autonomous_check": True}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "prereq.static", "status": "passed",
            "assertion": "The source contains the prerequisite", "sites": ["source.txt"], "reason": "Inspected source"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        event = workflow.history(self.run / "api")[-1][2]
        report = json.loads(Path(event["preflight_path"]).read_text())
        record = json.loads(Path(report["prerequisite_evidence_paths"]["prereq.static"]).read_text())
        self.assertEqual(("static", "checker", "passed"), (record["kind"], record["producer"], record["status"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_scheduler_observes_scenario_before_entering_preflight(self):
        self.c["acceptance"]["mode"] = "scenario-probe"
        self.c["acceptance"]["scenario_probes"] = {"api": {
            "argv": [sys.executable, "-c", "import sys; print('original symptom'); sys.exit(2)"],
            "failure": {"exit_code": 2, "stream": "stdout", "contains": "original symptom"}}}
        self.c["preflight_checks"]["api"] = [{"id": "env.runtime", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('environment ready')"], "verification": "environment ready"}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.step()
        self.assertEqual(("running", "scenario-before"), (result["status"], result["stage"]))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        limit = time.monotonic() + 35
        while result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = self.step()
        self.assertEqual("ready", result.get("status"), result)
        ready = workflow.history(self.run / "api")[-1][2]
        selection = self.run / "scenario-observations/initial-selection.json"
        self.assertEqual(workflow.sha(selection), ready["artifact_hashes"][str(selection)])
        workflow.validate_history(self.contract, "api")
        resumed = self.step()
        self.assertEqual(("blocked", "ready"), (resumed["status"], resumed["stage"]))
        self.assertIn("operation-bound implementation policy", resumed["reason"])

    def test_bound_scenario_observation_retains_controller_policy(self):
        self.c["acceptance"]["mode"] = "scenario-probe"
        self.c["acceptance"]["scenario_probes"] = {"api": {
            "argv": [sys.executable, "-c", "import os,sys; assert 'SHIP_CONTROLLER_BINDING_FD' not in os.environ; print('symptom'); sys.exit(2)"],
            "failure": {"exit_code": 2, "stream": "stdout", "contains": "symptom"}}}
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "environment ready"}]
        self.save("contract.json", self.c)
        self.move("initialized")
        policy = ((str(self.repo.resolve()), ("private",)),)
        selected = workflow.sha(self.contract)
        result, deadline = {"status": "running"}, time.monotonic() + 60
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step(inherited_policy=policy, expected_contract_sha256=selected)
            if result.get("status") in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                              expected_sha256=selected)["status"])
        markers = list((self.run / "operations").glob("auto-scenario-*-handoff-complete.json"))
        self.assertEqual(1, len(markers))
        stricter = ((str(self.repo.resolve()), ("private", "other-private")),)
        with schedule.runtime.state.controller_binding.scope(self.contract, stricter, selected):
            value = workflow.contract(self.contract, inherited_policy=stricter, expected_sha256=selected)
            self.assertTrue(workflow._load_internal("autonomous_scenario_operation").validate_contract_selection(value))
        failure = markers[0].with_name(markers[0].name.replace("-handoff-complete.json", "-handoff-failure.json"))
        failure.write_text("{}")
        value = workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected)
        with self.assertRaises(ValueError):
            workflow._load_internal("autonomous_scenario_operation").validate_contract_selection(value)
        failure.unlink()
        markers[0].write_bytes(markers[0].read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api", inherited_policy=policy, expected_sha256=selected)

    def test_scheduler_seals_independent_static_and_empirical_preflight(self):
        marker = self.root / "static-command-must-not-run"
        prereq_marker = self.root / "static-prerequisite-must-not-run"
        store = self.root / "static-preflight-store"
        store.mkdir()
        store_input = store / "config.txt"
        store_input.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["preflight_checks"]["api"][0]["input_paths"] = [str(store_input)]
        self.c["preflight_checks"]["api"][0]["external_input_stores"] = {str(store_input): "data"}
        self.c["preflight_checks"]["api"][0]["argv"] = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
        self.c["preflight_checks"]["api"].append({"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('environment ready')"], "verification": "runtime works"})
        self.c["prerequisites"] = [
            {"id": "prereq.static", "repo": "api", "kind": "static", "verification": "inspect configuration",
             "autonomous_check": True, "argv": [sys.executable, "-c", f"open({str(prereq_marker)!r}, 'w').write('ran')"],
             "input_paths": [str(store_input)], "external_input_stores": {str(store_input): "data"}},
            {"id": "prereq.exec", "repo": "api", "kind": "empirical", "verification": "fixture is available",
             "autonomous_check": True, "argv": [sys.executable, "-c", "print('fixture ready')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "env.runtime", "status": "passed",
            "assertion": "The source and input have the expected fixtures", "sites": ["source.txt", str(store_input)],
            "reason": "Inspected source and STORE input"}, {"id": "prereq.static", "status": "passed",
            "assertion": "The configuration is present", "sites": [str(store_input)], "reason": "Inspected the input"}]}))
        result = {"status": "running"}
        limit = time.monotonic() + 60
        while result.get("status") == "running" and time.monotonic() < limit:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        self.assertFalse(marker.exists())
        self.assertFalse(prereq_marker.exists())
        events = workflow.history(self.run / "api")
        ready = events[-1][2]
        report = json.loads(Path(ready["preflight_path"]).read_text())
        records = [json.loads(Path(path).read_text()) for path in report["evidence_paths"]]
        self.assertEqual({("env.runtime", "checker", "static"), ("env.exec", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        prerequisites = {name: json.loads(Path(path).read_text()) for name, path in report["prerequisite_evidence_paths"].items()}
        self.assertEqual({"prereq.static", "prereq.exec"}, set(prerequisites))
        self.assertEqual(("checker", "static"), (prerequisites["prereq.static"]["producer"], prerequisites["prereq.static"]["kind"]))
        self.assertEqual(("orchestrator", "empirical"), (prerequisites["prereq.exec"]["producer"], prerequisites["prereq.exec"]["kind"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = Path(prerequisites["prereq.static"]["static_check_inspection_path"])
        original = inspection.read_bytes()
        inspection.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "independent of static preflight"):
            workflow.require_independent_author(self.contract, workflow.contract(self.contract), "reviewer-id")

    def test_scheduler_waits_for_final_scenario_before_independent_checker(self):
        value = {"repos": ["api"], "workflow": "fix", "acceptance": {"mode": "scenario-probe",
                 "scenario_probes": {"api": {}}}, "telemetry_policy": {"agent_checker_required": True}}
        events = [(1, self.run / "api/state-1.json", {"status": "gates-passed"})]
        probe = Mock(side_effect=[{"status": "running", "stage": "scenario-after"}, None])
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "gates-passed"}), \
             patch.object(schedule.workflow, "history", return_value=events), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule, "load", return_value=SimpleNamespace(advance_final=probe)), \
             patch.object(schedule.assessment, "advance", return_value={"status": "running", "phase_id": "checker"}) as checker:
            first = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
            self.assertEqual("scenario-after", first["stage"])
            checker.assert_not_called()
            second = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
            self.assertEqual("checker", second["phase_id"])
            checker.assert_called_once()

    def test_scheduler_seals_static_and_empirical_gates(self):
        marker = self.root / "static-gate-must-not-run"
        store = self.root / "gate-store"
        store.mkdir()
        input_path = store / "config.txt"
        input_path.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["required_gates"]["api"].append({"id": "gate.static", "kind": "static", "verification": "inspect",
            "argv": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"],
            "input_paths": [str(input_path)], "external_input_stores": {str(input_path): "data"}})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The source and configuration meet the gate", "sites": ["source.txt", str(input_path)],
            "reason": "Inspected the source and STORE input"}]}))
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("status"), result)
        self.assertFalse(marker.exists())
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["gate_evidence_paths"]]
        self.assertEqual({("gate.static", "checker", "static"), ("gate.tests", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertFalse(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        input_path.write_text("changed\n")
        self.assertTrue(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_static_gate_binds_the_reviewed_deliverable(self):
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-c", "print('checked')"]
        self.c["required_gates"]["api"] = [{"id": "gate.static", "kind": "static", "verification": "inspect"}]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("pre-review-passed", result.get("status"), result)
        body = json.loads(Path(self.review()).read_text())
        delivered = workflow.history(self.run / "api")[-1][2]["deliverable_manifest_path"]
        body["deliverable_binding"] = {"path": delivered, "sha256": workflow.sha(delivered)}
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        reviewed = workflow.history(self.run / "api")[-1][2]
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The source has the expected structure", "sites": ["source.txt"], "reason": "Inspected source"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("status"), result)
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["gate_evidence_paths"]]
        for record in records:
            self.assertEqual(reviewed["deliverable_manifest_path"], record["deliverable_binding"]["path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_empirical_gate_cannot_invalidate_static_gate_and_pass(self):
        store = self.root / "changing-gate-store"
        store.mkdir()
        input_path = store / "config.txt"
        input_path.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-c",
            f"from pathlib import Path; Path({str(input_path)!r}).write_text('changed')"]
        self.c["required_gates"]["api"].append({"id": "gate.static", "kind": "static", "verification": "inspect",
            "input_paths": [str(input_path)], "external_input_stores": {str(input_path): "data"}})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The configuration is present", "sites": [str(input_path)], "reason": "Inspected input"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("blocked", result.get("status"), result)
        self.assertEqual("blocked", result.get("phase_status"), result)
        self.assertEqual("unverified", result["gate_results"]["gate.static"]["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_scheduler_seals_static_and_empirical_pre_review(self):
        marker = self.root / "static-pre-review-must-not-run"
        store = self.root / "pre-review-store"
        store.mkdir()
        store_input = store / "settings.txt"
        store_input.write_text("settings\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        static = self.c["pre_review_checks"]["api"][0]
        static.update(kind="static", argv=[sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"])
        static.pop("command", None)
        static["input_paths"] = [str(store_input)]
        static["external_input_stores"] = {str(store_input): "data"}
        self.c["pre_review_checks"]["api"].append({"id": "early.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('checked')"], "verification": "run check"})
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.response.write_text(json.dumps({"checks": [{"id": "early.tests", "status": "passed",
            "assertion": "The corrected source has the expected structure", "sites": ["source.txt", str(store_input)],
            "reason": "Inspected source and STORE input"}]}))
        result = {"status": "running"}
        deadline = time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("pre-review-passed", result.get("status"), result)
        self.assertFalse(marker.exists())
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["pre_review_evidence_paths"]]
        self.assertEqual({("early.tests", "checker", "static"), ("early.exec", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        for record in records:
            self.assertEqual(event["deliverable_manifest_path"], record["deliverable_binding"]["path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = Path(next(item for item in records if item["kind"] == "static")["static_check_inspection_path"])
        original = inspection.read_bytes()
        inspection.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "independent of static"):
            workflow.require_independent_author(self.contract, workflow.contract(self.contract), "reviewer-id")
        self.assertFalse(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        store_input.write_text("changed settings\n")
        self.assertTrue(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_auto_completes_with_legacy_shell_gate(self):
        source = HERE.parents[2]
        shutil.rmtree(self.project / ".agents")
        shutil.rmtree(self.project / ".codex")
        (self.project / ".agents").mkdir()
        installed = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                   cwd=self.project, env={**os.environ, "SHIP_SRC": str(source)},
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertFalse((self.project / ".agents/workflows/ship-fix").is_symlink())
        self.legacy_shell_gate = True
        self.autonomous_prerequisite = True
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_installed_auto_certifies_original_scenario_with_static_checks_and_prerequisites(self):
        self.scenario_probe = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_blocks_scenario_launch_error_without_claiming_reproduction(self):
        self.scenario_probe = True
        self.scenario_unavailable = "launch"
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_blocks_unavailable_scenario_environment(self):
        self.scenario_probe = True
        self.scenario_unavailable = "environment"
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_recovers_interrupted_scenario_without_reexecution(self):
        self.scenario_probe = True
        self.scenario_interruption = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_recovers_scenario_dependency_on_same_run(self):
        self.scenario_probe = True
        self.scenario_dependency_recovery = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_recovers_final_scenario_dependency_on_same_run(self):
        self.scenario_probe = True
        self.scenario_dependency_recovery = True
        self.scenario_dependency_final = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_controller_repairs_failed_pre_review_with_static_check_and_deliverable(self):
        self.exercise_static_gate_repair(static=True)

    def test_auto_recovers_unavailable_gate_and_completes_same_run(self):
        self.gate_dependency_recovery = True
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_auto_does_not_repeat_unconfirmed_gate_after_worker_loss(self):
        self.gate_dependency_recovery = True
        self.gate_worker_loss = True
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()

    def exercise_auto_completes_verified_fix_after_revising_invalid_proposal(self, adopt=False, reconcile=False):
        if getattr(self, "gate_dependency_recovery", False):
            installed = self.project / ".agents/workflows/ship-fix"
            installed.unlink()
            shutil.copytree(HERE.parent, installed)
        original = "Fix the original observable behavior"
        run = self.project / "plans/.fix-runs/from-automatic-input"
        shared_input = self.project / "shared-input.txt"
        shared_input.write_text("original dependency\n")
        command = [sys.executable, "-I", "-B", "-c", getattr(self, "automatic_check_code", "print('check passed')")]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "argv": command,
                                    "verification": "command passes"}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "automatic-verified-fix"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        proposal["contract"]["required_gates"]["api"][0]["input_paths"] = [str(shared_input)]
        if getattr(self, "gate_dependency_recovery", False):
            gate_marker, gate_counter = self.project / "gate-dependency-restored", self.project / "gate-execution-count"
            gate_release = self.project / "gate-release"
            recovery_counter = self.project / "recovery-probe-count"
            self.addCleanup(gate_release.touch)
            probe = ("import os,pathlib,sys\n"
                     "if not pathlib.Path(%r).exists(): sys.exit(7)\n"
                     "fd=os.open(%r,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)\n"
                     "os.write(fd,b'x'); os.close(fd)\n"
                     "sys.exit(0)") % (str(gate_marker), str(recovery_counter))
            gate_code = ("import os,pathlib,sys,time\nfd=os.open(%r,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)\n"
                         "os.write(fd,b'x'); os.close(fd)\n"
                         "while not pathlib.Path(%r).exists(): time.sleep(.05)\n"
                         "sys.exit(0 if pathlib.Path(%r).exists() else 1)") % (
                             str(gate_counter), str(gate_release), str(gate_marker))
            gate = proposal["contract"]["required_gates"]["api"][0]
            gate["argv"] = [sys.executable, "-I", "-B", "-c", gate_code]
            gate["recovery_probe"] = {"argv": [sys.executable, "-I", "-B", "-c", probe], "unavailable_exit_code": 7}
        if getattr(self, "legacy_shell_gate", False):
            gate = proposal["contract"]["required_gates"]["api"][0]
            del gate["argv"]
            gate["command"] = "printf 'shell gate\\n' | cat"
        if getattr(self, "autonomous_prerequisite", False):
            proposal["contract"]["prerequisites"] = [{"id": "prereq.ready", "repo": "api",
                "kind": "empirical", "verification": "required environment is available",
                "autonomous_check": True, "argv": [sys.executable, "-c", "print('ready')"]}]
        if getattr(self, "scenario_probe", False):
            proposal["contract"]["criteria"][0]["kind"] = "empirical"
            probe = ("from pathlib import Path; import sys; before=Path('source.txt').read_text().startswith('before'); "
                     "print('original symptom' if before else 'corrected behavior'); sys.exit(2 if before else 0)")
            if getattr(self, "scenario_interruption", False):
                started_marker, release_marker = self.project / "scenario-started", self.project / "scenario-release"
                self.addCleanup(release_marker.touch)
                probe = ("from pathlib import Path\nimport sys,time\n"
                    "before=Path('source.txt').read_text().startswith('before')\n"
                    "if before:\n Path(" + repr(str(started_marker)) + ").touch()\n"
                    " while not Path(" + repr(str(release_marker)) + ").exists(): time.sleep(.05)\n"
                    "print('original symptom' if before else 'corrected behavior')\n"
                    "sys.exit(2 if before else 0)\n")
            proposal["contract"]["acceptance"].update(mode="scenario-probe", scenario_probes={"api": {
                "argv": [sys.executable, "-c", probe], "failure": {"exit_code": 2, "stream": "stdout",
                "contains": "original symptom"}, "success": {"stream": "stdout", "contains": "corrected behavior"},
                "input_paths": [str(shared_input)]}})
            if getattr(self, "scenario_dependency_recovery", False):
                scenario_marker = self.project / "scenario-dependency-restored"
                scenario = proposal["contract"]["acceptance"]["scenario_probes"]["api"]
                scenario["argv"] = [sys.executable, "-c", "from pathlib import Path; import sys; "
                    "ready=Path(%r).exists(); before=Path('source.txt').read_text().startswith('before'); "
                    "ok=ready or (before and %r); "
                    "print(('original symptom' if before else 'corrected behavior') if ok else 'unavailable'); "
                    "sys.exit((2 if before else 0) if ok else 3)" %
                    (str(scenario_marker), bool(getattr(self, "scenario_dependency_final", False)))]
                scenario["recovery_probe"] = {"argv": [sys.executable, "-c", "from pathlib import Path; import sys; "
                    "sys.exit(0 if Path(%r).exists() else 7)" % str(scenario_marker)], "unavailable_exit_code": 7}
            if getattr(self, "scenario_unavailable", None) == "launch":
                proposal["contract"]["acceptance"]["scenario_probes"]["api"]["argv"] = [str(self.project / "missing-probe")]
            elif getattr(self, "scenario_unavailable", None) == "environment":
                proposal["contract"]["acceptance"]["scenario_probes"]["api"]["argv"] = [sys.executable, "-c",
                    "import sys; print('fixture unavailable'); sys.exit(3)"]
            for group, identifier in (("preflight_checks", "env.static"), ("pre_review_checks", "early.static"),
                                      ("required_gates", "gate.static")):
                proposal["contract"][group]["api"].append({"id": identifier, "kind": "static", "verification": "inspect source"})
            proposal["contract"]["prerequisites"].append({"id": "prereq.static", "repo": "api", "kind": "static",
                "verification": "inspect source", "autonomous_check": True})
        proposal["contract"]["deliverables"] = {"api": [{"id": "result", "path": str(self.source.resolve()),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        invalid = json.loads(json.dumps(proposal))
        del invalid["contract"]["criteria"][0]["environment"]
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        if adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            body["coverage"]["read"].append("new-file.txt")
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
                    + repr(json.dumps(invalid)) + '\n'
                    '    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    import hashlib\n    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                    '    manifest=state["deliverable_manifest_path"]\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        if getattr(self, "scenario_probe", False):
            static_dispatch = ('elif prompt.startswith("Bound static inspection inputs"):\n'
                '    ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]\n'
                '    answer=json.dumps({"checks":[{"id":c["id"],"status":"passed",'
                '"assertion":"captured source inspected","sites":["source.txt"],"reason":"inspected source"}'
                ' for c in ctx["checks"]]})\n    role="inspector-"+ctx["stage"]\n')
            dispatch = dispatch.replace('elif prompt.startswith("Bound assessment inputs"):\n',
                                        static_dispatch + 'elif prompt.startswith("Bound assessment inputs"):\n')
            dispatch = dispatch.replace('    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n',
                '    ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]\n'
                '    evidence=ctx["SCENARIO_EVIDENCE_PATHS"]["fix.ac-1"]\n'
                '    answer=json.dumps({"requirements_match":True,"criteria":[{"criterion_id":"fix.ac-1",'
                '"implementation":"met","verification":"verified","reason":"scenario passed",'
                '"evidence_paths":[evidence]}]})\n    role="checker-id"\n')
        writer = author_script()
        if getattr(self, "overwrite_protected", False):
            marker = self.root / "protected-author-executions"
            injection = ('execution_marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'execution_count=int(execution_marker.read_text()) if execution_marker.exists() else 0\n'
                         'execution_marker.write_text(str(execution_count+1))\n'
                         '(pathlib.Path(task["repo_path"]) / "generated.log").write_text("overwritten\\n")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n', injection + 'call("begin-edit", "source.txt")\n', 1)
        if adopt:
            injection = ('(pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'try:\n call("scope-check")\n'
                         'except subprocess.CalledProcessError:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        if reconcile == "mixed":
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'attempt_count=int(marker.read_text())+1 if marker.exists() else 1\n'
                         'marker.write_text(str(attempt_count))\n'
                         'if attempt_count==1:\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n'
                         'if attempt_count==2:\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if attempt_count>=3: call("scope-check")\n')
        elif reconcile in {"technical", "interrupted"}:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            answer = ('json.dumps({"status":"interrupted","reason":"fixture interruption"})'
                      if reconcile == "interrupted" else '"not json"')
            injection = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":' + answer + '}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        elif reconcile:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('first_attempt = not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         'if first_attempt:\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         + (' (pathlib.Path(task["repo_path"]) / "new-file.txt").unlink()\n' if reconcile == "deleted" else
                            ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n') +
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if not first_attempt: call("scope-check")\n')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        if getattr(self, "gate_dependency_recovery", False):
            protected = self.repo / "recovery-fixture-secret" / "secret.txt"
            protected.parent.mkdir(exist_ok=True)
            protected.write_text("protected fixture\n")
            policy["inherited_read_policy"] = {"repo_paths": {"api": str(self.repo)},
                                                "read_excludes": {"api": ["recovery-fixture-secret"]}}
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run the approved scope autonomously",
                "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps(policy),
                "--host", "codex", "--executable", str(self.executable)]
        started = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, started.returncode, started.stderr)
        self.assertEqual("running", json.loads(started.stdout)["status"])
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        if getattr(self, "gate_dependency_recovery", False) and getattr(self, "gate_worker_loss", False):
            limit = time.monotonic() + 180
            while time.monotonic() < limit and (not gate_counter.exists() or not gate_counter.read_bytes()):
                time.sleep(.1)
            self.assertTrue(gate_counter.exists(), "Gate did not start")
            process_files = list((run / "operations").glob("auto-gates-*-process.json"))
            self.assertEqual(1, len(process_files))
            group = json.loads(process_files[0].read_text())["group"]
            parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(group)], capture_output=True, text=True, check=True)
            worker_pid = int(parent.stdout.strip())
            worker = subprocess.run(["ps", "-o", "command=", "-p", str(worker_pid)], capture_output=True, text=True, check=True)
            self.assertIn("operation_journal.py", worker.stdout)
            self.assertEqual("stopping", supervisor.stop(contract)["status"])
            os.kill(worker_pid, signal.SIGKILL)
            limit = time.monotonic() + 60
            while time.monotonic() < limit:
                stopped = supervisor.status(contract)
                if stopped.get("status") == "uncertain" and stopped.get("recorded_status") == "stopped":
                    break
                time.sleep(.05)
            self.assertEqual(("uncertain", "observe"), (stopped.get("status"), stopped.get("next_action")), stopped)
            bootstrap_directory = Path(json.loads(started.stdout)["bootstrap_dir"])
            stdout = (bootstrap_directory / "bootstrap-1-stdout").read_bytes()
            process_end = json.loads((bootstrap_directory / "bootstrap-1-process-end.json").read_text())
            self.assertEqual(process_end["stdout_sha256"], hashlib.sha256(stdout).hexdigest())
            start_response = json.loads(stdout.splitlines()[-1])
            operation = process_files[0].name.removesuffix("-process.json")
            intent = run / "operations" / (operation + "-intent.json")
            original_intent = intent.read_bytes()
            config = run / "operations/supervisor-config.json"
            original_config = config.read_bytes()
            resume = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                "resume", "--contract", contract, "--contract-sha256", workflow.sha(contract),
                "--controller-config-sha256", start_response["controller_config_sha256"],
                "--repositories", args[args.index("--repositories") + 1], "--read-policy", args[args.index("--read-policy") + 1]],
                cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, resume.returncode, resume.stderr)
            # A bound resume may start the controller solely to reobserve the original
            # operation. A lost worker must still settle as uncertain, without a retry.
            self.assertIn(json.loads(resume.stdout)["status"], {"running", "uncertain"}, resume.stdout)
            limit = time.monotonic() + 60
            while time.monotonic() < limit:
                observed = supervisor.status(contract)
                if observed.get("status") == "uncertain":
                    break
                time.sleep(.05)
            self.assertEqual("uncertain", observed.get("status"), observed)
            self.assertEqual("observe", observed.get("next_action"), observed)
            self.assertEqual(original_intent, intent.read_bytes())
            self.assertEqual(original_config, config.read_bytes())
            self.assertFalse((run / "operations" / (operation + "-result.json")).exists())
            self.assertFalse((run / "operations" / (operation + "-process-end.json")).exists())
            self.assertEqual("x", gate_counter.read_text())
            self.assertEqual(1, len(list((run / "operations").glob("auto-gates-*-intent.json"))))
            self.assertFalse(list((run / "operations").glob("same-run-recovery-*-request.json")))
            gate_release.touch()
            # The detached process guard publishes the group exit after the
            # killed worker is gone. Wait for it before deleting the fixture.
            process_end = process_files[0].with_name(process_files[0].name.replace("-process.json", "-process-end.json"))
            limit = time.monotonic() + 60
            while time.monotonic() < limit and not process_end.exists():
                time.sleep(.05)
            self.assertTrue(process_end.exists(), "Gate process group did not exit")
            return
        elif getattr(self, "gate_dependency_recovery", False):
            limit = time.monotonic() + 180
            while time.monotonic() < limit and (not gate_counter.exists() or not gate_counter.read_bytes()):
                time.sleep(.1)
            self.assertTrue(gate_counter.exists(), "Gate did not start")
            gate_release.touch()
        if getattr(self, "scenario_interruption", False):
            limit = time.monotonic() + 180
            while time.monotonic() < limit and not started_marker.exists():
                time.sleep(.1)
            self.assertTrue(started_marker.exists(), "Scenario probe did not start")
            process_files = list((run / "operations").glob("auto-scenario-*-process.json"))
            self.assertEqual(1, len(process_files))
            group = json.loads(process_files[0].read_text())["group"]
            parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(group)], capture_output=True, text=True, check=True)
            worker_pid = int(parent.stdout.strip())
            command = subprocess.run(["ps", "-o", "command=", "-p", str(worker_pid)], capture_output=True, text=True, check=True)
            self.assertIn(str(self.project / ".agents/workflows/ship-fix/lib/operation_journal.py"), command.stdout)
            os.kill(worker_pid, signal.SIGKILL)
            release_marker.touch()
        deadline = time.monotonic() + (1200 if getattr(self, "scenario_probe", False) else 480)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if (outcome["status"] in {"blocked", "completed"} or
                    (outcome["status"] == "uncertain" and outcome.get("recorded_status") == "blocked")):
                break
            time.sleep(.5 if getattr(self, "scenario_probe", False) else .05)
        if getattr(self, "scenario_dependency_recovery", False):
            recorded = outcome["last_result"] if outcome.get("recorded_status") == "blocked" else outcome
            self.assertEqual("Declared scenario dependency is unavailable", recorded.get("reason"), outcome)
            bootstrap_directory = Path(json.loads(started.stdout)["bootstrap_dir"])
            stdout = (bootstrap_directory / "bootstrap-1-stdout").read_bytes()
            process_end = json.loads((bootstrap_directory / "bootstrap-1-process-end.json").read_text())
            self.assertEqual(process_end["stdout_sha256"], hashlib.sha256(stdout).hexdigest())
            config_sha = json.loads(stdout.splitlines()[-1])["controller_config_sha256"]
            binding = ["--contract", contract, "--contract-sha256", workflow.sha(contract),
                       "--controller-config-sha256", config_sha,
                       "--repositories", args[args.index("--repositories") + 1],
                       "--read-policy", args[args.index("--read-policy") + 1]]
            runner = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py"]
            def control(command, *extra):
                result = subprocess.run([*runner, command, *binding, *extra], cwd=self.project,
                                        capture_output=True, text=True, timeout=90)
                self.assertEqual(0, result.returncode, result.stderr)
                return json.loads(result.stdout)
            status = control("status")
            expected_stage = "scenario-after" if getattr(self, "scenario_dependency_final", False) else "scenario-before"
            self.assertEqual(("blocked", expected_stage, "recover"),
                             (status["status"], status["diagnosis"]["stage"], status["diagnosis"]["next_action"]), status)
            original_config = (run / "operations/supervisor-config.json").read_bytes()
            original_scheduler = (run / "operations/scheduler-start.json").read_bytes()
            original_history = {str(path): path.read_bytes() for _, path, _ in workflow.history(run / "api")}
            original_task = run / "operations" / (recorded["phase_id"] + "-scenario-task.json")
            original_task_bytes = original_task.read_bytes()
            wrong_binding = list(binding)
            wrong_binding[wrong_binding.index(config_sha)] = "0" * 64
            rejected = subprocess.run([*runner, "recover", *wrong_binding, "--blocker", recorded["blocker"],
                                       "--reason", "Restored scenario dependency"], cwd=self.project,
                                      capture_output=True, text=True, timeout=90)
            if rejected.returncode == 0:
                self.assertNotEqual("recorded", json.loads(rejected.stdout).get("status"), rejected.stdout)
            self.assertFalse(list((run / "operations").glob("same-run-recovery-*-request.json")))
            scenario_marker.touch()
            blocker = recorded["blocker"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                recoveries = list(pool.map(lambda _: control("recover", "--blocker", blocker,
                                                            "--reason", "Restored scenario dependency"), range(2)))
            for recovery in recoveries:
                self.assertEqual(1, recovery.get("recovery"), recovery)
            limit = time.monotonic() + 180
            while time.monotonic() < limit:
                status = control("status")
                if status["diagnosis"]["next_action"] == "resume":
                    break
                control("recover", "--blocker", blocker, "--reason", "Restored scenario dependency")
                time.sleep(.1)
            self.assertEqual("resume", status["diagnosis"]["next_action"], {"status": status, "recoveries": recoveries})
            self.assertEqual(1, len(list((run / "operations").glob("same-run-recovery-*-request.json"))))
            resumed = control("resume")
            self.assertEqual("running", resumed["status"], resumed)
            while time.monotonic() < deadline:
                outcome = supervisor.status(contract)
                if outcome["status"] in {"blocked", "completed"}:
                    break
                time.sleep(.2)
            self.assertEqual(original_config, (run / "operations/supervisor-config.json").read_bytes())
            self.assertEqual(original_scheduler, (run / "operations/scheduler-start.json").read_bytes())
            self.assertEqual(original_task_bytes, original_task.read_bytes())
            self.assertTrue(all(Path(path).read_bytes() == data for path, data in original_history.items()))
        if getattr(self, "gate_dependency_recovery", False):
            if outcome.get("status") == "uncertain" and outcome.get("recorded_status") == "blocked":
                outcome = outcome["last_result"]
            self.assertEqual("blocked", outcome["status"], outcome)
            self.assertEqual("Declared check dependency is unavailable", outcome.get("reason"), outcome)
            self.assertEqual("x", gate_counter.read_text())
            status = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "status",
                                     "--contract", contract], cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, status.returncode, status.stderr)
            diagnostic = json.loads(status.stdout)["diagnosis"]
            self.assertEqual(("gates", "api", "observe"),
                             (diagnostic["stage"], diagnostic["repo"], diagnostic["next_action"]), diagnostic)
            self.assertIn("binding is unavailable", diagnostic["operation_binding_error"])
            self.assertEqual(outcome["blocker"], diagnostic["evidence"]["blocker"])
            self.assertGreater(diagnostic["budgets"]["recovery_retries"]["remaining"], 0)
            # The bootstrap response is the host's retained start binding; do
            # not treat a later mutable configuration as that response.
            bootstrap_directory = Path(json.loads(started.stdout)["bootstrap_dir"])
            stdout = (bootstrap_directory / "bootstrap-1-stdout").read_bytes()
            process_end = json.loads((bootstrap_directory / "bootstrap-1-process-end.json").read_text())
            self.assertEqual(process_end["stdout_sha256"], hashlib.sha256(stdout).hexdigest())
            bootstrap_output = json.loads(stdout.splitlines()[-1])
            config_sha = bootstrap_output["controller_config_sha256"]
            selected_sha = workflow.sha(contract)
            automatic = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                "auto-status", "--bootstrap-dir", json.loads(started.stdout)["bootstrap_dir"],
                "--repositories", args[args.index("--repositories") + 1],
                "--read-policy", args[args.index("--read-policy") + 1], "--target-contract", contract,
                "--target-sha256", selected_sha, "--controller-config-sha256", config_sha],
                cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, automatic.returncode, automatic.stderr)
            automatic_status = json.loads(automatic.stdout)
            auto_diagnostic = automatic_status["diagnosis"]
            self.assertEqual(("gates", "api", "recover"),
                             (auto_diagnostic["stage"], auto_diagnostic["repo"], auto_diagnostic["next_action"]), automatic_status)
            self.assertEqual(outcome["blocker"], auto_diagnostic["evidence"]["blocker"])
            receipt = automatic_status["bootstrap_target_receipt"]
            self.assertEqual(contract, receipt["contract_path"])
            self.assertEqual(receipt["contract_sha256"], automatic_status["controller_contract_sha256"])
            host = str(Path(__file__).with_name("bound_recovery_host.py"))
            host_binding = [json.loads(started.stdout)["bootstrap_dir"], contract, receipt["contract_sha256"], args[args.index("--repositories") + 1],
                            args[args.index("--read-policy") + 1]]
            weaker = [*host_binding[:-1], json.dumps({"read_excludes": {}, "inherited_read_policy": None})]
            rejected = subprocess.run([sys.executable, "-I", "-B", host, "recover", *weaker,
                                       outcome["blocker"], "Restored gate dependency"], cwd=self.project,
                                      capture_output=True, text=True, timeout=30)
            self.assertNotEqual(0, rejected.returncode, rejected.stdout)
            self.assertIn("policy", rejected.stderr)
            self.assertFalse(list((run / "operations").glob("same-run-recovery-*-request.json")))
            for altered in ([host_binding[0], host_binding[1], "0" * 64, *host_binding[3:]],
                            [*host_binding[:3], json.dumps([{"id": "api", "path": str(self.project)}]), host_binding[4]],
                            [str(Path(host_binding[0]).with_name("f" * 64)), *host_binding[1:]]):
                rejected = subprocess.run([sys.executable, "-I", "-B", host, "recover", *altered,
                                           outcome["blocker"], "Restored gate dependency"], cwd=self.project,
                                          capture_output=True, text=True, timeout=30)
                self.assertNotEqual(0, rejected.returncode, rejected.stdout)
                self.assertFalse(list((run / "operations").glob("same-run-recovery-*-request.json")))
            original_config = (run / "operations/supervisor-config.json").read_bytes()
            original_scheduler = (run / "operations/scheduler-start.json").read_bytes()
            original_history = workflow.history(run / "api")
            original_states = {str(path): path.read_bytes() for _, path, _ in original_history}
            baseline_dir = Path(original_history[-1][2]["baseline_dir"])
            original_baselines = {str(path): path.read_bytes() for path in baseline_dir.rglob("*") if path.is_file()}
            self.assertTrue(original_baselines, "Author first-touch baselines are missing")
            gate_marker.touch()
            unbound = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                "recover", "--contract", contract, "--blocker", outcome["blocker"], "--reason", "Restored gate dependency"],
                cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, unbound.returncode, unbound.stderr)
            self.assertEqual("uncertain", json.loads(unbound.stdout)["status"])
            self.assertFalse(list((run / "operations").glob("same-run-recovery-*-request.json")))
            recovery_args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "recover",
                             "--contract", contract, "--blocker", outcome["blocker"], "--reason", "Restored gate dependency",
                             "--contract-sha256", selected_sha, "--controller-config-sha256", config_sha,
                             "--repositories", host_binding[3], "--read-policy", host_binding[4]]
            start_recovery = threading.Barrier(3)
            def recover_once(_):
                start_recovery.wait(timeout=30)
                return subprocess.run(recovery_args, cwd=self.project, capture_output=True, text=True, timeout=90)
            with ThreadPoolExecutor(max_workers=3) as pool:
                concurrent_recovery = list(pool.map(recover_once, range(3)))
            self.assertTrue(all(result.returncode == 0 for result in concurrent_recovery),
                            [result.stderr for result in concurrent_recovery])
            observations = [json.loads(result.stdout) for result in concurrent_recovery]
            self.assertTrue(all(item["status"] in {"running", "uncertain", "recorded"} for item in observations), observations)
            requests = list((run / "operations").glob("same-run-recovery-*-request.json"))
            self.assertEqual(1, len(requests))
            limit = time.monotonic() + 120
            while time.monotonic() < limit:
                recovered = subprocess.run(recovery_args, cwd=self.project, capture_output=True, text=True, timeout=30)
                self.assertEqual(0, recovered.returncode, recovered.stderr)
                recovery = json.loads(recovered.stdout)
                if recovery["status"] not in {"running", "uncertain"}:
                    break
                time.sleep(.05)
            self.assertEqual("recorded", recovery["status"], recovery)
            self.assertEqual("x", recovery_counter.read_text())
            after_tasks = list((run / "operations").glob("recovery-probe-*-recovery-probe-task.json"))
            after_tasks = [path for path in after_tasks if json.loads(path.read_text()).get("boundary") == "after"]
            self.assertEqual(1, len(after_tasks))
            self.assertEqual(original_history, workflow.history(run / "api"))
            self.assertEqual(original_config, (run / "operations/supervisor-config.json").read_bytes())
            resume_args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "resume",
                           "--contract", contract, "--contract-sha256", selected_sha,
                           "--controller-config-sha256", config_sha, "--repositories", host_binding[3],
                           "--read-policy", host_binding[4]]
            def resume_once(_):
                return subprocess.run(resume_args, cwd=self.project, capture_output=True, text=True, timeout=60)
            with ThreadPoolExecutor(max_workers=3) as pool:
                resumed = list(pool.map(resume_once, range(3)))
            self.assertTrue(all(result.returncode == 0 for result in resumed), [result.stderr for result in resumed])
            limit = time.monotonic() + 480
            while time.monotonic() < limit:
                outcome = supervisor.status(contract)
                if outcome["status"] in {"blocked", "completed"}:
                    break
                time.sleep(.1)
            self.assertEqual("xx", gate_counter.read_text())
        if getattr(self, "overwrite_protected", False):
            self.assertEqual("blocked", outcome["status"], outcome)
            return
        if getattr(self, "scenario_unavailable", None):
            if outcome.get("status") == "uncertain":
                self.assertEqual("blocked", outcome.get("recorded_status"), outcome)
                self.assertTrue(outcome.get("reconciliation_required"), outcome)
                self.assertEqual("observe", outcome.get("next_action"), outcome)
                outcome = outcome["last_result"]
            self.assertEqual(("blocked", "scenario-before"), (outcome.get("status"), outcome.get("stage")), outcome)
            expected = "unavailable" if self.scenario_unavailable == "launch" else "unexpected-failure"
            self.assertEqual(expected, outcome.get("scenario_observation"))
            observations = list((run / "scenario-observations/api").glob("*/observation.json"))
            self.assertEqual(1, len(observations))
            observation = json.loads(observations[0].read_text())
            self.assertEqual(expected, observation["status"])
            if self.scenario_unavailable == "launch":
                self.assertIsNone(observation["exit_code"])
                self.assertTrue(observation["launch_error"])
            else:
                self.assertEqual(3, observation["exit_code"])
                self.assertIsNone(observation["launch_error"])
            self.assertEqual("before\n", self.source.read_text())
            self.assertFalse((run / "completion.json").exists())
            self.assertFalse((run / "scenario-observations/initial-selection.json").exists())
            self.assertFalse(list((run / "operations").glob("auto-implement-*-task.json")))
            for _ in range(2):
                observed = subprocess.run([sys.executable, "-I", "-B",
                    ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                    cwd=self.project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, observed.returncode, observed.stderr)
                status = json.loads(observed.stdout)
                self.assertEqual("uncertain", status["status"], status)
                self.assertTrue(status["reconciliation_required"])
                self.assertEqual(("blocked", expected),
                                 (status["recorded_status"], status["last_result"].get("scenario_observation")))
                self.assertEqual("scenario-before", status["diagnosis"]["stage"])
                self.assertEqual("observe", status["diagnosis"]["next_action"])
            bootstrap_directory = Path(json.loads(started.stdout)["bootstrap_dir"])
            stdout = (bootstrap_directory / "bootstrap-1-stdout").read_bytes()
            process_end = json.loads((bootstrap_directory / "bootstrap-1-process-end.json").read_text())
            self.assertEqual(process_end["stdout_sha256"], hashlib.sha256(stdout).hexdigest())
            response = json.loads(stdout.splitlines()[-1])
            bound = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                "status", "--contract", contract, "--contract-sha256", workflow.sha(contract),
                "--controller-config-sha256", response["controller_config_sha256"],
                "--repositories", args[args.index("--repositories") + 1],
                "--read-policy", args[args.index("--read-policy") + 1]],
                cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, bound.returncode, bound.stderr)
            bound_status = json.loads(bound.stdout)
            self.assertEqual("blocked", bound_status["status"], bound_status)
            self.assertEqual(expected, bound_status["scenario_observation"])
            self.assertEqual("inspect-evidence", bound_status["diagnosis"]["next_action"])
            scenario_tasks = list((run / "operations").glob("auto-scenario-*-scenario-task.json"))
            self.assertEqual(1, len(scenario_tasks))
            original_task = scenario_tasks[0].read_bytes()
            altered = json.loads(original_task)
            altered["repo"] = "foreign"
            scenario_tasks[0].write_text(json.dumps(altered))
            try:
                rejected = subprocess.run(bound.args, cwd=self.project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, rejected.returncode, rejected.stderr)
                self.assertEqual("uncertain", json.loads(rejected.stdout)["status"], rejected.stdout)
                self.assertEqual(1, len(list((run / "operations").glob("auto-scenario-*-intent.json"))))
            finally:
                scenario_tasks[0].write_bytes(original_task)
            return
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertEqual("after\n", self.source.read_text())
        if reconcile == "deleted":
            self.assertFalse((self.repo / "new-file.txt").exists())
        elif adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
        if reconcile:
            decisions = list((run / "api/author").glob("*/retry-decision.json"))
            failures = {json.loads(decision.read_text())["failure"] for decision in decisions}
            expected = ({"invalid-handoff", "scope-reconciliation"} if reconcile == "mixed" else
                        {"author-interrupted" if reconcile == "interrupted" else
                         "invalid-handoff" if reconcile == "technical" else "scope-reconciliation"})
            self.assertEqual(expected, failures)
        self.assertEqual("verified", workflow.history(run / "api")[-1][2]["status"])
        self.assertEqual("valid", workflow.validate_history(contract, "api")["status"])
        if getattr(self, "gate_dependency_recovery", False):
            self.assertTrue(all(Path(path).read_bytes() == data for path, data in original_states.items()))
            self.assertEqual("protected fixture\n", protected.read_text())
            self.assertTrue(all(Path(path).read_bytes() == data for path, data in original_baselines.items()))
            self.assertEqual(original_scheduler, (run / "operations/scheduler-start.json").read_bytes())
            self.assertEqual("x", recovery_counter.read_text())
            gates_state = next(event for _, _, event in workflow.history(run / "api") if event.get("status") == "gates-passed")
            self.assertEqual([recovery["recovery_path"]], list(gates_state["gate_retry"]["recovery_requests"].values()))
            retry_bindings = list((run / "operations").glob("auto-gates-*-retry-*-worker-binding.json"))
            self.assertEqual(1, len(retry_bindings), retry_bindings)
            identifiers = [after_tasks[0].name.removesuffix("-recovery-probe-task.json"),
                           retry_bindings[0].name.removesuffix("-worker-binding.json")]
            verified = subprocess.run([sys.executable, "-I", "-B", host, "verify-policy", *host_binding,
                                       str(protected), *identifiers], cwd=self.project, capture_output=True,
                                      text=True, timeout=60)
            self.assertEqual(0, verified.returncode, verified.stderr)
            self.assertEqual(identifiers, json.loads(verified.stdout)["workers"])
        if getattr(self, "legacy_shell_gate", False):
            self.assertTrue((run / "completion.json").is_file())
            evidence = list((run / "gates/api").glob("*/gate.tests-record.json"))
            self.assertEqual(1, len(evidence))
            self.assertEqual("printf 'shell gate\\n' | cat", json.loads(evidence[0].read_text())["command"])
            for _ in range(2):
                observed = subprocess.run([sys.executable, "-I", "-B",
                    ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                    cwd=self.project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, observed.returncode, observed.stderr)
                self.assertEqual("completed", json.loads(observed.stdout)["status"])
        if getattr(self, "autonomous_prerequisite", False):
            ready = workflow.history(run / "api")[1][2]
            report = json.loads(Path(ready["preflight_path"]).read_text())
            proof = json.loads(Path(report["prerequisite_evidence_paths"]["prereq.ready"]).read_text())
            self.assertEqual(("passed", 0), (proof["status"], proof["exit_code"]))
        if getattr(self, "scenario_probe", False):
            initial = json.loads((run / "scenario-observations/initial-selection.json").read_text())
            original_observation = json.loads(Path(initial["observations"]["api"]["observation_path"]).read_text())
            final_paths = list((run / "scenario-observations/api").glob("*/final-selection.json"))
            self.assertEqual(1, len(final_paths))
            final = json.loads(final_paths[0].read_text())
            corrected = json.loads(Path(final["observation_path"]).read_text())
            self.assertEqual(("reproduced", "observed-success"), (original_observation["status"], corrected["status"]))
            self.assertEqual(original_observation["probe_sha256"], corrected["probe_sha256"])
            if getattr(self, "scenario_interruption", False):
                original_id = initial["observations"]["api"]["phase_id"]
                self.assertIn(str(run / "operations" / (original_id + "-process-end.json")), initial["artifact_hashes"])
                self.assertNotIn(str(run / "operations" / (original_id + "-result.json")), initial["artifact_hashes"])
                self.assertEqual(2, len(list((run / "scenario-observations/api").glob("*/observation.json"))))
            self.assertEqual("checker", json.loads(Path(report["prerequisite_evidence_paths"]["prereq.static"]).read_text())["producer"])
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(1, len(validations))
        again = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual("completed", json.loads(again.stdout)["status"])
        shared_input.write_text("changed dependency\n")
        if getattr(self, "scenario_probe", False):
            stale_status = subprocess.run([sys.executable, "-I", "-B",
                ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                cwd=self.project, capture_output=True, text=True, timeout=60)
            if stale_status.returncode == 0:
                stale_diagnosis = json.loads(stale_status.stdout)
                self.assertEqual("uncertain", stale_diagnosis.get("status"), stale_diagnosis)
                self.assertTrue(stale_diagnosis.get("reconciliation_required"), stale_diagnosis)
                self.assertRegex(stale_diagnosis.get("reason", ""), "(?i)(source|input|changed|stale)")
            else:
                self.assertRegex(json.loads(stale_status.stderr).get("reason", ""), "(?i)(source|input|changed|stale)")
        def operation_evidence(directory):
            return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*")
                    if path.is_file() and not path.name.endswith(".lock")}
        bootstrap_dir = Path(json.loads(started.stdout)["bootstrap_dir"])
        operations_before_stale_request = operation_evidence(run / "operations")
        bootstrap_before_stale_request = operation_evidence(bootstrap_dir.parent)
        if getattr(self, "gate_dependency_recovery", False):
            gate_before_stale_request = gate_counter.read_bytes()
            probe_before_stale_request = recovery_counter.read_bytes()
        stale = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        if stale.returncode == 0:
            observation = json.loads(stale.stdout)
            self.assertEqual("uncertain", observation.get("status"), observation)
            self.assertIs(observation.get("reconciliation_required"), True)
            reason = observation["reason"].lower()
        else:
            reason = json.loads(stale.stderr)["reason"].lower()
        self.assertTrue("input" in reason or (self.repo == self.project and "source states differ" in reason), reason)
        self.assertEqual(operations_before_stale_request, operation_evidence(run / "operations"))
        self.assertEqual(bootstrap_before_stale_request, operation_evidence(bootstrap_dir.parent))
        if getattr(self, "gate_dependency_recovery", False):
            self.assertEqual(gate_before_stale_request, gate_counter.read_bytes())
            self.assertEqual(probe_before_stale_request, recovery_counter.read_bytes())

    def exercise_static_gate_repair(self, static=False):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_gate_repair_required=True)
        self.c["author_rotation"] = "capsule"
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        if static:
            self.c["pre_review_checks"]["api"].append({"id": "early.static", "kind": "static", "verification": "inspect source"})
            self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
                "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        repair_code = "\n".join(gate_repair_script("pre-review-repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound gate repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        if static:
            static_dispatch = ('\nif prompt.startswith("Bound static inspection inputs"):\n'
                '    answer=json.dumps({"checks":[{"id":"early.static","status":"passed",'
                '"assertion":"source inspected","sites":["source.txt"],"reason":"inspected source"}]})\n'
                '    for e in [{"type":"thread.started","thread_id":"static-inspector"},'
                '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n    sys.exit(0)\n')
            reviewer = ('    ctx=json.loads(prompt.splitlines()[1])\n'
                '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                '    manifest=state["deliverable_manifest_path"]\n'
                '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                '    import hashlib\n'
                '    review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                '    answer=json.dumps(review)\n')
            dispatcher = static_dispatch + dispatcher.replace(
                '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n', reviewer)
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + (600 if static else 180)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        diagnostics = self.run / "operations/supervisor-stderr"
        self.assertEqual("gates-passed", outcome.get("stage"),
                         {**outcome, "supervisor_stderr": diagnostics.read_text()[-12000:] if diagnostics.exists() else ""})
        events = workflow.history(self.run / "api")
        self.assertEqual(["implemented", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 1), (events[-1][2]["gate_fix_count"], events[-1][2]["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_recovers_exception_then_runs_real_checks_and_review(self):
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        directory, config, lock = self.controller_recovery_fixture(2)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix-recovery.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        real_step = supervisor.schedule.step
        calls = []
        interrupted = []
        def transient(*args, **kwargs):
            calls.append(None)
            result = real_step(*args, **kwargs)
            if result.get("status") == "pre-review-passed" and not interrupted:
                interrupted.append(None)
                raise OSError("controller lost the published result")
            return result
        with patch.object(supervisor.schedule, "step", side_effect=transient), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("gates-passed", result["stage"])
        self.assertGreater(len(calls), 1)
        self.assertEqual(1, len(interrupted))
        self.assertEqual(1, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))
        self.assertEqual(["implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in workflow.history(self.run / "api")[-4:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_exception_does_not_duplicate_an_inflight_reviewer(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix-inflight.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "review-started", self.project / "review-release"
        code = self.executable.read_text().replace('sys.stdin.read()\n',
            'sys.stdin.read()\nimport time\npathlib.Path(' + repr(str(marker)) + ').touch()\n'
            'while not pathlib.Path(' + repr(str(release)) + ').exists(): time.sleep(.05)\n', 1)
        self.executable.write_text(code)
        self.addCleanup(release.touch)
        real_step, injected, errors = supervisor.schedule.step, [], []
        def transient(*args, **kwargs):
            result = real_step(*args, **kwargs)
            if (not injected and result.get("status") == "running"
                    and str(result.get("phase_id", "")).startswith("auto-review-")):
                injected.append(None)
                raise OSError("controller lost the reviewer launch result")
            return result
        def run_worker():
            try:
                supervisor.worker(config, lock)
            except Exception as error:
                errors.append(error)
        with patch.object(supervisor.schedule, "step", side_effect=transient), \
             patch.object(supervisor.traceback, "print_exc"):
            thread = threading.Thread(target=run_worker, daemon=True)
            thread.start()
            deadline = time.monotonic() + 120
            while not marker.exists() and not errors and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(marker.exists(), errors)
            release.touch()
            thread.join(timeout=120)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(1, len(injected))
        self.assertEqual(1, len(list(directory.glob("auto-review-*-intent.json"))))
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("uncertain", result["status"], result)
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("observe", result["next_action"])
        original_intent = next(directory.glob("auto-review-*-intent.json"))
        original_bytes = original_intent.read_bytes()
        supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("gates-passed", result["stage"])
        self.assertEqual(original_bytes, original_intent.read_bytes())
        self.assertEqual(1, len(list(directory.glob("auto-review-*-intent.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_ship_archive_coverage_uses_real_completion_evidence(self):
        self.exercise_ship_archive_coverage(pending=True)

    def test_ship_prepares_fully_covered_plan_for_archival(self):
        self.exercise_ship_archive_coverage(pending=False)

    def test_ship_archives_in_non_git_project_repository(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False)

    def test_ship_archives_in_non_git_project_repository_without_concurrent_edit(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, mutate_index=False)

    def test_changed_index_is_not_completed_before_independent_rereview(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, gate_index=True)

    def test_ship_ignores_another_runs_mutable_history(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, other_run=True)

    def test_auto_step_prepares_planner_result_and_starts_controller(self):
        original = "Fix original scenario"
        run = self.project / "plans/.fix-runs/automatic"
        check = lambda name: {"id": name, "kind": "empirical", "verification": "command passes",
                              "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}],
                "required_gates": {"api": [check("gate.tests")]}, "pre_review_checks": {"api": [check("early.tests")]},
                "preflight_checks": {"api": [check("env.tests")]}, "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {"api": "automatic-fix"}, "acceptance": {"original_scenario": "null input",
                "expected_behavior": "correct output", "non_goals": "no unrelated changes", "mode": "improvement",
                "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(proposal)) + ' if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-step",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            completed = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, completed.returncode, completed.stderr)
            result = json.loads(completed.stdout)
            if result.get("contract_path"):
                break
            self.assertEqual("proposal", result.get("stage"), result)
            time.sleep(.05)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"), result)
        self.addCleanup(supervisor.stop, result["contract_path"])
        contract = json.loads((run / "contract.json").read_text())
        self.assertEqual("correct behavior", contract["criteria"][0]["requirement"])
        self.assertEqual("Run autonomously", contract["autonomy"]["user_authorization"])

    def test_auto_rejoins_controller_after_bootstrap_is_killed_before_final_output(self):
        installed = self.project / ".agents/workflows/ship-fix"
        source = installed.resolve()
        installed.unlink()
        shutil.copytree(source, installed, ignore=shutil.ignore_patterns("__pycache__"))
        script = installed / "scripts/ship_run.py"
        content = script.read_text()
        target = '        return {**running, "contract_path": str(contract), "preparation_status": prepared["status"]}'
        self.assertEqual(1, content.count(target))
        script.write_text(content.replace(target, '        import os, signal\n        os.kill(os.getpid(), signal.SIGKILL)\n' + target))
        original = "Fix original scenario"
        run = self.project / "plans/.fix-runs/killed-bootstrap"
        check = lambda name: {"id": name, "kind": "empirical", "verification": "command passes",
                              "argv": [sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}],
                "required_gates": {"api": [check("gate.tests")]}, "pre_review_checks": {"api": [check("early.tests")]},
                "preflight_checks": {"api": [check("env.tests")]}, "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {"api": "killed-bootstrap-fix"}, "acceptance": {"original_scenario": "null input",
                "expected_behavior": "correct output", "non_goals": "no unrelated changes", "mode": "improvement",
                "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":' + repr(json.dumps(proposal)) + '}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        repositories = json.dumps([{"id": "api", "path": str(self.repo)}])
        # Avoid a basename that aliases a system path component such as
        # macOS /private; the import guard deliberately refuses such aliases.
        exclusions = {"api": ["fixture-private-zone"]} if getattr(self, "bootstrap_read_exclusion", False) else {}
        policy = json.dumps({"read_excludes": exclusions, "inherited_read_policy": None})
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", repositories, "--read-policy", policy, "--host", "codex", "--executable", str(self.executable)]
        initial = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, initial.returncode, initial.stderr)
        bootstrap_dir = Path(json.loads(initial.stdout)["bootstrap_dir"])
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not (bootstrap_dir / "bootstrap-1-result.json").exists():
            time.sleep(.05)
        result_path = bootstrap_dir / "bootstrap-1-result.json"
        self.assertTrue(result_path.exists(), "killed bootstrap did not publish its result")
        self.assertEqual(-signal.SIGKILL, json.loads(result_path.read_text())["exit_code"])
        self.addCleanup(supervisor.stop, str(run / "contract.json"))
        status_args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-status",
                       "--bootstrap-dir", str(bootstrap_dir), "--repositories", repositories, "--read-policy", policy]
        for command in (status_args, args):
            observed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, observed.returncode, observed.stderr)
            value = json.loads(observed.stdout)
            controllers = [item["controller"] for item in value.get("controller_observations", [])]
            self.assertTrue(value.get("contract_path") == str(run / "contract.json") or any(
                item.get("contract_path") == str(run / "contract.json") for item in controllers), value)
            self.assertTrue(value.get("unresolved_operations"), value)
        self.assertFalse((bootstrap_dir / "bootstrap-2-intent.json").exists())
        if exclusions:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                controller = supervisor.status(str(run / "contract.json"))
                if controller.get("status") in {"running", "blocked", "completed"}:
                    break
                time.sleep(.05)
            self.assertEqual("running", controller.get("status"), controller)

    def test_auto_rejoins_killed_bootstrap_with_inherited_read_exclusion(self):
        self.bootstrap_read_exclusion = True
        self.test_auto_rejoins_controller_after_bootstrap_is_killed_before_final_output()

    def test_auto_detaches_planning_and_starts_controller_after_caller_exits(self):
        original = "Fix original scenario"
        run = self.project / "plans/.fix-runs/detached-auto"
        check = lambda name: {"id": name, "kind": "empirical", "verification": "command passes",
                              "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}],
                "required_gates": {"api": [check("gate.tests")]}, "pre_review_checks": {"api": [check("early.tests")]},
                "preflight_checks": {"api": [check("env.tests")]}, "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {"api": "detached-auto-fix"}, "acceptance": {"original_scenario": "null input",
                "expected_behavior": "correct output", "non_goals": "no unrelated changes", "mode": "improvement",
                "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        counter = self.project / "detached-planner-counter"
        invalid_proposal = json.loads(json.dumps(proposal))
        del invalid_proposal["contract"]["criteria"][0]["environment"]
        static_proposal = json.loads(json.dumps(proposal))
        static_proposal["contract"]["preflight_checks"]["api"][0] = {
            "id": "env.tests", "kind": "static", "verification": "inspect runtime"}
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys,time\nprompt=sys.stdin.read()\n'
            'if prompt.startswith("RESULT_MODE=proposal"):\n'
            '    p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            '    if len(p.read_text()) == 1: sys.exit(1)\n'
            'time.sleep(.4)\nanswer=(' + repr(json.dumps(static_proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
            + repr(json.dumps(invalid_proposal)) + ') if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        starters = [subprocess.Popen(args, cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    for _ in range(2)]
        starts = []
        for starter in starters:
            stdout, stderr = starter.communicate(timeout=30)
            self.assertEqual(0, starter.returncode, stderr)
            starts.append(json.loads(stdout))
        self.assertTrue(all(item["status"] == "running" for item in starts), starts)
        self.assertEqual(1, len({item["bootstrap_dir"] for item in starts}))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "detached bootstrap did not start controller")
        self.addCleanup(supervisor.stop, str(run / "contract.json"))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            again = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, again.returncode, again.stderr)
            result = json.loads(again.stdout)
            if result.get("contract_path"):
                break
            time.sleep(.05)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"), result)
        contract = json.loads((run / "contract.json").read_text())
        self.assertEqual("correct behavior", contract["criteria"][0]["requirement"])
        bootstrap_config = json.loads((Path(starts[0]["bootstrap_dir"]) / "bootstrap-config.json").read_text())
        self.assertEqual(bootstrap_config["bootstrap_deadline_at"], contract["autonomy_deadline_at"])
        scheduler_binding = json.loads((run / "operations/scheduler-start.json").read_text())
        self.assertEqual(bootstrap_config["bootstrap_deadline_at"], scheduler_binding["deadline_at"])
        status_args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-status",
                       "--bootstrap-dir", starts[0]["bootstrap_dir"], "--repositories", args[args.index("--repositories") + 1],
                       "--read-policy", args[args.index("--read-policy") + 1]]
        status_result = subprocess.run(status_args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, status_result.returncode, status_result.stderr)
        status_value = json.loads(status_result.stdout)
        self.assertEqual(str(run / "contract.json"), status_value.get("contract_path"))
        self.assertEqual(1, status_value["diagnosis"]["schema_version"])
        bootstrap_result = Path(starts[0]["bootstrap_dir"]) / "bootstrap-1-result.json"
        bootstrap_result.unlink()
        recovered = subprocess.run(status_args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, recovered.returncode, recovered.stderr)
        self.assertEqual(str(run / "contract.json"), json.loads(recovered.stdout).get("contract_path"))
        directory = Path(starts[0]["bootstrap_dir"])
        stdout_path, end_path = directory / "bootstrap-1-stdout", directory / "bootstrap-1-process-end.json"
        receipt_line = stdout_path.read_bytes().splitlines(keepends=True)[0]
        self.assertEqual("bootstrap-target", json.loads(receipt_line)["event"])
        truncated = receipt_line + b'{"status":"run'
        stdout_path.write_bytes(truncated)
        end = json.loads(end_path.read_text())
        end["stdout_sha256"] = hashlib.sha256(truncated).hexdigest()
        end_path.write_text(json.dumps(end))
        for command in (status_args, args):
            recovered = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, recovered.returncode, recovered.stderr)
            value = json.loads(recovered.stdout)
            self.assertEqual(str(run / "contract.json"), value.get("contract_path"), value)
            self.assertEqual("bootstrap-target", value["bootstrap_target_receipt"]["event"])
        self.assertFalse((directory / "bootstrap-2-intent.json").exists())
        damaged = json.loads(receipt_line)
        damaged["contract_sha256"] = "0" * 64
        bad_output = (json.dumps(damaged) + "\n").encode()
        stdout_path.write_bytes(bad_output)
        end["stdout_sha256"] = hashlib.sha256(bad_output).hexdigest()
        end_path.write_text(json.dumps(end))
        rejected = subprocess.run(status_args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, rejected.returncode, rejected.stderr)
        rejected_value = json.loads(rejected.stdout)
        self.assertEqual("uncertain", rejected_value["status"], rejected_value)
        self.assertNotIn("contract_path", rejected_value)
        self.assertEqual("xxx", counter.read_text())
        self.assertEqual("static", contract["preflight_checks"]["api"][0]["kind"])
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(1, len(validations))
        reasons = [json.loads(path.read_text())["reason"] for path in validations]
        self.assertTrue(any("environment" in reason for reason in reasons))

    def test_bootstrap_recovers_exception_then_runs_real_preparation(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        self.addCleanup(lambda: supervisor.stop(run / "contract.json") if (run / "contract.json").exists() else None)
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(config["request"].encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "bootstrap-recovery"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output", "non_goals": "none",
                               "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(proposal)) + ' if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        original_load = bootstrap.load
        real_runner = original_load("runner", Path(bootstrap.__file__).resolve().parent.parent / "scripts/ship_run.py")
        calls = []
        class Runner:
            @staticmethod
            def main(argv, *, prepared_callback=None):
                calls.append(None)
                if len(calls) == 1:
                    raise OSError("temporary IO failure")
                return real_runner.main(argv, prepared_callback=prepared_callback)
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        old = Path.cwd()
        try:
            os.chdir(self.project)
            with patch.object(bootstrap, "load", side_effect=load_module):
                result = bootstrap.worker(config)
        finally:
            os.chdir(old)
        self.assertIn(result["status"], {"running", "blocked"}, result)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"))
        self.assertGreater(len(calls), 1)
        self.assertEqual(1, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertTrue((run / "contract.json").is_file())

    def test_controller_deadline_terminates_inflight_review_operation(self):
        self.c["autonomy"]["deadline_seconds"] = 45
        self.save("contract.json", self.c)
        self.meta["started_at"] = datetime.now(timezone.utc).isoformat()
        self.save("run.json", self.meta)
        self.ready()
        self.implement()
        marker = self.root / "review-started"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib,sys,time\nsys.stdin.read()\n'
                                   'pathlib.Path(' + repr(str(marker)) + ').touch()\ntime.sleep(120)\n')
        deadline = time.monotonic() + 40
        while not marker.exists() and time.monotonic() < deadline:
            outcome = self.step()
            self.assertNotEqual("blocked", outcome["status"], outcome)
            time.sleep(.05)
        self.assertTrue(marker.exists(), "review did not start before the run deadline")
        process_end = None
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            paths = list((self.run / "operations").glob("auto-review-*-process-end.json"))
            if paths:
                process_end = paths[0]
                break
            time.sleep(.05)
        self.assertIsNotNone(process_end, "review process did not stop at the bound deadline")
        self.assertTrue(json.loads(process_end.read_text())["deadline_expired"])
        identifier = process_end.name.removesuffix("-process-end.json")
        deadline = time.monotonic() + 10
        observed = schedule.journal.inspect(self.run / "operations", identifier)
        while observed["status"] == "running" and time.monotonic() < deadline:
            time.sleep(.05)
            observed = schedule.journal.inspect(self.run / "operations", identifier)
        self.assertEqual("finished", observed["status"], observed)
        self.assertIsNone(observed["result"]["exit_code"])
        self.assertIn("deadline", observed["result"]["error"])

    def test_selects_review_then_gates_from_real_recorded_state(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        role = self.project / ".codex/agents/reviewer.toml"
        expected = role.read_text()
        role.write_text('name = "reviewer"\ndeveloper_instructions = "Outdated"\n')
        deadline = time.monotonic() + 40
        outcome = {}
        while time.monotonic() < deadline:
            outcome = self.step()
            if outcome["status"] == "blocked":
                break
            time.sleep(.02)
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("gates-passed", outcome["stage"])
        self.assertEqual(expected, role.read_text())
        events = workflow.history(self.run / "api")
        self.assertEqual(["reviewed", "gates-passed"], [event[2]["status"] for event in events[-2:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_checks_acceptance_and_completes_verified_fix(self):
        self.c["telemetry_policy"]["agent_checker_required"] = True
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        proof = self.evidence("fix.ac-1")
        checked = {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1", "implementation": "met",
                   "verification": "verified", "reason": "the assertion exercises the original null scenario",
                   "evidence_paths": [proof]}]}
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(checked)) + ' if prompt.startswith("Bound assessment inputs") else '
            'pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertTrue(Path(outcome["certificate_path"]).is_file())
        self.assertEqual("verified", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_repairs_plan_gap_and_rechecks_until_completed(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_checker_required=True,
                                           agent_plan_gap_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["criteria"][0]["kind"] = "static"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        gap = {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1", "implementation": "partial",
                "verification": "unverified", "reason": "behavior remains incorrect", "evidence_paths": []}]}
        complete = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected corrected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                    "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                        "assertion": "correct behavior is present", "sites": ["source.txt"],
                        "environment": "fixture", "data_scope": "null"}]}
        repair_code = "\n".join(gate_repair_script("plan-gap-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound plan-gap repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound assessment inputs"):\n'
                      '    ctx=json.loads(prompt.splitlines()[1])\n'
                      '    fixed=(pathlib.Path(ctx["repo_path"])/"source.txt").read_text()=="fixed\\n"\n'
                      '    answer=json.dumps(' + repr(complete) + ' if fixed else ' + repr(gap) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["gates-passed", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in events[-6:]])
        self.assertEqual((1, 0), (events[-1][2]["review_fix_count"], events[-1][2]["gate_fix_count"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_drives_implemented_source_through_pre_review_and_gates(self):
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome["stage"])
        events = workflow.history(self.run / "api")
        self.assertEqual(["implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-4:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_launch_cli_prepares_and_completes_proposed_fix(self):
        original = "Fix the original observable behavior"
        run = self.project / "plans/.fix-runs/from-proposal"
        command = [sys.executable, "-I", "-B", "-c", "print('check passed')"]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "argv": command, "verification": "command passes"}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "proposal-fix"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        proposal_path = self.project / "proposal.json"
        proposal_path.write_text(json.dumps(proposal))
        runner = ".agents/workflows/ship-fix/scripts/ship_run.py"
        launch_args = [sys.executable, "-I", "-B", runner, "launch", "--workflow", "fix", "--run-dir", str(run),
            "--proposal", str(proposal_path), "--request", original, "--authorization", "Run the approved scope autonomously",
            "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
            "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
            "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
            "--host", "codex", "--executable", str(self.executable)]
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": identifier, "status": "inspected", "reason": "checked",
                                                 "sites": ["source.txt"]} for identifier in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                   "implementation": "met", "verification": "verified", "reason": "inspected source",
                   "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatcher = ('\nif prompt.startswith("Bound assessment inputs"):\n'
                      '    answer=json.dumps(' + repr(checked) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        processes = [subprocess.Popen(launch_args, cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        launched = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=120)
            self.assertEqual(0, process.returncode, stderr)
            launched.append(json.loads(stdout))
        self.assertTrue(any(item["status"] == "running" for item in launched), launched)
        for item in launched:
            if item["status"] == "uncertain":
                self.assertEqual("Supervisor control operation is in progress", item["reason"])
                self.assertIn(item["preparation_status"], {"prepared", "existing-run"})
            else:
                self.assertEqual("running", item["status"], item)
        self.assertCountEqual(["prepared", "existing-run"], [item["preparation_status"] for item in launched])
        self.assertEqual(1, len({item["contract_path"] for item in launched}))
        contract = launched[0]["contract_path"]
        self.addCleanup(supervisor.stop, contract)
        alternate = list(launch_args)
        alternate[alternate.index(str(self.executable))] = str(self.project / "missing-unused-host")
        duplicate = run.parent / "same-work-other-run"
        alternate[alternate.index(str(run))] = str(duplicate)
        joined = subprocess.run(alternate, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, joined.returncode, joined.stderr)
        self.assertEqual(contract, json.loads(joined.stdout)["contract_path"])
        self.assertEqual("existing-run", json.loads(joined.stdout)["preparation_status"])
        self.assertFalse(duplicate.exists())
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(contract, "api")["status"])

    def test_auto_completes_verified_fix_after_adopting_an_edit(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(adopt=True)

    def test_auto_completes_verified_fix_after_scope_reconciliation(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)

    def test_auto_completes_with_an_unscoped_fifo(self):
        os.mkfifo(self.repo / "runtime.fifo")
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_auto_completes_verified_fix_after_revising_invalid_proposal(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_auto_completes_two_explicitly_independent_repositories(self):
        original = "Fix both independent repositories"
        run = self.project / "plans/.fix-runs/independent"
        second = self.root / "service"
        second.mkdir()
        (second / "source.txt").write_text("before\n")
        repos = ["api", "service"]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        criteria = [{"id": "fix.ac-" + str(index), "mandatory": True, "repos": [repo], "kind": "static",
                     "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                     "environment": "fixture", "data_scope": "null"} for index, repo in enumerate(repos, 1)]
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"independent_repos": True, "criteria": criteria,
                "required_gates": {repo: [check("gate.tests")] for repo in repos},
                "pre_review_checks": {repo: [check("early.tests")] for repo in repos},
                "preflight_checks": {repo: [check("env.tests")] for repo in repos},
                "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {repo: "independent-" + repo for repo in repos},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement",
                               "criterion_ids": [item["id"] for item in criteria]}},
            "scopes": {repo: {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []} for repo in repos}}
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1]); cid="fix.ac-1" if ctx["repo"]=="api" else "fix.ac-2"\n'
                    '    answer=json.dumps({"assessment":{"requirements_match":True,"criteria":['
                    '{"criterion_id":cid,"implementation":"met","verification":"verified",'
                    '"reason":"inspected source","evidence_paths":["evidence:inspection-1"]}]},'
                    '"static_evidence":[{"id":"inspection-1","criterion_id":cid,"assertion":"correct behavior",'
                    '"sites":["source.txt"],"environment":"fixture","data_scope":"null"}]})\n'
                    '    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"',
            '"criterion_id":("fix.ac-1" if task["repo"] == "api" else "fix.ac-2")')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run the approved scope autonomously",
                "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)},
                                              {"id": "service", "path": str(second)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        started = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, started.returncode, started.stderr)
        self.assertEqual("running", json.loads(started.stdout)["status"])
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        deadline = time.monotonic() + 600
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        for repo, source in (("api", self.source), ("service", second / "source.txt")):
            self.assertEqual("after\n", source.read_text())
            self.assertEqual("verified", workflow.history(run / repo)[-1][2]["status"])
            self.assertEqual("valid", workflow.validate_history(contract, repo)["status"])
        service_initial = workflow.history(run / "service")[0][2]
        starts = [json.loads(path.read_text()) for path in (run / "telemetry").glob("auto-implement-*-start.json")]
        api_start = next(item for item in starts if item.get("repo") == "api")
        self.assertLessEqual(workflow.timestamp(service_initial["at"]), workflow.timestamp(api_start["at"]))

    def test_auto_verifies_a_cross_repository_criterion(self):
        self.exercise_auto_completes_consumer_handoff(cross=True)

    def test_auto_verifies_empirical_cross_repository_criterion(self):
        self.exercise_auto_completes_consumer_handoff(cross=True, cross_empirical=True)

    def test_cross_repository_evidence_cannot_substitute_an_equivalent_manifest(self):
        self.exercise_auto_completes_consumer_handoff(cross=True, cross_empirical=True, wrong_dependency=True)

    def test_cross_repository_checker_rejects_producer_change_during_assessment(self):
        self.exercise_auto_completes_consumer_handoff(cross=True, drift=True)

    def test_cross_repository_checker_receives_producer_read_exclusions(self):
        (self.repo / "private").mkdir()
        (self.repo / "private/secret.txt").write_text("excluded")
        self.exercise_auto_completes_consumer_handoff(cross=True, excluded=True)

    def test_handoff_with_producer_read_exclusions(self):
        (self.repo / "private").mkdir()
        (self.repo / "private/secret.txt").write_text("excluded")
        self.exercise_auto_completes_consumer_handoff(excluded=True)

    def test_auto_completes_consumer_handoff(self):
        self.exercise_auto_completes_consumer_handoff()

    def test_controller_initializes_scoped_contract_and_completes_fix(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_repair_required=True,
            agent_gate_repair_required=True, agent_checker_required=True, agent_plan_gap_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["criteria"][0]["kind"] = "static"
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        descriptor = schedule.setup.descriptor_path(self.contract, "api")
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text(json.dumps({"schema_version": 1, "run_id": self.run.name, "repo": "api",
            "contract_sha256": workflow.sha(self.contract), "scope": ["source.txt"],
            "source_scope": ["source.txt"], "excludes": []}))
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                   "implementation": "met", "verification": "verified", "reason": "inspected source",
                   "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatcher = ('\nif prompt.startswith("Bound assessment inputs"):\n'
                      '    answer=json.dumps(' + repr(checked) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in events])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_runs_preflight_before_author_from_initialized_state(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.move("initialized")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 240
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-6:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_retries_unchanged_initial_author_before_review(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker = self.project / "first-author-attempt"
        dispatcher = ('\nif prompt.startswith("Bound implementation inputs") and not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                      '    pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                      '    for e in [{"type":"thread.started","thread_id":"first-writer"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 240
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertIn("-retry-1", events[-4][2]["implementation_phase_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_recovers_partial_author_and_continues_to_gates(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker = self.project / "first-partial-author"
        inherited = self.project / "recovered-partial-author"
        reviewer = ('\nif prompt.startswith("Bound review inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        partial = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                   ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                   ' call("begin-edit", "source.txt")\n'
                   ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                   ' for e in [{"type":"thread.started","thread_id":"first-writer"},'
                   '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                   '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                   ' sys.exit(0)\n'
                   'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                   'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        script = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer)
        script = script.replace('call("begin-edit", "source.txt")\n', partial + 'call("begin-edit", "source.txt")\n', 1)
        self.executable.write_text(script)
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 300
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertTrue(inherited.exists())
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertIn("-retry-1", events[-4][2]["implementation_phase_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_runs_author_review_and_gates_from_ready(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual("writer-id", events[-4][2]["original_agent_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.meta["description"] = "different original request"
        self.save("run.json", self.meta)
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_controller_repairs_review_finding_and_runs_fresh_review(self):
        self.exercise_controller_review_repair(partial=False)

    def test_controller_retries_partial_review_repair_and_runs_fresh_review(self):
        self.exercise_controller_review_repair(partial=True)

    def test_controller_repairs_failed_gate_and_repeats_review_and_gates(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_gate_repair_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c",
            "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        repair_code = "\n".join(gate_repair_script("gate-repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound gate repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["reviewed", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 0, 2), (events[-1][2]["gate_fix_count"], events[-1][2]["review_fix_count"],
                                    events[-1][2]["latest_review_round"]))
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_repairs_failed_pre_review_before_independent_review(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_gate_repair_required=True)
        self.c["author_rotation"] = "capsule"
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        repair_code = "\n".join(gate_repair_script("pre-review-repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound gate repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["implemented", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 1), (events[-1][2]["gate_fix_count"], events[-1][2]["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_stop_and_resume_preserves_active_author_edits(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=False)

    def test_controller_stop_after_author_handoff_resumes_without_repeating_author(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=True)

    def test_controller_reobserves_interrupted_author_dispatch_without_duplicate(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=False,
                                                                               interrupted_dispatch=True)

    def test_controller_resumes_confirmed_author_failure_within_original_budget(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=True,
                                                                               technical_failure=True)

    def test_controller_does_not_retry_author_after_budget_exhaustion(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=False,
                                                                               technical_failure=True, technical_limit=0)

    def test_controller_resumes_author_scope_reconciliation_with_original_baselines(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=True,
                                                                               scope_failure=True)

    def test_controller_reports_exhausted_author_scope_reconciliation_budget(self):
        self.exercise_controller_stop_and_resume_preserves_active_author_edits(stop_after_handoff=False,
                                                                               scope_failure=True, scope_limit=0)

    def exercise_controller_stop_and_resume_preserves_active_author_edits(self, *, stop_after_handoff,
                                                                          interrupted_dispatch=False,
                                                                          technical_failure=False, technical_limit=1,
                                                                          scope_failure=False, scope_limit=1):
        exhausted = (technical_failure and technical_limit == 0) or (scope_failure and scope_limit == 0)
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        if technical_failure:
            self.c["autonomy"]["technical_retries"] = technical_limit
        if scope_failure:
            self.c["telemetry_policy"].update(non_git_inventory_required=True, agent_repair_required=True,
                agent_gate_repair_required=True, agent_checker_required=True, agent_plan_gap_required=True)
            self.c["autonomy"].update(technical_retries=0, scope_reconciliation_retries=scope_limit)
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        if scope_failure:
            descriptor = schedule.setup.descriptor_path(Path(self.contract), "api")
            descriptor.parent.mkdir(parents=True, exist_ok=True)
            descriptor.write_text(json.dumps({"schema_version": 1, "run_id": self.run.name, "repo": "api",
                "contract_sha256": workflow.sha(self.contract), "scope": ["source.txt"],
                "source_scope": ["source.txt"], "excludes": []}))
            initialized = schedule.setup.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                 verify_models=False)
            self.assertEqual("initialized", initialized["status"], initialized)
            event = workflow.history(self.run / "api")[-1][2]
            self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
            proof = self.evidence("env.runtime", "static")
            preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
            self.move("ready", preflight_path=preflight)
        else:
            self.ready()
        baselines = {str(path.relative_to(self.base)): path.read_bytes() for path in self.base.rglob("*") if path.is_file()}
        body = json.loads(Path(self.review()).read_text())
        if scope_failure:
            body["coverage"]["read"].append("new-file.txt")
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "author-edited", self.project / "release-author"
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        pause = ('import time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
                 'release=pathlib.Path(' + repr(str(release)) + ')\nfirst=not marker.exists()\nmarker.touch()\n'
                 'while not release.exists(): time.sleep(.02)\n')
        if technical_failure:
            pause += ('if first:\n'
                      '    for e in [{"type":"thread.started","thread_id":"writer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":"invalid"}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        if scope_failure:
            pause += ('if first:\n'
                      '    (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                      'else:\n'
                      '    call("adopt-edit", "new-file.txt")\n')
        code = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer)
        if scope_failure:
            code = code.replace('call("scope-check")\n', 'if not first: call("scope-check")\n')
        self.executable.write_text(code.replace('rows = evidence / "rows.json"', pause + 'rows = evidence / "rows.json"'))
        args = (self.project, self.contract, "codex", str(self.executable))
        started = supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        self.addCleanup(release.touch)
        deadline = time.monotonic() + 40
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        deadline = time.monotonic() + 30
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "stopped" or outcome.get("recorded_status") == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", outcome.get("recorded_status", outcome["status"]), outcome)
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        if interrupted_dispatch:
            status_path = self.run / "operations" / "supervisor-status.json"
            saved = json.loads(status_path.read_text())
            previous = saved["last_result"]
            marker = {"status": "uncertain", "stage": "implementation", "repo": previous["repo"],
                      "phase_id": previous["phase_id"], "deadline_at": previous["deadline_at"],
                      "observation_only": True, "observation": {"status": "unavailable", "possibly_live": True},
                      "reconciliation_required": True, "next_action": "observe",
                      "reason": "Author dispatch was interrupted; evidence requires reconciliation"}
            status_path.write_text(json.dumps(marker))
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "resume",
                   "--contract", self.contract, "--contract-sha256", workflow.sha(self.contract),
                   "--controller-config-sha256", started["controller_config_sha256"],
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        status_command = list(command)
        status_command[4] = "status"
        status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
        self.assertEqual(0, status.returncode, status.stderr)
        diagnosis = json.loads(status.stdout)["diagnosis"]
        self.assertEqual("resume", diagnosis["next_action"], diagnosis)
        def resume_call():
            return subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
        if interrupted_dispatch:
            with ThreadPoolExecutor(max_workers=2) as pool:
                completions = list(pool.map(lambda _: resume_call(), range(2)))
        else:
            completions = [resume_call()]
        for completed in completions:
            self.assertEqual(0, completed.returncode, completed.stderr)
            resumed = json.loads(completed.stdout)
            self.assertEqual("running", resumed["status"], resumed)
        release.touch()
        if stop_after_handoff:
            status_path = self.run / "operations" / "supervisor-status.json"
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                saved = json.loads(status_path.read_text())
                if saved.get("stage") == "implementation-handoff":
                    break
                time.sleep(.02)
            else:
                self.fail("Controller did not publish the confirmed author handoff")
            self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                stopped = supervisor.status(self.contract)
                if stopped.get("status") == "stopped" or stopped.get("recorded_status") == "stopped":
                    break
                time.sleep(.05)
            else:
                self.fail("Controller did not stop after the author handoff")
            completed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, completed.returncode, completed.stderr)
            resumed = json.loads(completed.stdout)
            self.assertEqual("running", resumed["status"], resumed)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if exhausted:
                checked = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, checked.returncode, checked.stderr)
                outcome = json.loads(checked.stdout)
                if outcome.get("recorded_status") == "blocked" and outcome["status"] == "uncertain":
                    self.fail(f"Bound author failure could not be reobserved: {outcome}")
            else:
                outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        if exhausted:
            self.assertEqual("implementation", outcome.get("stage"), outcome)
            self.assertEqual("Implementation scope reconciliation retries exhausted" if scope_failure else
                             "Implementation technical retries exhausted", outcome.get("reason"), outcome)
            self.assertEqual({"used": 0, "limit": 0, "remaining": 0},
                             outcome["diagnosis"]["budgets"]["scope_reconciliation_retries" if scope_failure else
                                                             "technical_retries"])
            self.assertEqual("inspect-evidence", outcome["diagnosis"]["next_action"])
            if scope_failure:
                self.assertEqual(["new-file.txt"], outcome["diagnosis"]["evidence"]["unregistered_paths"])
                self.assertTrue(outcome["diagnosis"]["evidence"]["diagnostic"]["inventory"]["sha256"])
        elif scope_failure:
            self.assertEqual("assessment", outcome.get("stage"), outcome)
            self.assertEqual("gates-passed", outcome.get("lifecycle_status"), outcome)
        else:
            self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertEqual(2 if (scope_failure and scope_limit) or (technical_failure and technical_limit) else 1,
                         len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
        after_baselines = {str(path.relative_to(self.base)): path.read_bytes()
                           for path in self.base.rglob("*") if path.is_file()}
        self.assertTrue(all(after_baselines.get(name) == content for name, content in baselines.items()))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_verified_fix_is_certified_and_reconciled_after_resume(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        deadline = time.monotonic() + 40
        outcome = {}
        while time.monotonic() < deadline:
            outcome = self.step()
            if outcome["status"] == "gates-passed":
                break
            self.assertNotEqual("blocked", outcome["status"], outcome)
            time.sleep(.02)
        self.assertEqual("gates-passed", outcome["status"])
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "the assertion exercises the original null scenario",
                       "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        first = self.step()
        self.assertEqual("completed", first["status"])
        self.assertTrue(Path(first["certificate_path"]).is_file())
        self.assertEqual(first, self.step(now=self.now + timedelta(days=2)))
        self.source.write_text("changed after certification\n")
        with self.assertRaises(ValueError):
            self.step(now=self.now + timedelta(days=2))

    def test_run_cli_controls_detached_controller_across_processes(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "cli-agent-started", self.project / "cli-release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        def cli(command, *extra):
            result = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                     command, "--contract", self.contract, *extra], cwd=self.project,
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)
        self.assertEqual("not-started", cli("status")["status"])
        started_controller = cli("start", "--host", "codex", "--executable", str(self.executable))
        self.assertEqual("running", started_controller["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(started.exists())
        self.assertEqual("running", cli("resume")["status"])
        self.assertIn(cli("stop")["status"], {"stopping", "not-running"})
        deadline = time.monotonic() + 60
        result = {}
        while time.monotonic() < deadline:
            result = cli("status")
            if result.get("recorded_status", result["status"]) == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", result.get("recorded_status", result["status"]), result)
        release.touch()
        unbound = cli("resume")
        self.assertEqual("uncertain", unbound["status"], unbound)
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        resumed = cli("resume", "--contract-sha256", workflow.sha(self.contract),
                      "--controller-config-sha256", started_controller["controller_config_sha256"],
                      "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy))
        self.assertEqual("running", resumed["status"], resumed)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = cli("status")
            if result["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("stage"), result)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_detached_supervisor_stops_and_resumes_without_repeating_active_review(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        started_controller = supervisor.start(*args)
        self.assertEqual("running", started_controller["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        operations = self.run / "operations"
        original_operation = {}
        for suffix in ("-intent.json", "-process.json", "-worker-request.json"):
            matches = list(operations.glob("auto-review-*" + suffix))
            self.assertEqual(1, len(matches), matches)
            original_operation[matches[0]] = matches[0].read_bytes()
        with self.assertRaisesRegex(ValueError, "already running"):
            supervisor.start(*args)
        lock_path = self.run / "operations/supervisor.lock"
        saved_lock = lock_path.with_name("supervisor-original.lock")
        lock_path.rename(saved_lock)
        lock_path.touch(mode=0o600)
        try:
            self.assertEqual("uncertain", supervisor.status(self.contract)["status"])
            # A concurrent control operation can reject start before it reaches the replaced lock.
            try:
                result = supervisor.start(*args)
            except ValueError as error:
                self.assertIn("already running", str(error))
            else:
                self.assertEqual("uncertain", result["status"])
        finally:
            lock_path.unlink()
            saved_lock.rename(lock_path)
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        again = supervisor.stop(self.contract)["status"]
        self.assertIn(again, {"stopping", "not-running"})
        deadline = time.monotonic() + 60
        observed = {}
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed.get("recorded_status", observed["status"]) == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", observed.get("recorded_status", observed["status"]), observed)
        stopped = observed["last_result"] if observed["status"] == "uncertain" else observed
        self.assertEqual("review", stopped["last_result"]["stage"])
        self.assertTrue(stopped["last_result"]["phase_id"].startswith("auto-review-"))
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])
        backup = self.executable.with_name("saved-host")
        self.executable.rename(backup)
        self.addCleanup(lambda: backup.rename(self.executable) if backup.exists() else None)
        release.touch()
        unbound = supervisor.start(*args)
        self.assertEqual("uncertain", unbound["status"], unbound)
        self.assertEqual("observe", unbound["next_action"])
        self.assertTrue(all(path.read_bytes() == data for path, data in original_operation.items()))
        self.assertEqual("running", supervisor.start(*args, expected_contract_sha256=workflow.sha(self.contract),
            expected_config_sha256=started_controller["controller_config_sha256"])["status"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("gates-passed", observed["stage"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertTrue(all(path.read_bytes() == data for path, data in original_operation.items()))
        for suffix in ("-intent.json", "-process.json", "-worker-request.json"):
            self.assertEqual(1, len(list(operations.glob("auto-review-*" + suffix))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_bound_resume_rejoins_stopped_reviewer_without_duplicate(self):
        self.exercise_bound_resume_reviewer(stop_after_handoff=False)

    def test_bound_resume_after_reviewer_handoff_without_duplicate(self):
        self.exercise_bound_resume_reviewer(stop_after_handoff=True)

    def test_bound_resume_retries_confirmed_reviewer_failure_within_original_budget(self):
        self.exercise_bound_resume_reviewer(stop_after_handoff=True, technical_failure=True)

    def test_bound_resume_does_not_retry_reviewer_when_technical_budget_is_exhausted(self):
        self.exercise_bound_resume_reviewer(stop_after_handoff=False, technical_failure=True, technical_limit=0)

    def test_bound_status_verifies_exhausted_reviewer_retry_history(self):
        self.exercise_bound_resume_reviewer(stop_after_handoff=False, technical_failure="all", technical_limit=1)

    def exercise_bound_resume_reviewer(self, *, stop_after_handoff, technical_failure=False, technical_limit=1):
        exhausted = technical_failure == "all" or (technical_failure and technical_limit == 0)
        if technical_failure:
            self.c["autonomy"]["technical_retries"] = technical_limit
            self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "review-started", self.project / "review-release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(marker)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nfirst=not marker.exists()\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        if technical_failure:
            code = code.replace("for e in [", ("answer='invalid response'\n" if technical_failure == "all" else
                                               "if first: answer='invalid response'\n") + "for e in [")
        self.executable.write_text(code)
        started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.addCleanup(supervisor.stop, self.contract)
        limit = time.monotonic() + 120
        while not marker.exists() and time.monotonic() < limit:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        while time.monotonic() < limit:
            outcome = supervisor.status(self.contract)
            if outcome.get("recorded_status", outcome["status"]) == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", outcome.get("recorded_status", outcome["status"]), outcome)
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "resume",
                   "--contract", self.contract, "--contract-sha256", workflow.sha(self.contract),
                   "--controller-config-sha256", started["controller_config_sha256"],
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        status_command = list(command)
        status_command[4] = "status"
        status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
        self.assertEqual(0, status.returncode, status.stderr)
        diagnosis = json.loads(status.stdout)["diagnosis"]
        self.assertEqual("resume", diagnosis["next_action"], diagnosis)
        def resume_call():
            return subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
        with ThreadPoolExecutor(max_workers=2) as pool:
            completions = list(pool.map(lambda _: resume_call(), range(2)))
        for completed in completions:
            self.assertEqual(0, completed.returncode, completed.stderr)
            resumed = json.loads(completed.stdout)
            self.assertEqual("running", resumed["status"], resumed)
        release.touch()
        if stop_after_handoff:
            status_path = self.run / "operations" / "supervisor-status.json"
            limit = time.monotonic() + 120
            while time.monotonic() < limit:
                saved = json.loads(status_path.read_text())
                if saved.get("stage") == "review-handoff":
                    break
                time.sleep(.02)
            else:
                self.fail("Controller did not publish the confirmed reviewer handoff")
            self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            while time.monotonic() < limit:
                outcome = supervisor.status(self.contract)
                if outcome.get("recorded_status", outcome["status"]) == "stopped":
                    break
                time.sleep(.05)
            self.assertEqual("stopped", outcome.get("recorded_status", outcome["status"]), outcome)
            status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, status.returncode, status.stderr)
            diagnosis = json.loads(status.stdout)["diagnosis"]
            self.assertEqual("resume", diagnosis["next_action"], diagnosis)
            completed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, completed.returncode, completed.stderr)
            self.assertEqual("running", json.loads(completed.stdout)["status"], completed.stdout)
        limit = time.monotonic() + 180
        while time.monotonic() < limit:
            if exhausted:
                checked = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, checked.returncode, checked.stderr)
                outcome = json.loads(checked.stdout)
                if outcome.get("recorded_status") == "blocked" and outcome["status"] == "uncertain":
                    self.fail(f"Bound reviewer failure could not be reobserved: {outcome}")
            else:
                outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        if exhausted:
            self.assertEqual("review", outcome.get("stage"), outcome)
            self.assertEqual("Review technical retries exhausted", outcome.get("reason"), outcome)
            self.assertEqual((technical_limit, technical_limit),
                             (outcome.get("technical_retries_used"), outcome.get("technical_retries_limit")))
            self.assertEqual({"used": technical_limit, "limit": technical_limit, "remaining": 0},
                             outcome["diagnosis"]["budgets"]["technical_retries"])
            self.assertEqual("inspect-evidence", outcome["diagnosis"]["next_action"])
        else:
            self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertEqual(2 if technical_failure and technical_limit else 1,
                         len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_crash_is_detected_and_resume_reuses_active_review(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        process = supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        os.kill(process["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 120
        observed = {}
        attempts = self.run / "operations/controller-recovery"
        interrupted = []
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "interrupted":
                interrupted.append(observed)
            if list(attempts.glob("*/attempt-1.json")) and observed["status"] == "running":
                break
            time.sleep(.05)
        self.assertEqual("running", observed["status"], observed)
        self.assertEqual([], interrupted)
        self.assertTrue(list(attempts.glob("*/attempt-1.json")))
        release.touch()
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("gates-passed", observed["stage"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_stop_during_controller_restart_preserves_crash_budget(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        process = supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(started.exists())
        os.kill(process["pid"], signal.SIGKILL)
        operations = self.run / "operations"
        while not list(operations.glob("supervisor-restart-" + "[0-9a-f]" * 32 + ".json")) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(list(operations.glob("supervisor-restart-" + "[0-9a-f]" * 32 + ".json")))
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        status = {}
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("recorded_status", status.get("status")) == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", status.get("recorded_status", status.get("status")), status)
        if status.get("status") == "uncertain":
            self.assertTrue(status.get("reconciliation_required"), status)
            self.assertEqual("observe", status.get("next_action"), status)
        attempts = list((operations / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(1, len(attempts))
        first_attempt = attempts[0]
        first_bytes = first_attempt.read_bytes()
        first_record = json.loads(first_bytes)
        resumed = supervisor.start(*args, expected_contract_sha256=workflow.sha(self.contract),
                                   expected_config_sha256=process["controller_config_sha256"])
        self.assertEqual("running", resumed["status"])
        self.assertEqual(process["deadline_at"], resumed["deadline_at"])
        self.assertEqual(process["controller_config_sha256"], resumed["controller_config_sha256"])
        guard_started = False
        while time.monotonic() < deadline:
            state = supervisor.status(self.contract)
            guard_started = state.get("status") == "running" and state.get("last_result", {}).get("status") == "running"
            if guard_started:
                break
            time.sleep(.05)
        self.assertTrue(guard_started)
        os.kill(resumed["pid"], signal.SIGKILL)
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("recorded_status", status.get("status")) == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", status.get("recorded_status", status.get("status")), status)
        if status.get("status") == "uncertain":
            self.assertTrue(status.get("reconciliation_required"), status)
            self.assertEqual("observe", status.get("next_action"), status)
        terminal = status["last_result"] if status.get("status") == "uncertain" else status
        self.assertEqual("Detached controller exited unexpectedly", terminal.get("reason"))
        attempts = sorted((operations / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual([first_attempt, first_attempt.with_name("attempt-2.json")], attempts)
        self.assertEqual(first_bytes, first_attempt.read_bytes())
        second_record = json.loads(attempts[1].read_bytes())
        self.assertEqual(hashlib.sha256(first_bytes).hexdigest(), second_record["previous_sha256"])
        for field in ("anchor", "anchor_sha256", "contract_sha256"):
            self.assertEqual(first_record[field], second_record[field])


if __name__ == "__main__":
    unittest.main()

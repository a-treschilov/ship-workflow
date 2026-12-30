"""Execute isolated scenario observations against initialized lifecycle state."""

import json
import os
import copy
import fcntl
import importlib.util
from pathlib import Path
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import SCRIPT, state, workflow


RUNNER = SCRIPT.with_name("ship_run_checks.py")
OPERATION = SCRIPT.parent.parent / "lib" / "autonomous_scenario_operation.py"
spec = importlib.util.spec_from_file_location("test_scenario_operation", OPERATION)
operation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operation)


class ScenarioProbeRunnerTests(LifecycleFixture, unittest.TestCase):
    def test_scenario_recovery_requires_confirmed_original_operation(self):
        ledger = operation.load("recovery_ledger")
        journal = Mock()
        runtime = Mock()
        identifier = "auto-scenario-" + "a" * 64
        for observed in ({"status": "running"}, {"status": "uncertain"},
                         {"status": "uncertain", "process": {"status": "exited", "deadline_expired": True}},
                         {"status": "finished", "binding_status": "unverified"}):
            with self.subTest(observed=observed):
                journal.inspect_current.return_value = observed
                with self.assertRaises(ledger.UnconfirmedFailedCheck):
                    ledger.require_confirmed_check(self.contract, identifier, journal=journal, runtime=runtime)
        journal.inspect_current.return_value = {"status": "finished"}
        ledger.require_confirmed_check(self.contract, identifier, journal=journal, runtime=runtime)
        journal.inspect_current.return_value = {"status": "uncertain", "process": {"status": "exited"}}
        ledger.require_confirmed_check(self.contract, identifier, journal=journal, runtime=runtime)

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())

    def configure(self, command=None, *, inputs=None, excludes=None, external=None, technical_retries=1,
                  recovery_probe=None, recovery_retries=0):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": technical_retries, "deadline_seconds": 86400}
        self.c["acceptance"]["mode"] = "scenario-probe"
        self.c["acceptance"]["scenario_probes"] = {"api": {
            "argv": command or [sys.executable, "-c", "import sys; print('actual: wrong'); sys.exit(2)"],
            "failure": {"exit_code": 2, "stream": "stdout", "contains": "actual: wrong"}}}
        if recovery_probe is not None:
            self.c["autonomy"]["recovery_retries"] = recovery_retries
            self.c["acceptance"]["scenario_probes"]["api"]["recovery_probe"] = recovery_probe
        if inputs is not None:
            self.c["acceptance"]["scenario_probes"]["api"]["input_paths"] = inputs
        if external is not None:
            self.c["acceptance"]["scenario_probes"]["api"]["external_input_stores"] = external
        if excludes is not None:
            self.c["read_excludes"] = {"api": excludes}
        self.save("contract.json", self.c)
        self.move("initialized")

    def test_historical_contract_keeps_its_previous_optional_fields(self):
        self.c["acceptance"]["scenario_probes"] = {"historical-custom-field": "not this schema"}
        self.save("contract.json", self.c)
        self.assertEqual("improvement", workflow.contract(self.contract)["acceptance"]["mode"])

    def invoke(self, name, boundary="before"):
        output = self.run / "scenario-observations" / "api" / name
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER), "scenario-observe",
                                 "--contract", self.contract, "--repo", "api", "--boundary", boundary,
                                 "--out-dir", str(output)], capture_output=True, text=True, timeout=30)
        return result, output

    def test_observes_real_symptom_and_seals_original_source(self):
        self.configure()
        result, output = self.invoke("attempt-1")
        self.assertEqual(0, result.returncode, result.stderr)
        response = json.loads(result.stdout)
        record = json.loads(Path(response["observation_path"]).read_text())
        self.assertEqual(("reproduced", 2), (record["status"], record["exit_code"]))
        self.assertEqual("null input", record["scenario"])
        self.assertIn("actual: wrong", (output / "stdout.log").read_text())
        self.assertEqual(workflow.sha(record["before_manifest"]), record["artifact_hashes"][record["before_manifest"]])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        again, _ = self.invoke("attempt-1")
        self.assertNotEqual(0, again.returncode)

    def test_worker_task_binds_contract_source_and_exclusive_lock(self):
        self.configure()
        contract, project = Path(self.contract), self.root
        value = operation.workflow.contract(self.contract)
        task = operation.task(project, contract, value, "api", "before", 0)
        self.assertEqual(["exclusive"], [item["mode"] for item in task["locks"]])
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        operation.journal.publish(operations / (task["id"] + "-scenario-task.json"), task)
        operation.preflight(self.contract, task["id"], task["argv"], str(project), None, task["locks"])
        with self.assertRaisesRegex(ValueError, "differs"):
            operation.preflight(self.contract, task["id"], task["argv"] + ["extra"], str(project), None, task["locks"])
        with self.assertRaisesRegex(ValueError, "differs"):
            operation.preflight(self.contract, task["id"], task["argv"], str(project), "input", task["locks"])
        (self.repo / "source.txt").write_text("changed after task")
        with self.assertRaises(ValueError):
            operation.preflight(self.contract, task["id"], task["argv"], str(project), None, task["locks"])

    def test_worker_task_obeys_retry_budget(self):
        self.configure()
        value = operation.workflow.contract(self.contract)
        for attempt in (-1, 2, True):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(ValueError, "retry budget"):
                operation.task(self.root, Path(self.contract), value, "api", "before", attempt)
        first = operation.task(self.root, Path(self.contract), value, "api", "before", 0)
        retry = operation.task(self.root, Path(self.contract), value, "api", "before", 1)
        self.assertNotEqual(first["id"], retry["id"])

    def test_missing_worker_intent_is_not_restarted_without_reconciliation(self):
        self.configure()
        value, contract = operation.workflow.contract(self.contract), Path(self.contract)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        task = operation.task(self.root, contract, value, "api", "before", 0)
        operation.journal.publish(operations / (task["id"] + "-worker-request.json"), {"started": True})
        with patch.object(operation.journal, "start_worker") as start:
            result = operation.advance_initial(self.root, contract, value, datetime.now(timezone.utc) + timedelta(seconds=30))
        self.assertEqual("blocked", result["status"])
        self.assertIn("reconciliation", result["reason"])
        start.assert_not_called()
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_failed_preintent_worker_is_retired_and_retry_is_sealed(self):
        self.configure()
        value, contract, project = operation.workflow.contract(self.contract), Path(self.contract), self.root
        deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        first = operation.task(project, contract, value, "api", "before", 0)
        identifier = first["id"]
        request = {"schema_version": 1, "id": identifier, "argv": first["argv"], "cwd": str(project),
                   "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                   "deadline": deadline.isoformat()}
        operation.journal.publish(operations / (identifier + "-worker-request.json"), request)
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("worker failed before publishing intent\n")
        result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual("running", result["status"], result)
        retired = operations / (identifier + "-scenario-retired.json")
        self.assertTrue(retired.exists())
        with self.assertRaisesRegex(ValueError, "retired"):
            operation.journal.start_worker(operations, identifier, first["argv"], project, locks=first["locks"],
                                           policy_contract=str(contract), deadline=deadline.isoformat())
        project_workflows = project / ".agents/workflows"
        project_workflows.mkdir(parents=True)
        (project_workflows / "ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        result, limit = {"status": "running"}, time.monotonic() + 60
        while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < limit:
            result = operation.advance_initial(project, contract, value, deadline)
            time.sleep(.05)
        self.assertIsNone(result, result)
        selection_path = self.run / "scenario-observations/initial-selection.json"
        selection = json.loads(selection_path.read_text())
        self.assertTrue(selection["observations"]["api"]["phase_id"].endswith("-retry-1"))
        for path in operation.retirement_paths(contract, identifier):
            self.assertEqual(workflow.sha(path), selection["artifact_hashes"][str(path)])
        operation.validate_initial_selection(project, contract, value, historical=True)
        diagnostic.write_text("tampered\n")
        with self.assertRaises(ValueError):
            operation.validate_initial_selection(project, contract, value, historical=True)

    def test_retired_scenario_respects_the_original_retry_budget(self):
        self.configure(technical_retries=0)
        value, contract, project = operation.workflow.contract(self.contract), Path(self.contract), self.root
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        first = operation.task(project, contract, value, "api", "before", 0)
        request = {"schema_version": 1, "id": first["id"], "argv": first["argv"], "cwd": str(project),
                   "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                   "deadline": deadline.isoformat()}
        operation.journal.publish(operations / (first["id"] + "-worker-request.json"), request)
        (operations / (first["id"] + "-worker-stderr")).write_text("pre-intent failure\n")
        self.assertEqual("running", operation.advance_initial(project, contract, value, deadline)["status"])
        result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual("blocked", result["status"])
        self.assertIn("retries exhausted", result["reason"])
        self.assertFalse(list(operations.glob("*-retry-1-scenario-task.json")))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_running_scenario_worker_is_not_retired_or_restarted(self):
        self.configure()
        value, contract, project = operation.workflow.contract(self.contract), Path(self.contract), self.root
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        first = operation.task(project, contract, value, "api", "before", 0)
        request = {"schema_version": 1, "id": first["id"], "argv": first["argv"], "cwd": str(project),
                   "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                   "deadline": deadline.isoformat()}
        operation.journal.publish(operations / (first["id"] + "-worker-request.json"), request)
        (operations / (first["id"] + "-worker-stderr")).write_text("partial diagnostic\n")
        fd = os.open(operations / (first["id"] + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(operation.journal, "start_worker") as start:
                result = operation.advance_initial(project, contract, value, deadline)
            self.assertEqual("running", result["status"])
            self.assertFalse(operation.retirement_paths(contract, first["id"])[0].exists())
            start.assert_not_called()
        finally:
            os.close(fd)

    def test_interrupted_scenario_with_intent_stays_uncertain_without_retry(self):
        self.configure()
        value, contract, project = operation.workflow.contract(self.contract), Path(self.contract), self.root
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        first = operation.task(project, contract, value, "api", "before", 0)
        intent = {"schema_version": 1, "id": first["id"], "argv": first["argv"], "cwd": str(project),
                  "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                  "deadline": deadline.isoformat()}
        operation.journal.publish(operations / (first["id"] + "-intent.json"), intent)
        (operations / (first["id"] + "-worker-stderr")).write_text("interrupted after intent\n")
        with patch.object(operation.journal, "start_worker") as start:
            first_result = operation.advance_initial(project, contract, value, deadline)
            second_result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual("uncertain", first_result["status"])
        self.assertEqual(first_result, second_result)
        self.assertFalse(operation.retirement_paths(contract, first["id"])[0].exists())
        start.assert_not_called()

    def test_finished_scenario_recovers_lost_result_without_reexecution(self):
        self.configure()
        value, contract, project = operation.workflow.contract(self.contract), Path(self.contract), self.root
        project_workflows = project / ".agents/workflows"
        project_workflows.mkdir(parents=True)
        (project_workflows / "ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=60)
        started = operation.advance_initial(project, contract, value, deadline)
        identifier = started["phase_id"]
        limit = time.monotonic() + 45
        observation = operation.journal.inspect(operations, identifier)
        while observation.get("status") == "running" and time.monotonic() < limit:
            time.sleep(.05)
            observation = operation.journal.inspect(operations, identifier)
        self.assertEqual("finished", observation["status"], observation)
        result_path = operations / (identifier + "-result.json")
        result_path.unlink()  # Simulate a crash before result publication in this disposable run.
        process_end = operations / (identifier + "-process-end.json")
        original_end = process_end.read_bytes()
        terminated = json.loads(original_end)
        terminated.update(deadline_expired=True, forced_kill=True)
        process_end.write_text(json.dumps(terminated))
        self.assertEqual("uncertain", operation.advance_initial(project, contract, value, deadline)["status"])
        process_end.write_bytes(original_end)
        stdout = operations / (identifier + "-stdout")
        original_stdout = stdout.read_bytes()
        stdout.write_bytes(original_stdout + b"tampered")
        with self.assertRaises(ValueError):
            operation.advance_initial(project, contract, value, deadline)
        self.assertFalse((self.run / "scenario-observations/initial-selection.json").exists())
        stdout.write_bytes(original_stdout)
        with patch.object(operation.journal, "start_worker") as start:
            self.assertIsNone(operation.advance_initial(project, contract, value, deadline))
        start.assert_not_called()
        selection = json.loads((self.run / "scenario-observations/initial-selection.json").read_text())
        self.assertNotIn(str(result_path), selection["artifact_hashes"])
        for suffix in ("-process.json", "-process-end.json", "-stdout", "-stderr"):
            self.assertIn(str(operations / (identifier + suffix)), selection["artifact_hashes"])
        operation.validate_initial_selection(project, contract, value, historical=True)

    def test_missing_executable_is_unavailable_and_cannot_be_reproduction(self):
        self.configure([str(self.root / "missing-executable")])
        result, _ = self.invoke("missing")
        self.assertEqual(1, result.returncode, result.stderr)
        record = json.loads(Path(json.loads(result.stdout)["observation_path"]).read_text())
        self.assertEqual("unavailable", record["status"])
        self.assertIsNone(record["exit_code"])
        self.assertTrue(record["launch_error"])

    def test_wrong_symptom_does_not_reproduce(self):
        self.configure([sys.executable, "-c", "import sys; print('different'); sys.exit(2)"])
        result, _ = self.invoke("different")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual("unexpected-failure", json.loads(result.stdout)["status"])

    def test_source_mutation_does_not_publish_observation(self):
        code = "from pathlib import Path; Path('source.txt').write_text('changed'); print('actual: wrong'); raise SystemExit(2)"
        self.configure([sys.executable, "-c", code])
        result, output = self.invoke("mutating")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((output / "observation.json").exists())

    def test_git_head_change_does_not_publish_observation(self):
        for command in (["git", "init", "-q"], ["git", "config", "user.name", "Fixture"],
                        ["git", "config", "user.email", "fixture@example.invalid"],
                        ["git", "add", "source.txt"], ["git", "commit", "-qm", "initial"]):
            subprocess.run(command, cwd=self.repo, check=True, capture_output=True)
        code = ("import subprocess; subprocess.run(['git','commit','--allow-empty','-qm','changed'], check=True); "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code])
        result, output = self.invoke("changed-head")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((output / "observation.json").exists())

    def test_declared_input_is_snapshotted_and_changing_it_blocks_observation(self):
        dependency = self.root / "fixture.txt"
        dependency.write_text("before")
        code = (f"from pathlib import Path; Path({str(dependency)!r}).write_text('changed'); "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code], inputs=[str(dependency)])
        result, output = self.invoke("changed-input")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("input changed", result.stderr.lower())
        self.assertFalse((output / "observation.json").exists())
        manifest = json.loads((output / "inputs/manifest.json").read_text())
        self.assertEqual("before", Path(manifest[0]["snapshot"]).read_text())

    def test_observation_binds_the_exact_declared_input_snapshot(self):
        dependency = self.root / "fixture.txt"
        dependency.write_text("fixture")
        code = (f"from pathlib import Path; assert Path({str(dependency)!r}).read_text() == 'fixture'; "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code], inputs=[str(dependency)])
        result, output = self.invoke("input-snapshot")
        self.assertEqual(0, result.returncode, result.stderr)
        record = json.loads((output / "observation.json").read_text())
        binding = record["local_input_binding"]
        self.assertEqual(workflow.sha(binding["path"]), binding["sha256"])
        self.assertEqual(binding["sha256"], record["artifact_hashes"][binding["path"]])
        manifest = json.loads(Path(binding["path"]).read_text())
        self.assertEqual(str(dependency), manifest[0]["path"])
        self.assertEqual("fixture", Path(manifest[0]["snapshot"]).read_text())

    def test_probe_cannot_rewrite_its_before_manifest(self):
        before = self.run / "scenario-observations/api/alter-before/before.json"
        code = (f"from pathlib import Path; p=Path({str(before)!r}); p.write_text(p.read_text()+' '); "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code])
        result, output = self.invoke("alter-before")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("source observation changed", result.stderr)
        self.assertFalse((output / "observation.json").exists())

    def test_probe_cannot_rewrite_its_input_snapshot(self):
        dependency = self.root / "fixture.txt"
        dependency.write_text("fixture")
        snapshot = self.run / "scenario-observations/api/alter-snapshot/inputs/0.input"
        code = (f"from pathlib import Path; Path({str(snapshot)!r}).write_text('forged'); "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code], inputs=[str(dependency)])
        result, output = self.invoke("alter-snapshot")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Immutable artifact changed", result.stderr)
        self.assertFalse((output / "observation.json").exists())

    def test_observation_binds_external_store_at_both_boundaries(self):
        store = self.root / "store"
        store.mkdir()
        dependency = store / "fixture.txt"
        dependency.write_text("fixture")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        code = (f"from pathlib import Path; assert Path({str(dependency)!r}).read_text() == 'fixture'; "
                "print('actual: wrong'); raise SystemExit(2)")
        self.configure([sys.executable, "-c", code], inputs=[str(dependency)], external={str(dependency): "data"})
        result, output = self.invoke("external-input")
        self.assertEqual(0, result.returncode, result.stderr)
        record = json.loads((output / "observation.json").read_text())
        before, after = [record["input_bindings"][key] for key in ("before", "after")]
        self.assertEqual(json.loads(Path(before["path"]).read_text())["inputs"],
                         json.loads(Path(after["path"]).read_text())["inputs"])
        for reference in (before, after):
            self.assertEqual(reference["sha256"], record["artifact_hashes"][reference["path"]])

    def test_excluded_probe_input_blocks_before_executing(self):
        secret = self.repo / "secret.txt"
        secret.write_text("private")
        marker = self.root / "must-not-run"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            self.configure(command, inputs=[str(secret)], excludes=["secret.txt"])
        self.assertFalse(marker.exists())

    def test_stale_source_blocks_before_executing(self):
        marker = self.root / "must-not-run"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
        self.configure(command)
        self.source.write_text("changed outside workflow")
        result, output = self.invoke("stale")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(marker.exists())
        self.assertFalse(output.exists())

    def test_output_symlink_cannot_escape_the_run(self):
        marker = self.root / "must-not-run"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
        self.configure(command)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "api").mkdir()
        (self.run / "scenario-observations").symlink_to(outside, target_is_directory=True)
        result, _ = self.invoke("escaped")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("under this run", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse((outside / "api/escaped").exists())

    def prepare_cross_repo(self, *, mutate_dependency=False, initialize_other=True, recovery_probe=None, command=None):
        other = self.root / "other-repo"
        other.mkdir()
        other_source = other / "component.txt"
        other_source.write_text("unchanged")
        self.c["repos"].append("web")
        self.c["repo_paths"]["web"] = str(other)
        self.c["criteria"][0]["repos"] = ["api", "web"]
        for group in ("preflight_checks", "pre_review_checks", "required_gates"):
            self.c[group]["web"] = copy.deepcopy(self.c[group]["api"])
        self.c["required_passes"]["web"] = ["logic"]
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        code = (f"from pathlib import Path; Path({str(other_source)!r}).write_text('changed'); "
                if mutate_dependency else "") + "print('actual: wrong'); raise SystemExit(2)"
        probe = {"argv": command or [sys.executable, "-c", code],
                 "failure": {"exit_code": 2, "stream": "stdout", "contains": "actual: wrong"}}
        if recovery_probe is not None:
            self.c["autonomy"]["recovery_retries"] = 2
            probe["recovery_probe"] = recovery_probe
        self.c["acceptance"].update(mode="scenario-probe", scenario_probes={"api": probe, "web": copy.deepcopy(probe)})
        self.save("contract.json", self.c)
        self.move("initialized")
        if not initialize_other:
            return other_source
        scope = self.save("web-scope.json", ["component.txt"])
        manifest = self.save("web-initial.json", state.capture(other, ["component.txt"]))
        baseline = self.run / "web/baselines"
        state.baseline(other, baseline, "component.txt")
        request = self.save("web-initial-request.json", {"status": "initialized", "source_manifest": manifest,
            "scope_path": scope, "baseline_dir": str(baseline)})
        workflow.transition(self.contract, "web", request, str(self.run / "web/state-1.json"))
        return other_source

    def test_cross_repo_scenario_binds_both_initial_sources(self):
        self.prepare_cross_repo()
        result, _ = self.invoke("cross-repo")
        self.assertEqual(0, result.returncode, result.stderr)
        record = json.loads(Path(json.loads(result.stdout)["observation_path"]).read_text())
        dependency = record["dependencies"]["web"]
        self.assertEqual(workflow.sha(dependency["state_path"]), dependency["state_sha256"])
        for key in ("before_manifest", "after_manifest"):
            self.assertEqual(workflow.sha(dependency[key]), record["artifact_hashes"][dependency[key]])

    def test_cross_repo_source_change_does_not_publish_observation(self):
        self.prepare_cross_repo(mutate_dependency=True)
        result, output = self.invoke("cross-repo-mutating")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((output / "observation.json").exists())

    def test_scenario_recovery_rechecks_every_participant_source(self):
        marker = self.root / "shared-scenario-dependency"
        health = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        code = ("import pathlib,sys; ready=pathlib.Path(" + repr(str(marker)) + ").exists(); "
                "print('actual: wrong' if ready else 'unavailable'); sys.exit(2 if ready else 7)")
        other = self.prepare_cross_repo(recovery_probe={"argv": [sys.executable, "-I", "-B", "-c", health],
                                                        "unavailable_exit_code": 7},
                                        command=[sys.executable, "-I", "-B", "-c", code])
        project, contract = self.root, Path(self.contract)
        (project / ".agents/workflows").mkdir(parents=True)
        (project / ".agents/workflows/ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        (self.run / "operations").mkdir(exist_ok=True)
        value = operation.workflow.contract(self.contract)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        until, result = time.monotonic() + 60, {"status": "running"}
        while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
            result = operation.advance_initial(project, contract, value, deadline)
            time.sleep(.02)
        self.assertEqual("Declared scenario dependency is unavailable", result["reason"], result)
        marker.touch()
        ledger = operation.load("recovery_ledger")
        other.write_text("unrecorded change")
        refused = ledger.recover(self.contract, result["blocker"], "Restored shared dependency")
        self.assertEqual("uncertain", refused["status"], refused)
        self.assertTrue(refused.get("reconciliation_required"), refused)
        self.assertRegex(refused.get("reason", ""), "(?i)(source|input|changed)")
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))
        other.write_text("unchanged")
        while time.monotonic() < until:
            recovery = ledger.recover(self.contract, result["blocker"], "Restored shared dependency")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        result = {"status": "running"}
        while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
            result = operation.advance_initial(project, contract, value, deadline)
            time.sleep(.02)
        self.assertIsNone(result, result)
        selection = json.loads((self.run / "scenario-observations/initial-selection.json").read_text())
        self.assertEqual({"api", "web"}, set(selection["observations"]))
        self.assertIn(recovery["result_path"], selection["artifact_hashes"])

    def test_uninitialized_cross_repo_dependency_blocks_before_probe(self):
        other_source = self.prepare_cross_repo(mutate_dependency=True, initialize_other=False)
        result, output = self.invoke("cross-repo-uninitialized")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("dependency must be initialized", result.stderr)
        self.assertEqual("unchanged", other_source.read_text())
        self.assertFalse((output / "observation.json").exists())

    def test_before_observation_does_not_authorize_edits(self):
        self.configure()
        result, _ = self.invoke("before")
        self.assertEqual(0, result.returncode, result.stderr)
        proof = self.evidence("env.runtime", "static")
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        with self.assertRaises((ValueError, OSError)):
            self.move("ready", preflight_path=report)

    def test_diagnostic_observation_cannot_be_used_as_acceptance(self):
        self.configure()
        proof = self.evidence("fix.ac-1")
        assessment = self.save("unbound-assessment.json", self.artifact(producer="orchestrator",
            requirements_match=True, criteria=[{"criterion_id": "fix.ac-1", "implementation": "met",
                "verification": "verified", "reason": "fixture", "evidence_paths": [proof]}]))
        value = workflow.contract(self.contract)
        initial = workflow.manifest(value, "api", workflow.history(self.run / "api")[-1][2]["source_manifest"])
        with self.assertRaises(ValueError):
            workflow.assessment(value, "api", assessment, initial, initial)

    def test_after_observation_cannot_run_on_initial_source(self):
        self.configure()
        result, output = self.invoke("too-early", "after")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("current source state", result.stderr)
        self.assertFalse(output.exists())

    def test_worker_task_locks_every_scenario_repository_before_dispatch(self):
        self.prepare_cross_repo()
        value = operation.workflow.contract(self.contract)
        task = operation.task(self.root, Path(self.contract), value, "api", "before", 0)
        self.assertEqual({"api", "web"}, set(task["states"]))
        self.assertEqual(["exclusive", "exclusive"], [item["mode"] for item in task["locks"]])
        (self.root / "other-repo/component.txt").write_text("changed")
        with self.assertRaises(ValueError):
            operation.task(self.root, Path(self.contract), value, "api", "before", 0)

    def test_journaled_cross_repo_observation_binds_both_sources(self):
        self.prepare_cross_repo()
        project = self.root / "cross-repo-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value = operation.workflow.contract(self.contract)
        task = operation.task(project, Path(self.contract), value, "api", "before", 0)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        operation.journal.publish(operations / (task["id"] + "-scenario-task.json"), task)
        result = operation.journal.execute(operations, task["id"], task["argv"], project,
                                           locks=task["locks"], policy_contract=self.contract)
        self.assertEqual(("finished", 0), (result["status"], result["result"]["exit_code"]))
        observed = operation.validate_finished(project, Path(self.contract), value, task)
        self.assertEqual(task["states"]["web"]["state_sha256"], observed["dependencies"]["web"]["state_sha256"])
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        next_step = operation.advance_initial(project, Path(self.contract), value, deadline)
        self.assertEqual(("running", "web"), (next_step["status"], next_step["repo"]))
        limit = time.monotonic() + 25
        while next_step is not None and next_step.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            next_step = operation.advance_initial(project, Path(self.contract), value, deadline)
        self.assertIsNone(next_step)
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("initialized", workflow.history(self.run / "web")[-1][2]["status"])
        (self.root / "other-repo/component.txt").write_text("stale")
        with self.assertRaises(ValueError):
            operation.validate_finished(project, Path(self.contract), value, task)

    def test_observation_runs_through_installed_cli(self):
        self.configure()
        project = self.root / "installed-project"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        output = self.run / "scenario-observations/api/installed"
        result = subprocess.run([sys.executable, "-I", "-B",
            ".agents/workflows/ship-fix/scripts/ship_run_checks.py", "scenario-observe",
            "--contract", self.contract, "--repo", "api", "--boundary", "before", "--out-dir", str(output)],
            cwd=project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("reproduced", json.loads(result.stdout)["status"])
        self.assertTrue((output / "observation.json").is_file())

    def test_installed_observation_executes_under_the_operation_journal(self):
        dependency = self.root / "worker-input.txt"
        dependency.write_text("original")
        store = self.root / "worker-store"
        store.mkdir()
        external = store / "input.txt"
        external.write_text("external original")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.configure(inputs=[str(dependency), str(external)], external={str(external): "data"})
        project = self.root / "installed-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value = operation.workflow.contract(self.contract)
        task = operation.task(project, Path(self.contract), value, "api", "before", 0)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        operation.journal.publish(operations / (task["id"] + "-scenario-task.json"), task)
        result = operation.journal.execute(operations, task["id"], task["argv"], project,
                                           locks=task["locks"], policy_contract=self.contract)
        self.assertEqual("finished", result["status"])
        self.assertEqual(0, result["result"]["exit_code"])
        record = json.loads((self.run / "scenario-observations/api" / task["id"] / "observation.json").read_text())
        self.assertEqual("reproduced", record["status"])
        self.assertEqual(record, operation.validate_finished(project, Path(self.contract), value, task))
        dependency.write_text("stale")
        with self.assertRaises(ValueError):
            operation.validate_finished(project, Path(self.contract), value, task)
        self.assertEqual(record, operation.validate_finished(project, Path(self.contract), value, task, historical=True))
        dependency.write_text("original")
        external.write_text("external stale")
        with self.assertRaisesRegex(ValueError, "external input is stale"):
            operation.validate_finished(project, Path(self.contract), value, task)
        self.assertEqual(record, operation.validate_finished(project, Path(self.contract), value, task, historical=True))
        external.write_text("external original")
        self.assertEqual(result, operation.journal.execute(operations, task["id"], task["argv"], project,
                                                          locks=task["locks"], policy_contract=self.contract))
        record_path = self.run / "scenario-observations/api" / task["id"] / "observation.json"
        original = record_path.read_bytes()
        record_path.write_text(json.dumps({**record, "scenario": "forged"}))
        with self.assertRaisesRegex(ValueError, "worker output"):
            operation.validate_finished(project, Path(self.contract), value, task)
        record_path.write_bytes(original)
        Path(record["stdout_log"]).write_text("forged symptom")
        with self.assertRaises(ValueError):
            operation.validate_finished(project, Path(self.contract), value, task)

    def test_controller_starts_and_reconciles_initial_scenario_before_preflight(self):
        self.configure()
        project = self.root / "controller-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value, contract = operation.workflow.contract(self.contract), Path(self.contract)
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual(("running", "scenario-before"), (result["status"], result["stage"]))
        limit = time.monotonic() + 25
        while result is not None and result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = operation.advance_initial(project, contract, value, deadline)
        self.assertIsNone(result)
        self.assertIsNone(operation.advance_initial(project, contract, value, deadline))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        selection_path = self.run / "scenario-observations/initial-selection.json"
        selection = json.loads(selection_path.read_text())
        self.assertEqual({"api"}, set(selection["observations"]))
        observation = selection["observations"]["api"]
        self.assertEqual(observation["observation_sha256"], selection["artifact_hashes"][observation["observation_path"]])
        operation.workflow.check_seals(selection["artifact_hashes"], value)
        validated = operation.validate_initial_selection(project, contract, value, historical=True)
        self.assertIn(str(selection_path), validated)
        source_file = self.repo / "source.txt"
        original_source = source_file.read_text()
        source_file.write_text("edited after reproduction")
        self.assertIn(str(selection_path), operation.validate_initial_selection(project, contract, value, historical=True))
        with self.assertRaises(ValueError):
            operation.validate_initial_selection(project, contract, value)
        source_file.write_text(original_source)
        original_selection = selection_path.read_bytes()
        incomplete = copy.deepcopy(selection)
        del incomplete["artifact_hashes"][observation["observation_path"]]
        selection_path.write_text(json.dumps(incomplete))
        with self.assertRaisesRegex(ValueError, "fully sealed"):
            operation.validate_initial_selection(project, contract, value, historical=True)
        selection_path.write_bytes(original_selection)
        log_path = self.run / "scenario-observations/api" / observation["phase_id"] / "stdout.log"
        original_log = log_path.read_bytes()
        log_path.write_text("forged")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            operation.validate_initial_selection(project, contract, value, historical=True)
        log_path.write_bytes(original_log)
        proof = self.evidence("env.runtime", "static")
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=report)
        ready = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(selection["artifact_hashes"], {path: ready["artifact_hashes"][path]
                                                         for path in selection["artifact_hashes"]})
        self.assertEqual(workflow.sha(selection_path), ready["artifact_hashes"][str(selection_path)])
        workflow.validate_history(self.contract, "api")
        self.assertIsNone(operation.advance_initial(project, contract, value, deadline))
        source_file.write_text("corrected source")
        workflow.validate_history(self.contract, "api")
        self.assertIn(str(selection_path), operation.validate_contract_selection(value))
        source_file.write_text(original_source)
        selection_path.write_text(json.dumps({**selection, "scenario": "forged"}))
        with self.assertRaises(ValueError):
            operation.advance_initial(project, contract, value, deadline)
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_controller_blocks_unavailable_probe_without_retry_or_edits(self):
        self.configure([str(self.root / "missing-program")])
        project = self.root / "missing-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value, contract = operation.workflow.contract(self.contract), Path(self.contract)
        (self.run / "operations").mkdir(exist_ok=True)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual("running", result["status"])
        limit = time.monotonic() + 25
        while result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = operation.advance_initial(project, contract, value, deadline)
        self.assertEqual(("blocked", "unavailable"), (result["status"], result["observation"]))
        self.assertEqual(result, operation.advance_initial(project, contract, value, deadline))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_scenario_dependency_recovery_rechecks_and_seals_initial_observation(self):
        marker = self.root / "scenario-dependency-ready"
        health = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        scenario = ("import pathlib,sys; ready=pathlib.Path(" + repr(str(marker)) + ").exists(); "
                    "print('actual: wrong' if ready else 'dependency unavailable'); sys.exit(2 if ready else 7)")
        self.configure([sys.executable, "-I", "-B", "-c", scenario], technical_retries=1,
                       recovery_probe={"argv": [sys.executable, "-I", "-B", "-c", health],
                                       "unavailable_exit_code": 7}, recovery_retries=2)
        project, contract = self.root, Path(self.contract)
        (project / ".agents/workflows").mkdir(parents=True)
        (project / ".agents/workflows/ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        (self.run / "operations").mkdir(exist_ok=True)
        value = operation.workflow.contract(self.contract)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        first = operation.task(project, contract, value, "api", "before", 0)
        request = {"schema_version": 1, "id": first["id"], "argv": first["argv"], "cwd": str(project),
                   "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                   "deadline": deadline.isoformat()}
        operation.journal.publish(self.run / "operations" / (first["id"] + "-worker-request.json"), request)
        (self.run / "operations" / (first["id"] + "-worker-stderr")).write_text("failed before intent")
        until = time.monotonic() + 60
        result = {"status": "running"}
        while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
            result = operation.advance_initial(project, contract, value, deadline)
            time.sleep(.02)
        self.assertEqual("Declared scenario dependency is unavailable", result["reason"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"))
        marker.touch()
        ledger = operation.load("recovery_ledger")
        while time.monotonic() < until:
            recovery = ledger.recover(self.contract, result["blocker"], "Restored scenario dependency")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        result = {"status": "running"}
        while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
            result = operation.advance_initial(project, contract, value, deadline)
            time.sleep(.02)
        self.assertIsNone(result, result)
        selection_path = self.run / "scenario-observations/initial-selection.json"
        selection = json.loads(selection_path.read_text())
        self.assertTrue(selection["observations"]["api"]["phase_id"].endswith("-retry-2"))
        self.assertIn(recovery["result_path"], selection["artifact_hashes"])
        self.assertIn(str(operation.retirement_paths(contract, first["id"])[0]), selection["artifact_hashes"])
        operation.validate_initial_selection(project, contract, value, historical=True)
        proof = self.evidence("env.runtime", "static")
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=report)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        Path(recovery["result_path"]).write_text(Path(recovery["result_path"]).read_text() + " ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_scenario_dependency_recovery_rechecks_final_observation(self):
        marker = self.root / "final-scenario-dependency"
        marker.touch()
        health = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        code = ("import pathlib,sys; ready=pathlib.Path(" + repr(str(marker)) + ").exists(); "
                "before=pathlib.Path('source.txt').read_text().startswith('before'); "
                "print(('actual: wrong' if before else 'actual: correct') if ready else 'dependency unavailable'); "
                "sys.exit((2 if before else 0) if ready else 7)")
        self.configure([sys.executable, "-I", "-B", "-c", code], technical_retries=0,
                       recovery_probe={"argv": [sys.executable, "-I", "-B", "-c", health],
                                       "unavailable_exit_code": 7}, recovery_retries=2)
        project, contract = self.root, Path(self.contract)
        (project / ".agents/workflows").mkdir(parents=True)
        (project / ".agents/workflows/ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        (self.run / "operations").mkdir(exist_ok=True)
        value = operation.workflow.contract(self.contract)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        until = time.monotonic() + 60
        def finish(call):
            result = {"status": "running"}
            while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
                result = call()
                time.sleep(.02)
            return result
        self.assertIsNone(finish(lambda: operation.advance_initial(project, contract, value, deadline)))
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[self.evidence("env.runtime", "static")]))
        self.move("ready", preflight_path=report)
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        marker.unlink()
        failed = finish(lambda: operation.advance_final(project, contract, value, "api", deadline))
        self.assertEqual("Declared scenario dependency is unavailable", failed["reason"], failed)
        marker.touch()
        ledger = operation.load("recovery_ledger")
        recovery = finish(lambda: ledger.recover(self.contract, failed["blocker"], "Restored final scenario dependency"))
        self.assertEqual("recorded", recovery["status"], recovery)
        self.assertIsNone(finish(lambda: operation.advance_final(project, contract, value, "api", deadline)))
        saved = operation.select_attempt(project, contract, value, "api", "after", deadline=deadline)
        selection_path = self.run / "scenario-observations/api" / saved["id"] / "final-selection.json"
        selection = json.loads(selection_path.read_text())
        self.assertIn(recovery["result_path"], selection["artifact_hashes"])
        self.assertTrue(saved["id"].endswith("-retry-1"))
        state_path, state_record = workflow.history(self.run / "api")[-1][1:]
        final = workflow.manifest(value, "api", state_record["source_manifest"])
        original = self.source.read_text()
        self.source.write_text("later change")
        self.assertEqual(selection, operation.validate_final_selection_historical(value, "api", str(selection_path),
                                                                                    final, state_path)[0])
        self.source.write_text(original)
        Path(recovery["result_path"]).write_text(Path(recovery["result_path"]).read_text() + " ")
        with self.assertRaises(ValueError):
            operation.validate_final_selection_historical(value, "api", str(selection_path), final, state_path)

    def test_scenario_and_gate_recovery_share_one_run_wide_budget(self):
        scenario_marker, gate_marker = self.root / "scenario-dependency", self.root / "gate-dependency"
        health = lambda path: "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(path)) + ").exists() else 7)"
        scenario = ("import pathlib,sys; ready=pathlib.Path(" + repr(str(scenario_marker)) + ").exists(); "
                    "print('actual: wrong' if ready else 'unavailable'); sys.exit(2 if ready else 7)")
        self.c["required_gates"]["api"][0].pop("command")
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", health(gate_marker)]
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", health(gate_marker)], "unavailable_exit_code": 7}
        self.configure([sys.executable, "-I", "-B", "-c", scenario], technical_retries=0,
                       recovery_probe={"argv": [sys.executable, "-I", "-B", "-c", health(scenario_marker)],
                                       "unavailable_exit_code": 7}, recovery_retries=2)
        project, contract = self.root, Path(self.contract)
        (project / ".agents/workflows").mkdir(parents=True)
        (project / ".agents/workflows/ship-fix").symlink_to(SCRIPT.parent.parent, target_is_directory=True)
        (self.run / "operations").mkdir(exist_ok=True)
        value = operation.workflow.contract(self.contract)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        until = time.monotonic() + 70
        def finish(call):
            result = {"status": "running"}
            while result is not None and result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
                result = call()
                time.sleep(.02)
            return result
        failed_scenario = finish(lambda: operation.advance_initial(project, contract, value, deadline))
        self.assertEqual("Declared scenario dependency is unavailable", failed_scenario["reason"], failed_scenario)
        scenario_marker.touch()
        ledger = operation.load("recovery_ledger")
        first = finish(lambda: ledger.recover(self.contract, failed_scenario["blocker"], "Restored scenario dependency"))
        self.assertEqual(("recorded", 1), (first["status"], first["recovery_retries_used"]))
        self.assertIsNone(finish(lambda: operation.advance_initial(project, contract, value, deadline)))
        operations = self.run / "operations"
        inherited = workflow.with_read_policy(value, ((str(operations), ("scheduler-start.json",)),))
        adapter = operation.load("scenario_recovery_probe")
        guarded = adapter.scenario_module(contract=contract, value=inherited, workflow=operation.workflow,
                                          journal=operation.journal, runtime=operation.runtime)
        retry = operation.task(project, contract, value, "api", "before", 1)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            guarded.prior_retirements(project, contract, inherited, retry)
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[self.evidence("env.runtime", "static")]))
        self.move("ready", preflight_path=report)
        self.implement()
        self.move("reviewed", review_path=self.review())
        failed_gate = finish(lambda: operation.gates.advance(project, contract, "api"))
        self.assertEqual("Declared check dependency is unavailable", failed_gate["reason"], failed_gate)
        gate_marker.touch()
        second = finish(lambda: ledger.recover(self.contract, failed_gate["blocker"], "Restored gate dependency"))
        self.assertEqual(("recorded", 2), (second["status"], second["recovery_retries_used"]))
        result = finish(lambda: operation.gates.advance(project, contract, "api"))
        self.assertEqual("gates-passed", result["status"], result)
        state = workflow.history(self.run / "api")[-1][2]
        self.assertIn(first["result_path"], state["artifact_hashes"])
        self.assertIn(second["result_path"], state["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_final_probe_uses_the_same_scenario_on_corrected_source(self):
        code = ("from pathlib import Path; import sys; "
                "before=Path('source.txt').read_text().startswith('before'); "
                "print('actual: wrong' if before else 'actual: correct'); sys.exit(2 if before else 0)")
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_checker_required": True}
        dependency = self.root / "scenario-input.txt"
        dependency.write_text("fixture input")
        store = self.root / "scenario-store"
        store.mkdir()
        external = store / "input.txt"
        external.write_text("external input")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.configure([sys.executable, "-c", code], inputs=[str(dependency), str(external)],
                       external={str(external): "data"})
        project = self.root / "final-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value, contract = operation.workflow.contract(self.contract), Path(self.contract)
        (self.run / "operations").mkdir(exist_ok=True)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=45)

        def await_step(step):
            outcome = step()
            limit = time.monotonic() + 35
            while outcome is not None and outcome.get("status") == "running" and time.monotonic() < limit:
                time.sleep(0.05)
                outcome = step()
            self.assertIsNone(outcome)

        await_step(lambda: operation.advance_initial(project, contract, value, deadline))
        proof = self.evidence("env.runtime", "static")
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=report)
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        first = operation.task(project, contract, value, "api", "after", 0)
        request = {"schema_version": 1, "id": first["id"], "argv": first["argv"], "cwd": str(project),
                   "stdin_sha256": None, "locks": first["locks"], "policy_contract": str(contract),
                   "deadline": deadline.isoformat()}
        operation.journal.publish(self.run / "operations" / (first["id"] + "-worker-request.json"), request)
        (self.run / "operations" / (first["id"] + "-worker-stderr")).write_text("pre-intent failure\n")
        retired = operation.advance_final(project, contract, value, "api", deadline)
        self.assertEqual("running", retired["status"])
        launched = operation.advance_final(project, contract, value, "api", deadline)
        self.assertEqual("running", launched["status"])
        retry_id = launched["phase_id"]
        observed, limit = operation.journal.inspect(self.run / "operations", retry_id), time.monotonic() + 35
        while observed.get("status") == "running" and time.monotonic() < limit:
            time.sleep(.05)
            observed = operation.journal.inspect(self.run / "operations", retry_id)
        self.assertEqual("finished", observed["status"], observed)
        (self.run / "operations" / (retry_id + "-result.json")).unlink()
        self.assertIsNone(operation.advance_final(project, contract, value, "api", deadline))
        final_path = operation.validate_final_selection_current(project, contract, value, "api")
        final = json.loads(Path(final_path).read_text())
        self.assertTrue(final["phase_id"].endswith("-retry-1"))
        for path in operation.retirement_paths(contract, first["id"]):
            self.assertEqual(workflow.sha(path), final["artifact_hashes"][str(path)])
        original = json.loads(Path(final["initial_selection_path"]).read_text())
        initial_record = json.loads(Path(original["observations"]["api"]["observation_path"]).read_text())
        final_record = json.loads(Path(final["observation_path"]).read_text())
        evidence_path = final["evidence_paths"]["fix.ac-1"]
        evidence = json.loads(Path(evidence_path).read_text())
        self.assertEqual(("reproduced", "observed-success"), (initial_record["status"], final_record["status"]))
        self.assertEqual(initial_record["probe_sha256"], final_record["probe_sha256"])
        self.assertEqual(initial_record["scenario"], final_record["scenario"])
        self.assertEqual(("empirical", "passed", 0), (evidence["kind"], evidence["status"], evidence["exit_code"]))
        final_manifest = workflow.manifest(value, "api", final_record["after_manifest"])
        workflow.proof(value, "api", evidence_path, final_manifest, "fix.ac-1", "orchestrator")
        events = workflow.history(self.run / "api")
        historical, sealed = operation.validate_final_selection_historical(value, "api", final_path,
                                                                             final_manifest, events[-1][1])
        self.assertEqual(final, historical)
        self.assertIn(evidence_path, sealed)
        with self.assertRaisesRegex(ValueError, "[Ff]inal scenario"):
            operation.validate_final_selection_historical(value, "api", final_path, final_manifest, events[0][1])
        checker = operation.load("autonomous_assessment")
        prompt = checker.prompt_for(project, contract, value, "api", events[-1][2], events, "checker-test",
                                    scenario_final=final_path)
        self.assertIn('"SCENARIO_FINAL_SELECTION": ' + json.dumps(final_path), prompt)
        self.assertIn('"SCENARIO_EVIDENCE_PATHS": {"fix.ac-1": ' + json.dumps(evidence_path), prompt)
        self.assertIn("independently assess the same declared scenario", prompt)
        role = project / ".codex/agents/plan-checker.toml"
        role.parent.mkdir(parents=True, exist_ok=True)
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        executable = project / "checker"
        answer = json.dumps({"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
            "implementation": "met", "verification": "verified", "reason": "original scenario passed",
            "evidence_paths": [evidence_path]}]})
        messages = [{"type": "thread.started", "thread_id": "independent-checker"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                    {"type": "turn.completed", "usage": {}}]
        executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor item in '
                              + repr(messages) + ': print(json.dumps(item))\n')
        executable.chmod(0o755)
        result = checker.advance(project, contract, "api", "codex", str(executable), verify_models=False)
        self.assertEqual("running", result["status"])
        with self.assertRaisesRegex(ValueError, "did not use the final scenario evidence"):
            operation.validate_acceptance(value, "api", "unused", {"producer": "checker", "agent_checker_phase_id": result["phase_id"],
                "criteria": [{"criterion_id": "fix.ac-1", "evidence_paths": []}]}, final_manifest)
        limit = time.monotonic() + 35
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < limit:
            result = checker.advance(project, contract, "api", "codex", str(executable), verify_models=False)
            time.sleep(0.05)
        self.assertEqual("verified", result["status"], result)
        phase_id = result["phase_id"]
        checker_start = json.loads((self.run / "telemetry" / (phase_id + "-start.json")).read_text())
        self.assertEqual(workflow.sha(final_path), checker_start["fix_checker_evidence_hashes"][final_path])
        self.assertEqual(workflow.sha(evidence_path), checker_start["fix_checker_evidence_hashes"][evidence_path])
        checker_task = json.loads((self.run / "operations" / (phase_id + "-task.json")).read_text())
        self.assertIn(final_path, checker_task["prompt"])
        gap_path = result["assessment_path"]
        gap = json.loads(Path(gap_path).read_text())
        final_source = workflow.manifest(value, "api", events[-1][2]["source_manifest"])
        self.assertIn(final_path, workflow.agent_assessment_proof(value, "api", gap_path, gap, final_source))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        certificate = self.run / "completion.json"
        complete = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_state.py",
                                   "complete", "--contract", self.contract, "--out", str(certificate)],
                                  cwd=project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, complete.returncode, complete.stderr)
        schedule = operation.load("autonomous_schedule")
        self.assertEqual("completed", schedule.completion_status(contract, value)["status"])
        self.assertEqual("completed", schedule.completion_status(contract, value)["status"])
        dependency.write_text("changed fixture")
        with self.assertRaises(ValueError):
            schedule.completion_status(contract, value)
        dependency.write_text("fixture input")
        external.write_text("changed external input")
        with self.assertRaises(ValueError):
            schedule.completion_status(contract, value)
        external.write_text("external input")
        with self.assertRaises(ValueError):
            schedule.completion_status(contract, value)
        original_final = Path(final_path).read_bytes()
        Path(final_path).write_bytes(original_final + b" ")
        with self.assertRaisesRegex(ValueError, "did not bind the final scenario"):
            workflow.agent_assessment_proof(value, "api", gap_path, gap, final_source)
        with self.assertRaises(ValueError):
            schedule.completion_status(contract, value)
        Path(final_path).write_bytes(original_final)
        original_evidence = Path(evidence_path).read_bytes()
        Path(evidence_path).write_bytes(original_evidence + b" ")
        with self.assertRaisesRegex(ValueError, "did not bind scenario criterion evidence"):
            workflow.agent_assessment_proof(value, "api", gap_path, gap, final_source)
        Path(evidence_path).write_bytes(original_evidence)
        self.source.write_text("changed after final observation")
        with self.assertRaises(ValueError):
            operation.validate_final_selection_current(project, contract, value, "api")
        self.assertEqual(final, operation.validate_final_selection_historical(value, "api", final_path,
                                                                              final_manifest, events[-1][1])[0])

    def test_final_probe_failure_does_not_reach_the_checker(self):
        self.configure()
        project = self.root / "still-failing-worker"
        (project / ".agents").mkdir(parents=True)
        source = Path(__file__).resolve().parents[4]
        install = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                 cwd=project, env={**os.environ, "SHIP_SRC": str(source)},
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(0, install.returncode, install.stderr)
        value, contract = operation.workflow.contract(self.contract), Path(self.contract)
        (self.run / "operations").mkdir(exist_ok=True)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=45)
        result = operation.advance_initial(project, contract, value, deadline)
        limit = time.monotonic() + 35
        while result is not None and result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = operation.advance_initial(project, contract, value, deadline)
        self.assertIsNone(result)
        proof = self.evidence("env.runtime", "static")
        report = self.save("manual-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=report)
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        result = operation.advance_final(project, contract, value, "api", deadline)
        limit = time.monotonic() + 35
        while result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = operation.advance_final(project, contract, value, "api", deadline)
        self.assertEqual(("blocked", "failed"), (result["status"], result["observation"]))
        self.assertEqual("gates-passed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertFalse(list((self.run / "scenario-observations/api" / result["phase_id"]).glob("criterion-*.json")))
        with self.assertRaises((ValueError, OSError)):
            operation.validate_final_selection_current(project, contract, value, "api")

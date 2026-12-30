"""Bind independent whole-repository check attribution to real accepted slices."""

import importlib.util
import fcntl
import hashlib
import json
import os
import signal
import stat
from contextvars import Context
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_autonomous_slice_implementation import (AutonomousSliceImplementationTests, auto, author_script,
                                                   combined_host_script, slice_accept, slice_checks, slice_review, workflow)
from autonomous_gate_repair_fixtures import gate_repair_script


def load(name):
    spec = importlib.util.spec_from_file_location("ship_test_failed_attribution_" + name,
                                                  Path(__file__).resolve().parents[2] / "lib" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_v1_fixture(name, current_module, fixture="failed_check_v1"):
    source = Path(__file__).parent / "fixtures" / fixture / (name + ".py")
    module = ModuleType("ship_test_historical_failed_check_" + name)
    # Historical code resolves its normal collaborators from the current lib;
    # the fixture itself is the unchanged original publisher or reservation.
    module.__file__ = current_module.__file__
    exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
    return module


integration, gates, review = (load(name) for name in ("autonomous_slice_integration", "autonomous_gates", "autonomous_review"))
attribution = load("slice_failed_check_attribution")
proof = load("slice_failed_check_proof")
authorization = load("slice_failed_check_authorization")
reservation = load("slice_failed_check_reservation")
checkpoint = load("slice_failed_check_checkpoint")
dispatch = load("slice_failed_check_dispatch")
failed_phase = load("slice_failed_check_phase")
boundary_lock = load("failed_check_lock")
direct_boundary = load("direct_check_boundary")
schedule = load("autonomous_schedule")


class SliceFailedAttributionTests(AutonomousSliceImplementationTests):
    def test_bound_resume_rejoins_stopped_live_attribution(self):
        self.fail_early = True
        self.prepare_integrated()
        selected = workflow.sha(self.contract)
        binding = attribution.workflow.state.controller_binding.scope(Path(self.contract), (), selected)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
        self.assertEqual("failed", failed["phase_status"], failed)
        self.install_attributor("early.tests")
        entered, release = self.root / "attributor-entered", self.root / "attributor-release"
        executable = self.executable.read_text().replace(
            "import json,sys\n", "import json,sys,pathlib,time\n"
            + f"pathlib.Path({str(entered)!r}).touch()\n"
            + f"while pathlib.Path({str(self.root)!r}).exists() and not pathlib.Path({str(release)!r}).exists(): time.sleep(0.05)\n", 1)
        self.executable.write_text(executable)
        self.addCleanup(lambda: release.touch() if release.parent.exists() else None)
        supervisor = load("autonomous_supervisor")
        deadline = supervisor.schedule.binding(Path(self.contract), workflow.contract(self.contract), datetime.now(timezone.utc))
        with attribution.workflow.state.controller_binding.scope(Path(self.contract), (), selected):
            started = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False,
                                          selected_failed_phase_id=failed["phase_id"])
        self.assertEqual("running", started["status"], started)
        identifier = started["phase_id"]
        until = time.monotonic() + 30
        while not entered.exists() and time.monotonic() < until:
            time.sleep(.05)
        self.assertTrue(entered.exists(), "Attribution worker did not start")
        operations = self.run / "operations"
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        def cleanup_run():
            release.touch()
            supervisor.stop(self.contract)
            until = time.monotonic() + 60
            while time.monotonic() < until:
                held = []
                try:
                    for name in ("supervisor.lock", "supervisor-guard.lock"):
                        descriptor = os.open(operations / name, os.O_RDWR | os.O_NOFOLLOW)
                        held.append(descriptor)
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    observation = attribution.journal.inspect_current(operations, identifier)
                    if observation.get("status") == "finished":
                        self.temp.cleanup()
                        return
                except (OSError, ValueError):
                    pass
                finally:
                    for descriptor in held:
                        os.close(descriptor)
                time.sleep(.1)
            self.temp._finalizer.detach()
            self.fail("Controller or attribution worker did not stop; fixture retained at " + str(self.root))
        self.addCleanup(cleanup_run)
        task = operations / (identifier + "-task.json")
        original_task = task.read_bytes()
        original_history = workflow.history(self.run / "api")
        original_budget = workflow.validate_history(self.contract, "api")["gate_fix_budget"]
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock"):
            (operations / name).touch(mode=0o600)
        controller, control, guard = ((operations / name).stat() for name in
            ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"))
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": self.contract,
                  "contract_sha256": selected, "host": "codex", "executable": str(self.executable),
                  "lock_device": controller.st_dev, "lock_inode": controller.st_ino,
                  "control_device": control.st_dev, "control_inode": control.st_ino,
                  "guard_device": guard.st_dev, "guard_inode": guard.st_ino}
        supervisor.journal.publish(operations / "supervisor-config.json", config)
        supervisor.journal.publish(operations / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard.st_dev, "inode": guard.st_ino})
        previous = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                    "check_stage": "pre-review", "phase_id": identifier, "failed_phase_id": failed["phase_id"],
                    "deadline_at": deadline.isoformat(), "observation_only": True,
                    "observation": {"status": "running", "operation": identifier}}
        supervisor.journal.publish(operations / "supervisor-status.json", {"status": "stopped", "last_result": previous})
        supervisor.journal.publish(operations / "supervisor-stop.json", {"requested": True})
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "resume", "--contract", self.contract,
                   "--contract-sha256", selected, "--controller-config-sha256", workflow.sha(operations / "supervisor-config.json"),
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        status_command = list(command)
        status_command[4] = "status"
        status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertEqual("resume", json.loads(status.stdout)["diagnosis"]["next_action"], status.stdout)
        resumed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertEqual("running", json.loads(resumed.stdout)["status"], resumed.stdout)
        release.touch()
        published = self.run / "api" / "failed-check-attribution" / (identifier + ".json")
        until = time.monotonic() + 120
        while not published.exists() and time.monotonic() < until:
            time.sleep(.1)
        self.assertTrue(published.exists(), "Controller did not publish the original attribution")
        self.assertTrue((self.run / "telemetry" / (identifier + "-end.json")).exists())
        self.assertEqual(original_task, task.read_bytes())
        self.assertEqual([task], list(operations.glob("auto-slice-check-attribution-*-task.json")))
        self.assertEqual(original_history, workflow.history(self.run / "api"))
        self.assertEqual(original_budget, workflow.validate_history(self.contract, "api")["gate_fix_budget"])

    def test_authorization_run_lock_respects_original_deadline(self):
        self.prepare_run()
        deadline = datetime.now(timezone.utc) + timedelta(milliseconds=150)
        def acquire():
            with authorization.run_lock(self.contract, "api", deadline, workflow=workflow):
                self.fail("Authorization acquired an already held run lock")
        with workflow.prepare_run_artifact(self.contract, "api"), ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaisesRegex(TimeoutError, "deadline expired"):
                pool.submit(acquire).result(timeout=5)

    def test_author_check_binds_real_guardian_until_process_group_exit(self):
        args, _ = self.prepare_run()
        script = self.executable.read_text().replace(
            'call("scope-check")',
            'call("run", "author-check", "--", sys.executable, "-c", "print(123)")\ncall("scope-check")')
        self.executable.write_text(script)
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        starts = list((self.run / "operations").glob("direct-check-*-start.json"))
        self.assertEqual(1, len(starts))
        record = json.loads(starts[0].read_text())
        self.assertEqual("author", record.get("origin", {}).get("kind"))
        self.assertEqual(result["phase_id"], record["origin"]["operation_id"])
        direct_end = starts[0].parent / (record["id"] + "-end.json")
        self.assertEqual("returned", json.loads(direct_end.read_text())["status"])
        self.assertTrue(direct_boundary.confirmed_exit(self.contract, workflow.contract(self.contract), "api", record,
                                                       workflow=workflow, journal=attribution.journal))
        evidence = reservation.require_settled_writers(Path(self.contract), workflow.contract(self.contract), "api",
                                                        workflow=workflow, journal=attribution.journal,
                                                        agent=attribution.phase.agent_operation)
        self.assertIn(str(starts[0]), evidence)
        self.assertIn(record["origin"]["process_path"], evidence)
        self.assertIn(str(self.run / "operations" / (result["phase_id"] + "-task.json")), evidence)
        # A lost result can still prove group exit, but changed output must not
        # be sealed as evidence of that interrupted operation.
        operation = self.run / "operations" / result["phase_id"]
        result_path = Path(str(operation) + "-result.json")
        stdout_path = Path(str(operation) + "-stdout")
        saved_result, saved_output = result_path.read_bytes(), stdout_path.read_bytes()
        try:
            result_path.unlink()
            stdout_path.write_bytes(saved_output + b"changed")
            self.assertTrue(direct_boundary.confirmed_exit(self.contract, workflow.contract(self.contract), "api", record,
                                                           workflow=workflow, journal=attribution.journal))
            with self.assertRaisesRegex(ValueError, "output changed after guardian exit"):
                reservation.require_settled_writers(Path(self.contract), workflow.contract(self.contract), "api",
                    workflow=workflow, journal=attribution.journal, agent=attribution.phase.agent_operation)
        finally:
            stdout_path.write_bytes(saved_output)
            result_path.write_bytes(saved_result)
        for suffix in ("-role.json", "-dispatch.json"):
            excluded = self.run / "operations" / (result["phase_id"] + suffix)
            policy = ((str(excluded.parent), (excluded.name,)),)
            for overlay in (False, True):
                value = workflow.contract(self.contract)
                restricted = value if overlay else workflow.with_read_policy(value, policy)
                scope = workflow.state.controller_binding.read_scope(self.contract, policy) if overlay else nullcontext()
                original_open, opened = os.open, []
                def tracked_open(path, *args, **kwargs):
                    if str(path) == excluded.name:
                        opened.append(str(path))
                    return original_open(path, *args, **kwargs)
                with self.subTest(excluded=excluded.name, overlay=overlay), scope, patch("os.open", new=tracked_open):
                    with self.assertRaises(ValueError):
                        reservation.require_settled_writers(Path(self.contract), restricted, "api", workflow=workflow,
                            journal=attribution.journal, agent=attribution.phase.agent_operation)
                    self.assertFalse(opened, "Excluded author artifact was opened")
        manual_start = self.run / "telemetry" / "manual-author-start.json"
        manual_end = self.run / "telemetry" / "manual-author-end.json"
        manual_start.write_text(json.dumps({"event": "phase-start", "phase": "review-fix", "phase_id": "manual-author",
                                           "repo": "api"}))
        manual_end.write_text(json.dumps({"event": "phase-end", "phase": "review-fix", "phase_id": "manual-author",
                                         "repo": "api", "status": "passed", "start_sha256": workflow.sha(manual_start)}))
        with self.assertRaisesRegex(ValueError, "without a bound operation"):
            reservation.require_settled_writers(Path(self.contract), workflow.contract(self.contract), "api",
                                                workflow=workflow, journal=attribution.journal,
                                                agent=attribution.phase.agent_operation)

    def prepare_run(self, **kwargs):
        if getattr(self, "exhaust_gate_budget", False):
            kwargs["gate_fix_limit"] = 0
        if getattr(self, "fail_early", False):
            marker = self.project / "whole-repo-pre-review"
            kwargs["check_code"] = ("import pathlib,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                                    "print('a.txt produced wrong output' if p.exists() else 'slice ok'); "
                                    "sys.exit(4 if p.exists() else 0)")
        gate_code = "print('a.txt produced wrong output'); raise SystemExit(4)"
        if getattr(self, "exercise_failed_check_repair", False):
            marker, source = self.project / "whole-repo-pre-review", self.repo / "a.txt"
            gate_code = ("import pathlib,sys; failed=pathlib.Path(" + repr(str(marker)) + ").exists() and "
                         "pathlib.Path(" + repr(str(source)) + ").read_text() == 'a1\\n'; "
                         "print('a.txt produced wrong output' if failed else 'check passed'); sys.exit(4 if failed else 0)")
            check_code = gate_code
            if getattr(self, "exercise_failed_check_dependency", False):
                states = self.run / "api/slices/a"
                check_code = ("import json,pathlib,sys; a=pathlib.Path('a.txt').read_text(); "
                              "b=pathlib.Path('b.txt').read_text() if pathlib.Path('b.txt').exists() else ''; "
                              f"states=sorted(pathlib.Path({str(states)!r}).glob('state-*.json'), "
                              "key=lambda p:int(p.stem.split('-')[-1])); "
                              "accepted=bool(states) and json.loads(states[-1].read_text())['status']=='accepted'; "
                              f"failed=pathlib.Path({str(marker)!r}).exists() and "
                              "(a=='a1\\n' or (accepted and a=='a2\\n' and b!='b2\\n')); "
                              "print('a.txt or b.txt produced wrong output' if failed else 'check passed'); "
                              "sys.exit(4 if failed else 0)")
            kwargs.update(check_code=check_code, complete_inventory=True, checker=True)
        return super().prepare_run(**{**kwargs, "gate_code": gate_code,
                                      "full_repair_policy": True})

    def prepare_integrated(self):
        reviewer = self.executable.read_text()
        second_args = self.prepare_second_slice()
        self.assertEqual("implemented", self.run_step(auto, second_args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "b"))["status"])
        body = json.loads(Path(self.slice_review("b", ["b.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer)
        self.assertEqual("reviewed", self.run_step(slice_review, second_args)["status"])
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "b")["status"])
        self.assertEqual("implemented", integration.advance(self.project, self.contract, "api")["status"])
        return reviewer

    def install_attributor(self, check_id):
        role = self.project / ".codex/agents/plan-checker.toml"
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        self.executable.write_text('''#!{python}
import json,sys
prompt=sys.stdin.read(); ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1])
check_id={check_id!r}; log=ctx["failure_logs"][check_id]
answer={{"checks":[{{"check_id":check_id,"status":"attributed","paths":["a.txt"],
                   "assertion":"The failure identifies this source","sites":[log,"a.txt"]}}]}}
for event in [{{"type":"thread.started","thread_id":"independent-checker"}},
              {{"type":"item.completed","item":{{"type":"agent_message","text":json.dumps(answer)}}}},
              {{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable, check_id=check_id))

    def run_attribution(self, kind):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        until, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < until:
            result = attribution.advance(*args, kind=kind, verify_models=False)
            time.sleep(.05)
        return result

    def assert_unconfirmed_check_is_not_attributed(self, failed, kind):
        result_path = self.run / "operations" / (failed["phase_id"] + "-result.json")
        saved_path = result_path.with_name(result_path.name + ".test-saved")
        saved = result_path.read_bytes()
        intents = set((self.run / "operations").glob("auto-*-intent.json"))
        technical = set((self.run / "operations/controller-recovery").rglob("attempt-*.json"))
        result_path.rename(saved_path)
        try:
            with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
                result = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                             kind=kind, verify_models=False)
            self.assertNotEqual("attributed", result["status"], result)
            self.assertFalse(list((self.run / "operations").glob("auto-slice-check-attribution-*-task.json")))
            self.assertEqual(intents, set((self.run / "operations").glob("auto-*-intent.json")))
            self.assertEqual(technical, set((self.run / "operations/controller-recovery").rglob("attempt-*.json")))
        finally:
            saved_path.rename(result_path)
        self.assertEqual(saved, result_path.read_bytes())
        with patch.object(attribution.gates, "advance", return_value=failed), \
             patch.object(attribution.journal, "inspect_current", side_effect=OSError("operation unavailable")), \
             patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
            unavailable = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                              kind=kind, verify_models=False)
        self.assertEqual(("uncertain", "observe"), (unavailable["status"], unavailable["next_action"]))
        self.assertIn("operation unavailable", unavailable["observation"]["reason"])
        original_confirm = attribution.confirmed_failed_check
        original_seal = attribution.workflow.seal_files
        armed = False
        def remember_confirmation(*args, **kwargs):
            nonlocal armed
            result = original_confirm(*args, **kwargs)
            armed = True
            return result
        def remove_during_seal(paths, value):
            if armed and str(result_path) in paths:
                result_path.rename(saved_path)
            return original_seal(paths, value)
        try:
            with patch.object(attribution, "confirmed_failed_check", side_effect=remember_confirmation), \
                 patch.object(attribution.workflow, "seal_files", side_effect=remove_during_seal), \
                 patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
                raced = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                            kind=kind, verify_models=False)
            self.assertEqual("blocked", raced["status"], raced)
            self.assertTrue(raced["reconciliation_required"])
            self.assertFalse(list((self.run / "operations").glob("auto-slice-check-attribution-*-task.json")))
        finally:
            if saved_path.exists():
                saved_path.rename(result_path)
        self.assertEqual(saved, result_path.read_bytes())
        observations = ({"status": "running"}, {"status": "uncertain", "process": {"status": "exited"}},
                        {"status": "uncertain", "binding_status": "unverified", "observation": {
                            "status": "uncertain", "process": {"status": "unconfirmed"}}},
                        {"status": "uncertain", "binding_status": "unverified", "observation": {"status": "finished"}},
                        {"status": "finished", "result": {"exit_code": 0}},
                        {"status": "finished", "result": {"exit_code": None}})
        for observed in observations:
            with self.subTest(kind=kind, observed=observed), \
                 patch.object(attribution.gates, "advance", return_value=failed), \
                 patch.object(attribution.journal, "inspect_current", return_value=observed), \
                 patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
                result = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                             kind=kind, verify_models=False)
                expected = (("uncertain", "observe") if observed["status"] == "running" else
                            ("uncertain", "observe") if observed.get("binding_status") == "unverified" else
                            ("blocked", "inspect-evidence"))
                self.assertEqual((expected[0], failed["phase_id"], expected[1]),
                                 (result["status"], result["phase_id"], result["next_action"]))
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual({**observed, **({"possibly_live": True} if expected[0] == "uncertain" else {})},
                                 result["observation"])
            self.assertFalse(list((self.run / "operations").glob("auto-slice-check-attribution-*-task.json")))

    def historical_authorization_and_reservation(self, fixture, *, binding):
        if binding:
            original_save = self.save
            def save_bound_contract(name, value):
                if name == "contract.json" and isinstance(value, dict) and isinstance(value.get("autonomy"), dict):
                    value["autonomy"]["failed_check_intent_binding"] = True
                return original_save(name, value)
            with patch.object(self, "save", side_effect=save_bound_contract):
                reviewer = self.prepare_integrated()
        else:
            reviewer = self.prepare_integrated()
        self.assertEqual("pre-review-passed", self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")["status"])
        body = json.loads(Path(self.repo_review(1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer)
        self.assertEqual("reviewed", self.run_step(review, (self.project, self.contract, "api", "codex", str(self.executable)))["status"])
        self.assertEqual("failed", self.run_step(gates, (self.project, self.contract, "api"))["phase_status"])
        self.install_attributor("gate.tests")
        observed = self.run_attribution("gates")
        self.assertEqual("attributed", observed["status"], observed)
        contract = Path(self.contract)
        value = attribution.workflow.contract(str(contract))
        self.assertEqual(binding, value["autonomy"].get("failed_check_intent_binding") is True)
        legacy_authorizer = load_v1_fixture("authorization", authorization, fixture)
        legacy_reservation = load_v1_fixture("reservation", reservation, fixture)
        published = legacy_authorizer.publish(self.project, contract, "api", observed["attribution_path"],
                                               observed["attribution_sha256"], attribution=attribution)
        legacy, path, legacy_sha = published["record"], Path(published["path"]), published["sha256"]
        events = workflow.history(self.run / "api")
        previous_path, previous = events[-1][1:]
        prior_bytes = previous_path.read_bytes()
        original_load = legacy_reservation.load
        def historical_load(name):
            return legacy_authorizer if name == "slice_failed_check_authorization" else original_load(name)
        # Construct the historical record with the fixture's old guard bypassed;
        # the current verifier must still accept its original evidence.
        with patch.object(legacy_reservation, "load", side_effect=historical_load), \
             patch.object(legacy_reservation, "require_descendant_containment"):
            reserved = legacy_reservation.reserve(self.project, contract, "api", observed["attribution_path"],
                                                   observed["attribution_sha256"], attribution=attribution)
        state_path = Path(reserved["state_path"])
        self.assertIn("slice_failed_check_settlement_paths", json.loads(state_path.read_text()))
        state_sha = workflow.sha(state_path)
        verified = reservation.verify_historical(contract, "api", state_path, state_sha, attribution=attribution)
        self.assertEqual(legacy, verified["authorization"])
        self.assertEqual(prior_bytes, previous_path.read_bytes())
        self.assertEqual(legacy_sha, workflow.sha(path))
        self.assertEqual(state_sha, workflow.sha(state_path))
        if binding:
            _, intent_path = authorization.publication_paths(contract.parent / "operations", path)
            original_intent = intent_path.read_bytes()
            try:
                changed_intent = json.loads(original_intent)
                changed_intent["authorization_sha256"] = "0" * 64
                intent_path.write_text(json.dumps(changed_intent))
                with self.assertRaisesRegex(ValueError, "conflicts with a versioned intent"):
                    reservation.verify_historical(contract, "api", state_path, state_sha, attribution=attribution)
            finally:
                intent_path.write_bytes(original_intent)
        with self.assertRaisesRegex(ValueError, "cannot authorize a new writer"):
            checkpoint.publish(contract, "api", "a", attribution=attribution)

    def test_historical_v1_authorization_and_reservation_remain_auditable(self):
        self.historical_authorization_and_reservation("failed_check_v1", binding=False)

    def test_historical_v1_authorization_with_exact_intent_remains_auditable(self):
        self.historical_authorization_and_reservation("failed_check_b6a", binding=True)

    def test_independent_gate_attribution_binds_failure_and_original_writer(self):
        reviewer = self.prepare_integrated()
        self.assertEqual("pre-review-passed", self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")["status"])
        body = json.loads(Path(self.repo_review(1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer)
        self.assertEqual("reviewed", self.run_step(review, (self.project, self.contract, "api", "codex", str(self.executable)))["status"])
        def fail_before_intent(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            request = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                       "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(request))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(gates.journal, "start_worker", side_effect=fail_before_intent):
            retired = gates.advance(self.project, self.contract, "api")
        self.assertEqual("running", retired["status"], retired)
        failed = self.run_step(gates, (self.project, self.contract, "api"))
        self.assertEqual("failed", failed["phase_status"], failed)
        self.assertTrue(failed["phase_id"].endswith("-retry-1"))
        value = workflow.contract(self.contract)
        history_before = workflow.history(self.run / "api")
        operations_before = {path.name for path in (self.run / "operations").iterdir()}
        with patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
            context, early = attribution.prepare(self.project, Path(self.contract), value, "api", "gates",
                                                 failed_phase_id=failed["phase_id"])
        self.assertIsNone(early)
        self.assertEqual(failed["phase_id"], context["phase_id"])
        self.assertEqual(failed["evidence_paths"], context["failure_paths"])
        self.assertEqual(history_before, workflow.history(self.run / "api"))
        self.assertEqual(operations_before, {path.name for path in (self.run / "operations").iterdir()})
        failed_result_path = self.run / "operations" / (failed["phase_id"] + "-result.json")
        saved_result_path = failed_result_path.with_name(failed_result_path.name + ".test-saved")
        failed_result_path.rename(saved_result_path)
        try:
            with patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")), \
                 self.assertRaises(attribution.UnconfirmedFailedCheck):
                attribution.prepare(self.project, Path(self.contract), value, "api", "gates",
                                    failed_phase_id=failed["phase_id"])
        finally:
            saved_result_path.rename(failed_result_path)
        source = self.repo / "a.txt"
        original_source = source.read_bytes()
        try:
            source.write_bytes(original_source + b"\nchanged after the check\n")
            with patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")), \
                 self.assertRaises(ValueError):
                attribution.prepare(self.project, Path(self.contract), value, "api", "gates",
                                    failed_phase_id=failed["phase_id"])
        finally:
            source.write_bytes(original_source)
        self.assertEqual(history_before, workflow.history(self.run / "api"))
        self.assertEqual(operations_before, {path.name for path in (self.run / "operations").iterdir()})
        self.assert_unconfirmed_check_is_not_attributed(failed, "gates")
        self.install_attributor("gate.tests")
        result = self.run_attribution("gates")
        self.assertEqual("attributed", result["status"], result)
        self.assertEqual(["a"], result["routing"]["edited_slices"])
        self.assertEqual(["b"], result["routing"]["dependent_slices"])
        record = json.loads(Path(result["attribution_path"]).read_text())
        task_path = self.run / "operations" / (result["phase_id"] + "-task.json")
        task_bytes = task_path.read_bytes()
        execution = load("slice_failed_check_execution")
        original_task = json.loads(task_bytes)
        execution.preflight(self.contract, result["phase_id"], original_task, journal=attribution.journal,
                            runtime=attribution.runtime)
        failed_result = self.run / "operations" / (failed["phase_id"] + "-result.json")
        saved_result = failed_result.with_name(failed_result.name + ".test-saved")
        failed_result.rename(saved_result)
        try:
            with self.assertRaises((ValueError, OSError)):
                execution.preflight(self.contract, result["phase_id"], original_task, journal=attribution.journal,
                                    runtime=attribution.runtime)
        finally:
            saved_result.rename(failed_result)
        try:
            altered = json.loads(task_bytes)
            altered["prompt"] += "\nHistorical evidence differs"
            task_path.write_text(json.dumps(altered))
            with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                 patch.object(attribution.phase, "finish", side_effect=AssertionError("Unexpected phase publication")):
                mismatch = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                               kind="gates", verify_models=False)
            self.assertIn("differs from the current failed-check evidence", mismatch["reason"])
            self.assertTrue(mismatch["reconciliation_required"])
        finally:
            task_path.write_bytes(task_bytes)
        self.assertEqual("independent-checker", record["checker_agent_id"])
        self.assertEqual("author-a", record["slice_states"]["a"]["author_agent_id"])
        self.assertIn(failed["evidence_paths"]["gate.tests"], record["artifact_hashes"])
        self.assertIn(str(self.run / "operations" / (retired["phase_id"] + "-worker-stderr")), record["artifact_hashes"])
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        excluded = self.run / "operations" / (record["attribution_phase"] + "-role.json")
        inherited = ((str(excluded.parent), (excluded.name,)),)
        original_open, opened = os.open, []
        def tracked_open(path, *args, **kwargs):
            if str(path) == excluded.name:
                opened.append(str(path))
            return original_open(path, *args, **kwargs)
        with patch("os.open", new=tracked_open), self.assertRaisesRegex(ValueError, "read_excludes"):
            proof.verify(self.contract, "api", result["attribution_path"], result["attribution_sha256"],
                         attribution=attribution, inherited_policy=inherited)
        self.assertFalse(opened, "Excluded checker role was opened")
        excluded_helper = Path(proof.__file__).with_name("slice_failed_check_result.py")
        inherited = ((str(excluded_helper.parent), (excluded_helper.name,)),)
        excluded, opened = excluded_helper, []
        with patch("os.open", new=tracked_open), self.assertRaisesRegex(ValueError, "read_excludes"):
            proof.verify(self.contract, "api", result["attribution_path"], result["attribution_sha256"],
                         attribution=attribution, inherited_policy=inherited)
        self.assertFalse(opened, "Excluded attribution helper was opened")
        value = workflow.contract(self.contract)
        ordinary_load = schedule.load
        def load_attribution(name):
            return {"slice_failed_check_attribution": attribution, "slice_failed_check_reservation": reservation}.get(name) or ordinary_load(name)
        original_publish = attribution.journal.publish
        def fail_before_authorization_link(path, *args, **kwargs):
            if Path(path).parent.name == "failed-check-authorizations":
                raise ValueError("contract guard failed before authorization link")
            return original_publish(path, *args, **kwargs)
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"), \
             patch.object(attribution.journal, "publish", side_effect=fail_before_authorization_link):
            interrupted = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                         datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("uncertain", interrupted["status"], interrupted)
        intent = self.run / "operations" / ("failed-check-authorization-" + hashlib.sha256(
            interrupted["authorization_path"].encode()).hexdigest() + "-intent.json")
        self.assertTrue(intent.exists())
        self.assertFalse(Path(interrupted["authorization_path"]).exists())
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"):
            still_uncertain = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                             datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("uncertain", still_uncertain["status"], still_uncertain)
        self.assertFalse(Path(interrupted["authorization_path"]).exists())
        boundary, _ = authorization.publication_paths(self.run / "operations", Path(interrupted["authorization_path"]))
        intent.unlink()  # Reset this isolated fixture for the post-link failure case below.
        boundary.unlink()
        def publish_then_fail(path, *args, **kwargs):
            if Path(path).parent.name == "failed-check-authorizations":
                original_fsync = os.fsync
                def fail_after_link(fd):
                    if (stat.S_ISDIR(os.fstat(fd).st_mode)
                            and os.path.samestat(os.fstat(fd), os.stat(Path(path).parent))):
                        raise OSError("publication response lost")
                    return original_fsync(fd)
                with patch.object(os, "fsync", side_effect=fail_after_link):
                    return original_publish(path, *args, **kwargs)
            return original_publish(path, *args, **kwargs)
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"), \
             patch.object(attribution.journal, "publish", side_effect=publish_then_fail):
            uncertain = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                       datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("uncertain", uncertain["status"], uncertain)
        self.assertTrue(uncertain["reconciliation_required"])
        self.assertTrue(Path(uncertain["authorization_path"]).exists())
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"), \
             patch.object(reservation, "reserve", side_effect=ValueError("settlement unavailable")):
            first_scheduled = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                             datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("blocked", first_scheduled["status"], first_scheduled)
        self.assertIn("settlement unavailable", first_scheduled["reason"])
        self.assertIn("authorization_path", first_scheduled)
        self.assertEqual(uncertain["authorization_path"], first_scheduled["authorization_path"])
        def publish_authorization():
            return authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                         result["attribution_sha256"], attribution=attribution)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(publish_authorization),
                                                            pool.submit(publish_authorization))]
        self.assertEqual(first, second)
        granted = first
        self.assertEqual("authorized", granted["status"])
        self.assertEqual(granted["path"], first_scheduled["authorization_path"])
        intent_bytes = intent.read_bytes()
        bound_intent = json.loads(intent_bytes)
        self.assertEqual(2, bound_intent["schema_version"])
        self.assertEqual(granted["sha256"], bound_intent["authorization_sha256"])
        legacy_intent = {key: value for key, value in bound_intent.items() if key != "authorization_sha256"}
        legacy_intent["schema_version"] = 1
        try:
            intent.write_text(json.dumps(legacy_intent))
            with self.assertRaisesRegex(authorization.PublicationUncertain, "version provenance"):
                publish_authorization()
            with self.assertRaisesRegex(ValueError, "exact-payload intent"):
                authorization.verify_historical(self.contract, "api", granted["path"], granted["sha256"], attribution=attribution)
            intent.write_text(json.dumps({**bound_intent, "authorization_sha256": "0" * 64}))
            with self.assertRaises(authorization.PublicationUncertain):
                publish_authorization()
        finally:
            intent.write_bytes(intent_bytes)
        published_path = Path(granted["path"])
        published_bytes = published_path.read_bytes()
        try:
            published_path.write_text(json.dumps(granted["record"], indent=2))
            with self.assertRaisesRegex(authorization.PublicationUncertain, "bytes differ"):
                publish_authorization()
        finally:
            published_path.write_bytes(published_bytes)
        intent_backup = intent.with_name("test-authorization-intent-backup")
        try:
            os.replace(intent, intent_backup)
            with self.assertRaisesRegex(authorization.PublicationUncertain, "intent is missing"):
                publish_authorization()
        finally:
            if intent_backup.exists():
                os.replace(intent_backup, intent)
        published_backup = published_path.with_name("test-authorization-backup")
        try:
            os.replace(intent, intent_backup)
            os.replace(published_path, published_backup)
            with self.assertRaisesRegex(authorization.PublicationUncertain, "intent is missing"):
                publish_authorization()
            self.assertFalse(intent.exists())
            self.assertFalse(published_path.exists())
        finally:
            if intent_backup.exists():
                os.replace(intent_backup, intent)
            if published_backup.exists():
                os.replace(published_backup, published_path)
        original_verify = authorization.verify_historical
        def replace_intent_during_final_validation(*args, **kwargs):
            os.replace(intent, intent_backup)
            intent.write_bytes(intent_bytes)
            return original_verify(*args, **kwargs)
        try:
            with patch.object(authorization, "verify_historical", side_effect=replace_intent_during_final_validation):
                with self.assertRaisesRegex(authorization.PublicationUncertain, "replaced during publication"):
                    publish_authorization()
        finally:
            if intent_backup.exists():
                os.replace(intent_backup, intent)
        value = workflow.contract(self.contract)
        deadline = schedule.binding(Path(self.contract), value, datetime.now(timezone.utc))
        contract_sha = attribution.journal.file_sha256(Path(self.contract))
        def inspect_authorization():
            return authorization.inspect_existing(
                self.contract, "api", granted["path"], result["attribution_path"], result["attribution_sha256"],
                expected_contract_sha256=contract_sha, attribution=attribution)
        observed_authorization = inspect_authorization()
        self.assertEqual(granted["sha256"], observed_authorization["sha256"])
        self.assertEqual(deadline.isoformat(), observed_authorization["deadline_at"])
        self.assertFalse(observed_authorization["deadline_expired"])
        self.assertEqual("diagnostic-only", observed_authorization["authority"])
        late_deadline = datetime.fromisoformat(granted["record"]["at"]) - timedelta(microseconds=1)
        with patch.object(attribution.journal, "autonomous_deadline", return_value=late_deadline):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "after the autonomous deadline"):
                inspect_authorization()
        contract_bytes = Path(self.contract).read_bytes()
        acquire_locks = attribution.journal.acquire_repository_locks
        def change_contract_after_lock_selection(*args, **kwargs):
            descriptors = acquire_locks(*args, **kwargs)
            Path(self.contract).write_bytes(contract_bytes + b" ")
            return descriptors
        try:
            with patch.object(attribution.journal, "acquire_repository_locks", side_effect=change_contract_after_lock_selection):
                with self.assertRaises(authorization.PublicationUncertain):
                    inspect_authorization()
        finally:
            Path(self.contract).write_bytes(contract_bytes)
        try:
            with patch.object(attribution.journal, "acquire_repository_locks", side_effect=change_contract_after_lock_selection):
                with self.assertRaises((ValueError, authorization.PublicationUncertain)):
                    publish_authorization()
        finally:
            Path(self.contract).write_bytes(contract_bytes)
        original_digest = authorization.contract_digest
        for target in (1, 2):
            calls = [0]
            def swap_during_contract_digest(*args, **kwargs):
                calls[0] += 1
                if calls[0] != target:
                    return original_digest(*args, **kwargs)
                Path(self.contract).write_bytes(contract_bytes + b" ")
                try:
                    return original_digest(*args, **kwargs)
                finally:
                    Path(self.contract).write_bytes(contract_bytes)
            with patch.object(authorization, "contract_digest", side_effect=swap_during_contract_digest):
                with self.assertRaises((ValueError, authorization.PublicationUncertain)):
                    publish_authorization()
            self.assertGreaterEqual(calls[0], target)
        inherited = ((str(self.repo), ("excluded.txt",)),)
        with attribution.workflow.state.controller_binding.scope(Path(self.contract), inherited, contract_sha):
            with self.assertRaisesRegex(ValueError, "inherited read exclusions"):
                inspect_authorization()
        raw_contract, _ = attribution.journal.read(Path(self.contract))
        raw_contract["read_excludes"] = {"api": ["excluded.txt"]}
        with patch.object(attribution.journal, "read", return_value=(raw_contract, contract_sha)), \
             patch.object(attribution.workflow, "contract") as validate_contract:
            with self.assertRaisesRegex(ValueError, "declared read exclusions"):
                inspect_authorization()
            validate_contract.assert_not_called()
            with self.assertRaisesRegex(ValueError, "declared read exclusions"):
                publish_authorization()
            validate_contract.assert_not_called()
        original_exists = attribution.workflow.guarded_exists
        def absent_authorization(path, value):
            return False if str(path) == granted["path"] else original_exists(path, value)
        with patch.object(attribution.workflow, "guarded_exists", side_effect=absent_authorization):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "not present"):
                inspect_authorization()
        self.assertTrue(Path(granted["path"]).exists())
        original_history = attribution.workflow.history
        def changed_slice_history(path, *args, **kwargs):
            rows = original_history(path, *args, **kwargs)
            if Path(path) == self.run / "api" / "slices" / "a":
                return rows + [(rows[-1][0], Path(str(rows[-1][1]) + ".new"), rows[-1][2])]
            return rows
        with patch.object(attribution.workflow, "history", side_effect=changed_slice_history):
            with self.assertRaises(authorization.PublicationUncertain):
                inspect_authorization()
        original_fsync = os.fsync
        def fail_file_sync(fd):
            if os.path.samestat(os.fstat(fd), os.stat(granted["path"])):
                raise OSError("authorization file durability unknown")
            return original_fsync(fd)
        with patch.object(authorization.os, "fsync", side_effect=fail_file_sync):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "file durability unknown"):
                inspect_authorization()
            with self.assertRaisesRegex(authorization.PublicationUncertain, "file durability unknown"):
                publish_authorization()
        authorization_path = Path(granted["path"])
        backup = authorization_path.with_name("test-authorization-backup")
        def replace_after_directory_sync(fd):
            result = original_fsync(fd)
            if (stat.S_ISDIR(os.fstat(fd).st_mode)
                    and os.path.samestat(os.fstat(fd), os.stat(authorization_path.parent))
                    and not backup.exists()):
                payload = authorization_path.read_bytes()
                os.replace(authorization_path, backup)
                authorization_path.write_bytes(payload)
            return result
        try:
            with patch.object(authorization.os, "fsync", side_effect=replace_after_directory_sync):
                with self.assertRaisesRegex(authorization.PublicationUncertain, "replaced"):
                    inspect_authorization()
        finally:
            if backup.exists():
                os.replace(backup, authorization_path)
        original_sha = attribution.workflow.guarded_sha
        synced = [False]
        def remember_directory_sync(fd):
            result = original_fsync(fd)
            if (stat.S_ISDIR(os.fstat(fd).st_mode)
                    and os.path.samestat(os.fstat(fd), os.stat(authorization_path.parent))):
                synced[0] = True
            return result
        def replace_before_final_hash(path, value):
            if str(path) == granted["path"] and synced[0] and not backup.exists():
                payload = authorization_path.read_bytes()
                os.replace(authorization_path, backup)
                authorization_path.write_bytes(payload)
            return original_sha(path, value)
        try:
            with patch.object(authorization.os, "fsync", side_effect=remember_directory_sync), \
                 patch.object(attribution.workflow, "guarded_sha", side_effect=replace_before_final_hash):
                with self.assertRaisesRegex(authorization.PublicationUncertain, "replaced"):
                    inspect_authorization()
        finally:
            if backup.exists():
                os.replace(backup, authorization_path)
        class FutureDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=2)
        with patch.object(authorization, "datetime", FutureDatetime):
            expired_observation = inspect_authorization()
        self.assertEqual(deadline.isoformat(), expired_observation["deadline_at"])
        self.assertTrue(expired_observation["deadline_expired"])
        original_fsync = os.fsync
        def fail_intent_directory_sync(fd):
            if (stat.S_ISDIR(os.fstat(fd).st_mode)
                    and os.path.samestat(os.fstat(fd), os.stat(self.run / "operations"))):
                raise OSError("intent durability unknown")
            return original_fsync(fd)
        with patch.object(authorization.os, "fsync", side_effect=fail_intent_directory_sync):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "intent durability unknown"):
                publish_authorization()
        self.assertEqual(granted, publish_authorization())
        original_load = attribution.workflow.guarded_load
        def fail_existing_read(path, value):
            if str(path) == granted["path"]:
                raise OSError("authorization read unavailable")
            return original_load(path, value)
        with patch.object(attribution.workflow, "guarded_load", side_effect=fail_existing_read):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "read unavailable"):
                publish_authorization()
        authorization_path = Path(granted["path"])
        saved_authorization = authorization_path.read_bytes()
        authorization_path.unlink()
        authorization_path.symlink_to(self.run / "run.json")
        try:
            with self.assertRaises(authorization.PublicationUncertain):
                publish_authorization()
        finally:
            authorization_path.unlink()
            authorization_path.write_bytes(saved_authorization)
        original_fsync = os.fsync
        def fail_directory_sync(fd):
            if (stat.S_ISDIR(os.fstat(fd).st_mode)
                    and os.path.samestat(os.fstat(fd), os.stat(Path(granted["path"]).parent))):
                raise OSError("directory durability unknown")
            return original_fsync(fd)
        with patch.object(authorization.os, "fsync", side_effect=fail_directory_sync):
            with self.assertRaisesRegex(authorization.PublicationUncertain, "durability unknown"):
                publish_authorization()
        self.assertEqual(granted, publish_authorization())
        self.assertEqual({"a": ["a.txt"]}, granted["record"]["write_scopes"])
        self.assertEqual(["a", "b"], granted["record"]["execution_order"])
        self.assertEqual("author-a", granted["record"]["starting_slices"]["a"]["author_agent_id"])
        self.assertEqual(granted, authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                                         result["attribution_sha256"], attribution=attribution))
        source = self.repo / "a.txt"
        original = source.read_text()
        source.write_text("subsequent scoped edit\n")
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        self.assertEqual(granted["record"], authorization.verify_historical(self.contract, "api", granted["path"],
                                                                            granted["sha256"], attribution=attribution))
        with self.assertRaises(ValueError):
            authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                  result["attribution_sha256"], attribution=attribution)
        source.write_text(original)
        value = workflow.contract(self.contract)
        ordinary_load = schedule.load
        def load_attribution(name):
            return {"slice_failed_check_attribution": attribution, "slice_failed_check_reservation": reservation}.get(name) or ordinary_load(name)
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"), \
             patch.object(reservation, "reserve", side_effect=ValueError("settlement unavailable")):
            scheduled = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                       datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("blocked", scheduled["status"], scheduled)
        self.assertIn("settlement unavailable", scheduled["reason"])
        self.assertEqual(result["attribution_path"], scheduled["attribution_path"])
        self.assertEqual(granted["path"], scheduled["authorization_path"])
        self.assertEqual(granted["sha256"], scheduled["authorization_sha256"])
        self.assertEqual("slice-check-attribution", scheduled["stage"])
        self.assertEqual(result, self.run_attribution("gates"))
        direct_records = [(path, json.loads(path.read_text())) for path in (self.run / "operations").glob("direct-check-*-start.json")]
        guarded = [(path, entry) for path, entry in direct_records
                   if entry.get("origin", {}).get("operation_id") == failed["phase_id"]]
        self.assertEqual(1, len(guarded), direct_records)
        direct_start_path, direct_record = guarded[0]
        direct_end_path = direct_start_path.with_name(direct_record["id"] + "-end.json")
        direct_end_path.unlink(missing_ok=True)  # Simulate lost publication after the guardian recorded process exit.
        self.assertTrue(direct_boundary.confirmed_exit(self.contract, value, "api", direct_record,
                                                        workflow=workflow, journal=attribution.journal))
        def reserve_attempt():
            return reservation.reserve(self.project, self.contract, "api", result["attribution_path"],
                                       result["attribution_sha256"], attribution=attribution)
        def wait_for_held_boundary():
            with boundary_lock.hold(self.contract, workflow=workflow,
                                    deadline=datetime.now(timezone.utc) + timedelta(milliseconds=100)):
                self.fail("A concurrent boundary lock should not be acquired")
        with boundary_lock.hold(self.contract, workflow=workflow), ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(TimeoutError):
                pool.submit(wait_for_held_boundary).result()
        live_start = self.run / "telemetry" / "unsettled-writer-start.json"
        live_start.write_text(json.dumps({"event": "phase-start", "phase": "review-fix", "phase_id": "unsettled-writer",
                                          "repo": "api"}))
        before = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "author operation is not settled"):
            reserve_attempt()
        self.assertEqual(before, workflow.history(self.run / "api"))
        live_start.unlink()
        direct_start = self.run / "operations" / "direct-check-test-start.json"
        direct_start.write_text(json.dumps({"schema_version": 1, "id": "direct-check-test", "run_id": value["run_id"],
                                            "repo": "api", "group": "required_gates"}))
        with self.assertRaisesRegex(ValueError, "direct check is not settled"):
            reserve_attempt()
        self.assertEqual(before, workflow.history(self.run / "api"))
        direct_start.unlink()
        output = self.run / "operations" / (direct_record["origin"]["operation_id"] + "-stdout")
        original_output = output.read_bytes()
        extend_seals = attribution.workflow.extend_seals
        def change_before_sealing(*args, **kwargs):
            output.write_bytes(original_output + b"changed")
            return extend_seals(*args, **kwargs)
        try:
            with patch.object(attribution.workflow, "extend_seals", side_effect=change_before_sealing):
                with self.assertRaisesRegex(ValueError, "evidence changed before reservation publication"):
                    reserve_attempt()
            self.assertEqual(before, workflow.history(self.run / "api"))
        finally:
            output.write_bytes(original_output)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(reserve_attempt), pool.submit(reserve_attempt))]
        self.assertEqual(first, second)
        self.assertEqual("reserved", first["status"])
        state = json.loads(Path(first["state_path"]).read_text())
        self.assertIn(str(direct_start_path), state["slice_failed_check_settlement_paths"])
        self.assertIn(direct_record["origin"]["process_path"], state["artifact_hashes"])
        with self.assertRaisesRegex(ValueError, "failed-check repair reserves"):
            self.move_slice("a", "blocked", ["a.txt"], reason="unrelated transition")
        request = self.save("unrelated-reserved-transition.json", {"status": "pre-review-passed"})
        with self.assertRaisesRegex(ValueError, "failed-check repair reserves"):
            workflow.transition(self.contract, "api", request, str(self.run / "api" / "state-999.json"))
        with self.assertRaisesRegex(ValueError, "failed-check repair reserves"):
            workflow.phase_from_record(self.contract, {"event": "phase-start", "phase": "gates", "repo": "api",
                                                       "phase_id": "unexpected-gates"},
                                       str(self.run / "telemetry" / "unexpected-gates-start.json"))
        with self.assertRaisesRegex(ValueError, "failed-check repair reserves"):
            workflow.phase_from_record(self.contract, {"event": "phase-start", "phase": "checker", "repo": None,
                                                       "phase_id": "unexpected-run-check"},
                                       str(self.run / "telemetry" / "unexpected-run-check-start.json"))
        direct = subprocess.run([sys.executable, "-I", "-B", str(self.project / ".agents/workflows/ship-fix/scripts/ship_run_checks.py"),
                                 "checks", "--contract", str(self.contract), "--repo", "api", "--scope", state["scope_path"],
                                 "--out-dir", str(self.run / "unexpected-direct-check"), "--group", "required_gates"],
                                cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, direct.returncode)
        self.assertIn("failed-check repair reserves", direct.stderr + direct.stdout)
        self.assertIn("not-run", direct.stdout)
        self.assertEqual(1, state["gate_fix_count"])
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["gate_fix_budget"]["current_used_attempts"])
        self.assertEqual(first, reserve_attempt())
        legacy_path = Path(first["state_path"])
        current_state = legacy_path.read_bytes()
        legacy = dict(state)
        legacy.pop("slice_failed_check_settlement_paths")
        legacy_path.write_text(json.dumps(legacy))
        with self.assertRaisesRegex(ValueError, "settlement differs"):
            workflow.validate_history(self.contract, "api")
        legacy_path.write_bytes(current_state)
        original_boundary = direct_start_path.read_bytes()
        direct_start_path.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        direct_start_path.write_bytes(original_boundary)
        pending = reservation.pending(self.contract, "api", attribution=attribution)
        self.assertEqual(first["state_path"], pending["path"])
        self.assertEqual(granted["record"], pending["authorization"])
        self.assertEqual(pending, reservation.verify_historical(self.contract, "api", pending["path"],
                                                                pending["sha256"], attribution=attribution))
        # Reconstruct a pre-boundary authorization and its already sealed
        # reservation in this isolated fixture. Historical audit must retain
        # its original contract and must not require newly introduced files.
        saved_authorization = published_path.read_bytes()
        saved_reservation = Path(first["state_path"]).read_bytes()
        legacy_authorization = {**granted["record"], "kind": "autonomous-slice-failed-check-v1"}
        legacy_boundary = boundary.with_name("test-legacy-boundary-backup")
        legacy_intent_path = intent.with_name("test-legacy-intent-backup")
        try:
            published_path.write_text(json.dumps(legacy_authorization, sort_keys=True) + "\n")
            legacy_sha = workflow.sha(published_path)
            legacy_event = dict(state)
            legacy_event["slice_failed_check_reservation"] = {"path": str(published_path), "sha256": legacy_sha}
            legacy_seals = dict(state["artifact_hashes"])
            legacy_seals[str(published_path)] = legacy_sha
            legacy_seals.pop(str(boundary), None)
            legacy_seals.pop(str(intent), None)
            legacy_event["artifact_hashes"] = legacy_seals
            Path(first["state_path"]).write_text(json.dumps(legacy_event, sort_keys=True) + "\n")
            with self.assertRaisesRegex(ValueError, "conflicts with a publication boundary"):
                workflow.validate_history(self.contract, "api")
            os.replace(boundary, legacy_boundary)
            os.replace(intent, legacy_intent_path)
            self.assertEqual(1, workflow.validate_history(self.contract, "api")["gate_fix_budget"]["current_used_attempts"])
            historic = reservation.verify_historical(self.contract, "api", first["state_path"],
                                                      workflow.sha(first["state_path"]), attribution=attribution)
            self.assertEqual(legacy_authorization, historic["authorization"])
            with self.assertRaisesRegex(ValueError, "cannot authorize a new writer"):
                checkpoint.publish(self.contract, "api", "a", attribution=attribution)
        finally:
            published_path.write_bytes(saved_authorization)
            Path(first["state_path"]).write_bytes(saved_reservation)
            if legacy_boundary.exists():
                os.replace(legacy_boundary, boundary)
            if legacy_intent_path.exists():
                os.replace(legacy_intent_path, intent)
        prepared = checkpoint.publish(self.contract, "api", "a", attribution=attribution)
        self.assertEqual("repair", prepared["record"]["mode"])
        self.assertEqual("author-a", prepared["record"]["author_agent_id"])
        self.assertEqual(prepared, checkpoint.publish(self.contract, "api", "a", attribution=attribution))
        self.assertEqual(prepared["record"], checkpoint.verify_current(self.contract, "api", "a", prepared["path"],
                                                                       prepared["sha256"], attribution=attribution))
        identifier = "auto-slice-failed-check-" + prepared["sha256"]
        previous = workflow.guarded_load(prepared["record"]["previous_state_path"], value)
        phase = {"event": "phase-start", "phase": "review-fix", "action": "integration-fix", "repo": "api",
                 "slice_id": "a", "phase_id": identifier, "run_id": value["run_id"], "workflow": value["workflow"],
                 "round": previous["latest_review_round"], "agent_id": "author-a",
                 "previous_state_path": prepared["record"]["previous_state_path"],
                 "previous_state_sha256": prepared["record"]["previous_state_sha256"],
                 "integration_checkpoint_path": prepared["path"], "integration_checkpoint_sha256": prepared["sha256"],
                 "at": datetime.now(timezone.utc).isoformat()}
        task = dispatch.task_for(self.contract, value, "api", "a", identifier, prepared["path"], prepared["sha256"],
                                 granted["record"], workflow=workflow)
        assignment = dispatch.prepare(self.contract, "api", "a", "codex", attribution=attribution)
        self.assertEqual("ready", assignment["status"])
        self.assertEqual("author-a", assignment["session_id"])
        self.assertEqual(identifier, assignment["phase_id"])
        self.assertEqual(task, assignment["task"])
        self.assertIn('"write_scope": ["a.txt"]', assignment["prompt"])
        original_contract = attribution.workflow.contract
        for suffix in (".lock", "-role.json", "-task.json"):
            excluded = self.run / "operations" / (assignment["original_phase_id"] + suffix)
            original_open, opened = os.open, []
            def inherited_contract(*args, **kwargs):
                return attribution.workflow.with_read_policy(original_contract(*args, **kwargs),
                    ((str(excluded.parent), (excluded.name,)),))
            def tracked_open(path, *args, **kwargs):
                if str(path) == excluded.name:
                    opened.append(str(path))
                return original_open(path, *args, **kwargs)
            with self.subTest(excluded=excluded.name), \
                 patch.object(attribution.workflow, "contract", side_effect=inherited_contract), \
                 patch("os.open", new=tracked_open):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    dispatch.prepare(self.contract, "api", "a", "codex", attribution=attribution)
                self.assertFalse(opened, "Excluded original operation artifact was opened")
        with self.assertRaisesRegex(ValueError, "original author result is unavailable"):
            dispatch.prepare(self.contract, "api", "a", "claude", attribution=attribution)
        original_author = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = json.loads(Path(original_author["implementation_task_path"]).read_text())
        task_check = subprocess.run([sys.executable, "-I", "-B", str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py"),
                                     "--task", original_author["implementation_task_path"], "run", "unexpected", "--check", "gate.tests"],
                                    cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, task_check.returncode)
        self.assertIn("failed-check repair reserves", task_check.stderr + task_check.stdout)
        self.assertFalse((Path(original_task["evidence_dir"]) / "runs" / "unexpected.json").exists())
        self.assertEqual(original_task["baseline_dir"], task["baseline_dir"])
        self.assertEqual(original_task["touched"], task["touched"])
        self.assertEqual(["a.txt"], task["write_scope"])
        source_scope = Path(task["source_scope"])
        source_scope.parent.mkdir(parents=True, exist_ok=True)
        source_scope.write_text(json.dumps(sorted(workflow.manifest(value, "api", prepared["record"]["start_manifest"])["files"])))
        task_path = self.run / "tasks" / (identifier + ".json")
        init_command = [sys.executable, "-I", "-B", str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py"),
                        "init-task", "--contract", str(self.contract), "--repo", "api", "--touched", task["touched"],
                        "--baseline", task["baseline_dir"], "--evidence-dir", task["evidence_dir"], "--out", str(task_path),
                        "--slice", "a", "--schedule", granted["record"]["schedule_path"], "--slice-phase-id", identifier,
                        "--source-scope", str(source_scope), "--integration-checkpoint", prepared["path"]]
        altered_command = list(init_command)
        altered_command[altered_command.index("--baseline") + 1] = str(self.run / "api" / "other-baselines")
        denied = subprocess.run(altered_command, cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, denied.returncode)
        self.assertIn("differs from the original author scope", denied.stderr)
        self.assertFalse(task_path.exists())
        initialized = subprocess.run(init_command, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        self.assertEqual(task, json.loads(task_path.read_text()))
        observation = failed_phase.validate_start(self.contract, phase, workflow=workflow)
        self.assertEqual("author-a", observation["author_agent_id"])
        for changed in ({"agent_id": "another-author"}, {"phase_id": identifier + "-retry-1"},
                        {"previous_state_sha256": "0" * 64}):
            with self.assertRaises(ValueError):
                failed_phase.validate_start(self.contract, {**phase, **changed}, workflow=workflow)
        task_path.write_text(json.dumps({**task, "write_scope": ["b.txt"]}))
        with self.assertRaisesRegex(ValueError, "different scoped task"):
            failed_phase.validate_start(self.contract, phase, workflow=workflow)
        task_path.write_text(json.dumps(task))
        edit = subprocess.run([sys.executable, "-I", "-B", str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py"),
                               "--task", str(task_path), "begin-edit", "a.txt"], cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, edit.returncode)
        self.assertIn("failed-check", edit.stderr + edit.stdout)
        altered = {**granted["record"], "write_scopes": {"a": ["b.txt"]}}
        with self.assertRaises(ValueError):
            dispatch.task_for(self.contract, value, "api", "a", identifier, prepared["path"], prepared["sha256"],
                              altered, workflow=workflow)
        prompt = dispatch.bound_prompt(value, "api", "a", self.run / "tasks" / (identifier + ".json"),
                                       prepared["path"], prepared["sha256"], prepared["record"], granted["record"],
                                       record, workflow=workflow)
        self.assertIn('"write_scope": ["a.txt"]', prompt)
        self.assertIn('"author_agent_id": "author-a"', prompt)
        self.assertIn('"failed_phase": "' + failed["phase_id"] + '"', prompt)
        with self.assertRaises(ValueError):
            dispatch.bound_prompt(value, "api", "a", self.run / "tasks" / (identifier + ".json"),
                                  prepared["path"], prepared["sha256"], prepared["record"], altered, record,
                                  workflow=workflow)
        with self.assertRaises(ValueError):
            checkpoint.publish(self.contract, "api", "b", attribution=attribution)
        self.assertFalse((Path(prepared["path"]).parent / "b-source.json").exists())
        source.write_text("subsequent scoped edit\n")
        self.assertEqual(prepared["record"], checkpoint.verify_historical(self.contract, "api", "a", prepared["path"],
                                                                          prepared["sha256"], workflow=workflow))
        with self.assertRaises(ValueError):
            checkpoint.verify_current(self.contract, "api", "a", prepared["path"], prepared["sha256"],
                                      attribution=attribution)
        source.write_text(original)
        captured = Path(prepared["record"]["start_manifest"])
        captured_original = captured.read_bytes()
        captured.write_text("{}")
        with self.assertRaises(ValueError):
            checkpoint.verify_historical(self.contract, "api", "a", prepared["path"], prepared["sha256"], workflow=workflow)
        captured.write_bytes(captured_original)
        rows = workflow.history(self.run / "api")
        inherited = (*rows[-1][:1], Path(first["state_path"] + ".later"), dict(rows[-1][2]))
        with patch.object(attribution.workflow, "history", return_value=rows + [inherited]), \
             patch.object(attribution.workflow, "validate_history"), \
             patch.object(authorization, "verify_historical", return_value=granted["record"]), \
             patch.object(reservation, "load", return_value=authorization):
            self.assertEqual(first["state_path"], reservation.pending(self.contract, "api", attribution=attribution)["path"])
        terminal = (rows[-1][0] + 1, Path(first["state_path"] + ".terminal"), {"status": "blocked"})
        with patch.object(attribution.workflow, "history", return_value=rows + [terminal]):
            self.assertIsNone(reservation.pending(self.contract, "api", attribution=attribution))
        resumed = (terminal[0] + 1, Path(first["state_path"] + ".resumed"), {"status": "reviewed"})
        with patch.object(attribution.workflow, "history", return_value=rows + [terminal, resumed]), \
             patch.object(attribution.workflow, "validate_history"), \
             patch.object(authorization, "verify_historical", return_value=granted["record"]), \
             patch.object(reservation, "load", return_value=authorization):
            self.assertEqual(first["state_path"], reservation.pending(self.contract, "api", attribution=attribution)["path"])
        runner = SimpleNamespace(advance=Mock(return_value={"status": "running"}))
        original_load = schedule.load
        with patch.object(schedule, "load", side_effect=lambda name:
                          runner if name == "autonomous_slice_failed_check" else original_load(name)):
            resumed = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                     datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("running", resumed["status"], resumed)
        self.assertEqual("slice-check-repair", resumed["stage"])
        self.assertEqual(first["state_path"], resumed["reservation_path"])
        runner.advance.assert_called_once()
        state_path = Path(first["state_path"])
        original_state = state_path.read_bytes()
        state["gate_fix_count"] = 0
        state_path.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        state_path.write_bytes(original_state)
        evidence = json.loads(Path(failed["evidence_paths"]["gate.tests"]).read_text())
        execution = json.loads(Path(evidence["execution_record"]).read_text())
        log = Path(execution["log"])
        log.write_text(log.read_text() + "changed")
        with self.assertRaises(ValueError):
            proof.verify(self.contract, "api", result["attribution_path"], result["attribution_sha256"], attribution=attribution)
        with self.assertRaises(ValueError):
            authorization.verify_historical(self.contract, "api", granted["path"], granted["sha256"], attribution=attribution)
        with self.assertRaises(ValueError):
            self.run_attribution("gates")

    def test_independent_pre_review_attribution_binds_failure_and_original_writer(self):
        self.fail_early = True
        self.exhaust_gate_budget = True
        self.prepare_integrated()
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
        self.assertEqual("failed", failed["phase_status"], failed)
        self.assert_unconfirmed_check_is_not_attributed(failed, "pre-review")
        self.install_attributor("early.tests")
        result = self.run_attribution("pre-review")
        self.assertEqual("attributed", result["status"], result)
        self.assertEqual(["a"], result["routing"]["edited_slices"])
        self.assertEqual(["b"], result["routing"]["dependent_slices"])
        record = json.loads(Path(result["attribution_path"]).read_text())
        self.assertEqual("author-a", record["slice_states"]["a"]["author_agent_id"])
        self.assertIn(failed["evidence_paths"]["early.tests"], record["artifact_hashes"])
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        before = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            reservation.reserve(self.project, self.contract, "api", result["attribution_path"],
                                result["attribution_sha256"], attribution=attribution)
        self.assertEqual(before, workflow.history(self.run / "api"))

    def test_attributed_pre_review_repairs_original_author_and_rechecks_slices(self):
        self.exercise_failed_check_repair = True
        reviewer = self.prepare_integrated()
        schedule.binding(Path(self.contract), workflow.contract(self.contract), datetime.now(timezone.utc))
        kind = "gates" if getattr(self, "exercise_failed_repo_gate", False) else "pre-review"
        if kind == "gates":
            self.executable.write_text(combined_host_script())
            initial = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
            self.assertEqual("pre-review-passed", initial["status"], initial)
            initial_review = self.run_step(review, (self.project, self.contract, "api", "codex", str(self.executable)),
                                           verify_models=False)
            self.assertEqual("reviewed", initial_review["status"], initial_review)
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind=kind)
        self.assertEqual("failed", failed["phase_status"], failed)
        check_id = (workflow.contract(self.contract)["required_gates"]["api"][0]["id"] if kind == "gates" else "early.tests")
        self.install_attributor(check_id)
        attributed = self.run_attribution(kind)
        self.assertEqual("attributed", attributed["status"], attributed)
        before = workflow.validate_history(self.contract, "api")["gate_fix_budget"]
        original_history = [(path, path.read_bytes()) for _, path, _ in workflow.history(self.run / "api")]
        first_slice = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = json.loads(Path(first_slice["implementation_task_path"]).read_text())
        baseline = Path(original_task["baseline_dir"])
        original_baselines = {path: path.read_bytes() for path in baseline.rglob("*") if path.is_file()}
        original_deadline = attribution.journal.autonomous_deadline(self.contract)
        reserved = reservation.reserve(self.project, self.contract, "api", attributed["attribution_path"],
                                       attributed["attribution_sha256"], attribution=attribution)
        self.assertEqual("reserved", reserved["status"], reserved)
        repair = load("autonomous_slice_failed_check")
        author = author_script().replace("a1\\n", "a2\\n")
        author = author.replace('call("scope-check")', 'call("run", "repair-check", "--check", "early.tests")\ncall("scope-check")')
        self.executable.write_text(author)
        retired_phase = None
        if not getattr(self, "exercise_failed_check_preintent", False):
            original_load = schedule.load
            adapter = SimpleNamespace(advance=lambda *args, **_kwargs: repair.advance(*args, verify_models=False))
            with patch.object(schedule, "load", side_effect=lambda name:
                              adapter if name == "autonomous_slice_failed_check" else original_load(name)):
                scheduled = schedule._step(self.project, Path(self.contract), workflow.contract(self.contract),
                                           "codex", str(self.executable), original_deadline)
            self.assertEqual("slice-check-repair", scheduled["stage"])
            self.assertEqual("running", scheduled["status"], scheduled)
        if getattr(self, "exercise_failed_check_preintent", False):
            implementation = dispatch.load("autonomous_implementation")
            original_load = dispatch.load
            def use_implementation(name):
                return implementation if name == "autonomous_implementation" else original_load(name)
            with patch.object(dispatch, "load", side_effect=use_implementation), \
                 patch.object(implementation.phase.agent_operation, "start", return_value=None):
                first_attempt = dispatch.advance(self.project, self.contract, "api", "a", "codex", str(self.executable),
                                                 verify_models=False)
            self.assertEqual("running", first_attempt["status"], first_attempt)
            retired_phase = first_attempt["phase_id"]
            operations = self.run / "operations"
            task = json.loads((operations / (retired_phase + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": retired_phase, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (operations / (retired_phase + "-worker-request.json")).write_text(json.dumps(launch))
            (operations / (retired_phase + "-worker-stderr")).write_text("author worker failed before intent")

        def advance_until(slice_id, status):
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                result = repair.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                        verify_models=False)
                rows = workflow.history(self.run / "api" / "slices" / slice_id)
                if rows and rows[-1][2].get("status") == status:
                    return result
                self.assertNotEqual("blocked", result.get("status"), result)
                time.sleep(.05)
            self.fail(f"Slice {slice_id} did not reach {status}: {result}")

        advance_until("a", "edited-unverified")
        self.assertEqual("a2\n", (self.repo / "a.txt").read_text())
        first = workflow.history(self.run / "api/slices/a")[0][2]
        current = workflow.history(self.run / "api/slices/a")[-1][2]
        self.assertEqual(first["author_agent_id"], current["author_agent_id"])
        advance_until("a", "pre-review-passed")
        self.executable.write_text(reviewer)
        self.response.write_text(json.dumps({"review": json.loads(Path(self.slice_review("a", ["a.txt"], 2)).read_text()),
                                             "static_evidence": []}))
        advance_until("a", "reviewed")
        advance_until("a", "accepted")
        if getattr(self, "exercise_failed_check_dependency", False):
            script = gate_repair_script("author-b").replace("source.txt", "b.txt").replace("fixed\\n", "b2\\n")
            self.executable.write_text(script)
            advance_until("b", "edited-unverified")
            first_b = workflow.history(self.run / "api/slices/b")[0][2]
            repaired_b = workflow.history(self.run / "api/slices/b")[-1][2]
            self.assertEqual("gate-fix", repaired_b["action"])
            self.assertEqual(first_b["author_agent_id"], repaired_b["author_agent_id"])
            self.assertEqual("b2\n", (self.repo / "b.txt").read_text())
            self.executable.write_text(reviewer)
        advance_until("b", "pre-review-passed")
        self.response.write_text(json.dumps({"review": json.loads(Path(self.slice_review("b", ["b.txt"], 2)).read_text()),
                                             "static_evidence": []}))
        advance_until("b", "reviewed")
        advance_until("b", "accepted")
        result = repair.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("edited-unverified", result["status"], result)
        latest = workflow.history(self.run / "api")[-1][2]
        self.assertIn("slice_failed_check_recovery_path", latest)
        self.assertIsNone(reservation.pending(self.contract, "api", attribution=attribution))
        budget = workflow.validate_history(self.contract, "api")["gate_fix_budget"]
        attempts = 2 if getattr(self, "exercise_failed_check_dependency", False) else 1
        self.assertEqual(before["current_used_attempts"] + attempts, budget["current_used_attempts"])
        self.executable.write_text(combined_host_script())
        scheduler_args = (self.project, self.contract, "codex", str(self.executable))
        plan_gap = load("autonomous_slice_plan_gap")
        schedule_load, plan_gap_load = schedule.load, plan_gap.load
        def load_scheduler(name):
            return plan_gap if name == "autonomous_slice_plan_gap" else schedule_load(name)
        def load_plan_gap(name):
            return schedule.assessment if name == "autonomous_assessment" else plan_gap_load(name)
        with patch.object(schedule, "load", side_effect=load_scheduler), \
             patch.object(plan_gap, "load", side_effect=load_plan_gap), \
             patch.object(schedule.review, "ensure_models"), patch.object(schedule.assessment.review, "ensure_models"):
            for expected_status in ("pre-review-passed", "reviewed", "gates-passed", "verified", "completed"):
                until = time.monotonic() + 600
                result = schedule.step(*scheduler_args)
                while result.get("status") in {"running", "uncertain"} and time.monotonic() < until:
                    time.sleep(.05)
                    result = schedule.step(*scheduler_args)
                self.assertEqual(expected_status, result.get("status"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertTrue(all(path.read_bytes() == contents for path, contents in original_history))
        self.assertTrue(all(path.read_bytes() == contents for path, contents in original_baselines.items()))
        self.assertEqual(original_deadline, attribution.journal.autonomous_deadline(self.contract))
        if retired_phase is not None:
            self.assertTrue((self.run / "operations" / (retired_phase + "-slice-gap-retired.json")).exists())
            self.assertTrue((self.run / "operations" / (retired_phase + "-retry-1-result.json")).exists())
            with self.assertRaisesRegex(ValueError, "already been retired"):
                attribution.journal.start_worker(self.run / "operations", retired_phase, task["argv"], task["cwd"],
                                                  task["prompt"], locks=task["locks"], policy_contract=self.contract)
            late_intent = self.run / "operations" / (retired_phase + "-intent.json")
            late_intent.write_text("{}")
            try:
                with self.assertRaises(ValueError):
                    workflow.audit_slice_history(self.contract, "api", "a", strict=True)
            finally:
                late_intent.unlink()

    def test_attributed_pre_review_retries_confirmed_unstarted_author(self):
        self.exercise_failed_check_preintent = True
        self.test_attributed_pre_review_repairs_original_author_and_rechecks_slices()

    def test_attributed_repository_gate_repairs_original_author_and_rechecks(self):
        self.exercise_failed_repo_gate = True
        self.test_attributed_pre_review_repairs_original_author_and_rechecks_slices()

    def test_attributed_dependency_failure_repairs_its_original_author(self):
        self.exercise_failed_check_dependency = True
        self.test_attributed_pre_review_repairs_original_author_and_rechecks_slices()

    def test_unavailable_live_attribution_rejoins_original_worker_without_spending_budget(self):
        self.fail_early = True
        self.prepare_integrated()
        inherited = ((str(self.repo.resolve()), ("private-unavailable-attribution-fixture",)),)
        binding = attribution.workflow.state.controller_binding.scope(Path(self.contract), inherited,
                                                                      workflow.sha(self.contract))
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        original_deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        deadline_patch = patch.object(attribution.journal, "autonomous_deadline", return_value=original_deadline)
        deadline_patch.start()
        self.addCleanup(deadline_patch.stop)
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
        self.assertEqual("failed", failed["phase_status"], failed)
        self.install_attributor("early.tests")
        entered, release = self.root / "attributor-entered", self.root / "attributor-release"
        operation, worker_process = [None], [None]
        def finish_worker():
            release.touch()
            worker = worker_process[0]
            if worker is None:
                return
            try:
                worker.wait(timeout=20)
            except subprocess.TimeoutExpired:
                # The test executable runs in its own process group. Stop that
                # group first so the guardian can release its inherited locks.
                process_path = self.run / "operations" / (operation[0] + "-process.json")
                if entered.exists() and process_path.exists():
                    group = int(entered.read_text())
                    recorded = json.loads(process_path.read_text())
                    if recorded.get("group") == group:
                        try:
                            command = subprocess.run(["ps", "-p", str(group), "-o", "command="],
                                                     capture_output=True, text=True, check=True).stdout
                            if str(self.executable) in command and os.getpgid(group) == group:
                                os.killpg(group, signal.SIGKILL)
                        except (OSError, subprocess.SubprocessError):
                            pass
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.terminate()
                    try:
                        worker.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait(timeout=5)
                self.fail("Attribution worker did not exit after being released")
        self.addCleanup(finish_worker)
        executable = self.executable.read_text()
        self.assertIn("import json,sys\n", executable)
        self.executable.write_text(executable.replace(
            "import json,sys\n", "import json,sys,pathlib,time,os\n"
            + f"pathlib.Path({str(entered)!r}).write_text(str(os.getpid()))\n"
            + f"while pathlib.Path({str(self.root)!r}).exists() and not pathlib.Path({str(release)!r}).exists(): time.sleep(0.05)\n"
            + f"if not pathlib.Path({str(self.root)!r}).exists(): sys.exit(1)\n", 1))
        original_start = attribution.phase.start
        dispatch_binding = []
        def mark_dispatch(repo, kind, identifier, failed_identifier):
            dispatch_binding.append((repo, kind, identifier, failed_identifier))
        def tracked_start(*args, **kwargs):
            self.assertEqual(("api", "pre-review", args[2], failed["phase_id"]), dispatch_binding[-1])
            operation[0] = args[2]
            return original_start(*args, **kwargs)
        original_agent_start = attribution.phase.agent_operation.start
        def tracked_agent_start(*args, **kwargs):
            worker = original_agent_start(*args, **kwargs)
            worker_process[0] = worker
            return worker
        with patch.object(attribution.phase, "start", side_effect=tracked_start), \
             patch.object(attribution.phase.agent_operation, "start", side_effect=tracked_agent_start), \
             patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected failed-check dispatch")):
            started = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False, before_dispatch=mark_dispatch,
                                          selected_failed_phase_id=failed["phase_id"])
        self.assertEqual("running", started["status"], started)
        identifier = started["phase_id"]
        self.assertEqual(identifier, operation[0])
        task_path = self.run / "operations" / (identifier + "-task.json")
        task_bytes = task_path.read_bytes()
        history_before = workflow.history(self.run / "api")
        budget_before = workflow.validate_history(str(self.contract), "api")["gate_fix_budget"]
        slices_before = {name: (workflow.history(self.run / "api" / "slices" / name),
                                workflow.review_budget_status(str(self.contract), "api", name))
                         for name in ("a", "b")}
        self.assertGreater(budget_before["remaining_attempts"], 0)
        retries_before = set((self.run / "operations/controller-recovery").rglob("attempt-*.json"))
        try:
            until = time.monotonic() + 30
            while not entered.exists() and time.monotonic() < until:
                time.sleep(.05)
            self.assertTrue(entered.exists(), "Attribution worker did not reach its live observation point")
            observed = attribution.journal.inspect_current(self.run / "operations", identifier)
            self.assertEqual("running", observed["status"], observed)
            guard = load("supervisor_guard")
            with guard.journal.open_directory(self.run / "operations") as directory:
                unresolved = guard.unresolved_attributions(directory, self.run / "operations", Path(self.contract),
                    {"contract_sha256": workflow.sha(self.contract)}, inherited_policy=inherited)
            self.assertIn(identifier, [item["operation"] for item in unresolved])
            with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                 patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                no_binding = Context().run(attribution.advance, self.project, self.contract, "api", "codex",
                                           str(self.executable), kind="pre-review", verify_models=False,
                                           observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
            self.assertEqual(("uncertain", identifier, "observe"),
                             (no_binding["status"], no_binding["phase_id"], no_binding["next_action"]))
            self.assertIn("original controller binding", no_binding["reason"])
            with patch.object(attribution.journal, "autonomous_deadline", return_value=None):
                no_deadline = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                  kind="pre-review", verify_models=False,
                                                  observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
            self.assertEqual(("uncertain", identifier, "observe"),
                             (no_deadline["status"], no_deadline["phase_id"], no_deadline["next_action"]))
            self.assertIn("original autonomous deadline", no_deadline["reason"])
            expired_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            with patch.object(attribution.journal, "autonomous_deadline", return_value=expired_deadline), \
                 patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                 patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                expired = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                              kind="pre-review", verify_models=False,
                                              observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
            self.assertEqual(("uncertain", identifier, "observe", expired_deadline.isoformat()),
                             (expired["status"], expired["phase_id"], expired["next_action"], expired["deadline_at"]))
            self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
            future = datetime.now(timezone.utc) + timedelta(seconds=30)
            with patch.object(attribution.journal, "autonomous_deadline", return_value=future), \
                 patch.object(attribution, "datetime") as clock, \
                 patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                 patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                clock.now.side_effect = [future - timedelta(seconds=1), future + timedelta(seconds=1)]
                elapsed = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                              kind="pre-review", verify_models=False,
                                              observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
            self.assertEqual(("uncertain", identifier, "observe", future.isoformat()),
                             (elapsed["status"], elapsed["phase_id"], elapsed["next_action"], elapsed["deadline_at"]))
            self.assertEqual("running", elapsed["observation"]["status"])
            self.assertTrue(elapsed["observation"]["possibly_live"])
            with patch.object(attribution.phase.agent_operation, "inspect", side_effect=OSError("journal unavailable")), \
                 patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
                inaccessible = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                   kind="pre-review", verify_models=False)
            self.assertEqual(("uncertain", identifier, "observe"),
                             (inaccessible["status"], inaccessible["phase_id"], inaccessible["next_action"]))
            self.assertTrue(inaccessible["reconciliation_required"])
            self.assertTrue(inaccessible["observation"]["possibly_live"])
            self.assertEqual(task_bytes, task_path.read_bytes())
            saved_task_path = task_path.with_name(task_path.name + ".test-saved")
            task_path.rename(saved_task_path)
            try:
                with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                     patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                    missing = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                  kind="pre-review", verify_models=False,
                                                  observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
                self.assertEqual(("uncertain", identifier, "observe"),
                                 (missing["status"], missing["phase_id"], missing["next_action"]))
            finally:
                saved_task_path.rename(task_path)
            with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                 patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                rejoined = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                              kind="pre-review", verify_models=False,
                                              observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
                mismatch = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                               kind="pre-review", verify_models=False,
                                               observe_phase_id="different-attribution", failed_phase_id=failed["phase_id"])
                self.assertEqual(("uncertain", "different-attribution", "observe"),
                                 (mismatch["status"], mismatch["phase_id"], mismatch["next_action"]))
                self.assertIn("does not match", mismatch["reason"])
            self.assertEqual(("running", identifier), (rejoined["status"], rejoined["phase_id"]))
            failed_result_path = self.run / "operations" / (failed["phase_id"] + "-result.json")
            saved_result_path = failed_result_path.with_name(failed_result_path.name + ".test-saved")
            failed_result_path.rename(saved_result_path)
            try:
                with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                     patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                    unconfirmed = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                      kind="pre-review", verify_models=False,
                                                      observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
                self.assertEqual(("uncertain", identifier, failed["phase_id"], "observe"),
                                 (unconfirmed["status"], unconfirmed["phase_id"],
                                  unconfirmed["failed_phase_id"], unconfirmed["next_action"]))
                self.assertEqual(identifier, unconfirmed["unresolved_operations"][0]["operation"])
            finally:
                saved_result_path.rename(failed_result_path)
            source = self.repo / "a.txt"
            original_source = source.read_bytes()
            try:
                source.write_bytes(original_source + b"\nchanged during observation\n")
                with patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
                     patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                    changed = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                 kind="pre-review", verify_models=False,
                                                 observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
                self.assertEqual(("uncertain", identifier, "observe"),
                                 (changed["status"], changed["phase_id"], changed["next_action"]))
                self.assertTrue(changed["observation"]["possibly_live"])
            finally:
                source.write_bytes(original_source)
        finally:
            release.touch()
        until = time.monotonic() + 30
        while time.monotonic() < until:
            terminal = attribution.journal.inspect_current(self.run / "operations", identifier)
            if terminal.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", terminal.get("status"), terminal)
        with guard.journal.open_directory(self.run / "operations") as directory:
            unresolved = guard.unresolved_attributions(directory, self.run / "operations", Path(self.contract),
                {"contract_sha256": workflow.sha(self.contract)}, inherited_policy=inherited)
        self.assertNotIn(identifier, [item["operation"] for item in unresolved])
        with patch.object(attribution, "require_current_attribution", side_effect=ValueError("worker binding changed")), \
             patch.object(attribution.phase, "finish", side_effect=AssertionError("Unexpected phase publication")), \
             patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
            unbound = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                           kind="pre-review", verify_models=False,
                                           observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
        self.assertEqual(("uncertain", identifier, "observe"),
                         (unbound["status"], unbound["phase_id"], unbound["next_action"]))
        self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
        stop_path = self.run / "operations" / "supervisor-stop.json"
        stop_path.write_text("{}")
        try:
            stopped = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False,
                                          observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
            self.assertEqual("uncertain", stopped["status"])
            self.assertIn("stop requested", stopped["reason"])
            self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
        finally:
            stop_path.unlink()
        for lock_path, directory_lock in ((self.run / "operations" / "gates-step.lock", False), (self.run, True)):
            descriptor = os.open(lock_path, os.O_RDONLY if directory_lock else os.O_RDWR)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(attribution.journal, "publish", side_effect=AssertionError("Unexpected attribution publication")), \
                     patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
                    busy = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                               kind="pre-review", verify_models=False,
                                               observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
                self.assertEqual(("uncertain", identifier, "observe"),
                                 (busy["status"], busy["phase_id"], busy["next_action"]))
            finally:
                os.close(descriptor)
        publish = attribution.journal.publish
        def stop_before_attribution(path, record, **kwargs):
            if Path(path).parent.name != "failed-check-attribution":
                return publish(path, record, **kwargs)
            stop_path.write_text("{}")
            try:
                return publish(path, record, **kwargs)
            finally:
                stop_path.unlink()
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "different-host-session"}), \
             patch.object(attribution.journal, "publish", side_effect=stop_before_attribution), \
             patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")):
            stopped = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False,
                                          observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
        self.assertEqual("uncertain", stopped["status"], stopped)
        self.assertIn("stop requested", stopped["reason"])
        self.assertTrue((self.run / "telemetry" / (identifier + "-end.json")).exists())
        self.assertFalse((self.run / "api" / "failed-check-attribution" / (identifier + ".json")).exists())
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "different-host-session"}), \
             patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
             patch.object(attribution.gates, "advance", side_effect=AssertionError("Unexpected check dispatch")):
            result = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                         kind="pre-review", verify_models=False,
                                         observe_phase_id=identifier, failed_phase_id=failed["phase_id"])
        self.assertEqual(("attributed", identifier), (result["status"], result["phase_id"]))
        self.assertTrue((self.run / "telemetry" / (identifier + "-end.json")).exists())
        self.assertEqual(task_bytes, task_path.read_bytes())
        self.assertEqual(history_before, workflow.history(self.run / "api"))
        self.assertEqual(budget_before, workflow.validate_history(str(self.contract), "api")["gate_fix_budget"])
        for name, (history, budget) in slices_before.items():
            self.assertEqual(history, workflow.history(self.run / "api" / "slices" / name))
            self.assertEqual(budget, workflow.review_budget_status(str(self.contract), "api", name))
        self.assertEqual(retries_before, set((self.run / "operations/controller-recovery").rglob("attempt-*.json")))
        value = attribution.workflow.contract(self.contract)
        context, _ = attribution.prepare(self.project, Path(self.contract), value, "api", "pre-review",
                                         failed_phase_id=failed["phase_id"])
        body = attribution.prompt(Path(self.contract), value, "api", "pre-review", context)
        additional = ((str(self.repo.resolve()), ("different-inherited-policy-fixture",)),)
        with attribution.workflow.state.controller_binding.scope(Path(self.contract), additional, workflow.sha(self.contract)), \
             patch.object(attribution.journal, "publish", side_effect=AssertionError("Unexpected attribution publication")):
            rejected = attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                          context, body, observe_deadline=original_deadline, verify_current_binding=True)
        self.assertTrue(rejected["reconciliation_required"])
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        def verify_before_publication(path, record, **kwargs):
            clock.now.return_value = future + timedelta(seconds=1)
            kwargs["before_link"]()
            self.fail("Publication was attempted after the original deadline")
        with patch.object(attribution.journal, "autonomous_deadline", return_value=future), \
             patch.object(attribution, "datetime") as clock, \
             patch.object(attribution.journal, "publish", side_effect=verify_before_publication) as publication:
            clock.now.return_value = future - timedelta(seconds=1)
            with self.assertRaisesRegex(ValueError, "deadline reached"):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=future, verify_current_binding=True)
            publication.assert_called_once()
        original_result = failed_result_path.read_bytes()
        def change_before_publication(path, record, **kwargs):
            failed_result_path.write_bytes(original_result + b" ")
            try:
                kwargs["before_link"]()
                self.fail("Publication was attempted after the failed check changed")
            finally:
                failed_result_path.write_bytes(original_result)
        with patch.object(attribution.journal, "publish", side_effect=change_before_publication):
            with self.assertRaises(ValueError):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=original_deadline, verify_current_binding=True)
        source = self.repo / "a.txt"
        original_source = source.read_bytes()
        def change_source_before_publication(path, record, **kwargs):
            source.write_bytes(original_source + b"\nchanged at publication\n")
            try:
                kwargs["before_link"]()
                self.fail("Publication was attempted after the source changed")
            finally:
                source.write_bytes(original_source)
        with patch.object(attribution.journal, "publish", side_effect=change_source_before_publication):
            with self.assertRaises(ValueError):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=original_deadline, verify_current_binding=True)
        end_path = self.run / "telemetry" / (identifier + "-end.json")
        original_end, original_seal = end_path.read_bytes(), attribution.workflow.seal_files
        def change_end_during_seal(paths, contract_value):
            if str(end_path) not in paths:
                return original_seal(paths, contract_value)
            end_path.write_bytes(original_end + b" ")
            try:
                return original_seal(paths, contract_value)
            finally:
                end_path.write_bytes(original_end)
        with patch.object(attribution.workflow, "seal_files", side_effect=change_end_during_seal), \
             patch.object(attribution.journal, "publish", side_effect=AssertionError("Unexpected attribution publication")):
            with self.assertRaisesRegex(ValueError, "changed between validation and sealing"):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=original_deadline, verify_current_binding=True)
        gate_lock = self.run / "operations" / "gates-step.lock"
        saved_gate_lock = gate_lock.with_name(gate_lock.name + ".test-saved")
        def replace_lock_before_publication(path, record, **kwargs):
            gate_lock.rename(saved_gate_lock)
            descriptor = os.open(gate_lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(descriptor)
            try:
                kwargs["before_link"]()
                self.fail("Publication was attempted after the gate lock changed")
            finally:
                gate_lock.unlink()
                saved_gate_lock.rename(gate_lock)
        with patch.object(attribution.journal, "publish", side_effect=replace_lock_before_publication):
            with self.assertRaisesRegex(ValueError, "serialization lock changed"):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=original_deadline, verify_current_binding=True)
        repo_locks = attribution.workflow.repo_handoffs.consumer_locks(value, "api", workflow=attribution.workflow,
                                                                      journal=attribution.journal)
        repo_lock = Path(repo_locks[0]["path"])
        saved_repo_lock = repo_lock.with_name(repo_lock.name + ".test-saved")
        def replace_repo_lock_before_publication(path, record, **kwargs):
            repo_lock.rename(saved_repo_lock)
            descriptor = os.open(repo_lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(descriptor)
            try:
                kwargs["before_link"]()
                self.fail("Publication was attempted after the repository lock changed")
            finally:
                repo_lock.unlink()
                saved_repo_lock.rename(repo_lock)
        with patch.object(attribution.journal, "publish", side_effect=replace_repo_lock_before_publication):
            with self.assertRaisesRegex(ValueError, "Repository lock changed"):
                attribution.finish(self.project, Path(self.contract), value, "api", "pre-review", identifier,
                                   context, body, observe_deadline=original_deadline, verify_current_binding=True)
        probe = load("recovery_probe")
        self.assertTrue(probe.ensure_history_lock(Path(self.contract), workflow=attribution.workflow,
                                                  journal=attribution.journal, runtime=attribution.runtime))
        recovery_lock = self.run / "operations" / "same-run-recovery.lock"
        lock_descriptor = os.open(recovery_lock, os.O_RDWR | os.O_NOFOLLOW)
        recovery_value = {**value, "autonomy": {**value["autonomy"], "recovery_retries": 1}}
        try:
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(attribution.journal, "publish", side_effect=AssertionError("Unexpected attribution publication")):
                with self.assertRaises(BlockingIOError):
                    attribution.finish(self.project, Path(self.contract), recovery_value, "api", "pre-review", identifier,
                                       context, body, observe_deadline=original_deadline, verify_current_binding=True)
        finally:
            os.close(lock_descriptor)

    def test_attribution_preflight_refusal_preserves_operation_for_reconciliation(self):
        self.fail_early = True
        self.prepare_integrated()
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
        self.assertEqual("failed", failed["phase_status"], failed)
        self.install_attributor("early.tests")
        failed_result = self.run / "operations" / (failed["phase_id"] + "-result.json")
        saved = failed_result.with_name(failed_result.name + ".test-saved")
        original_start = attribution.phase.start
        def start_without_result(*args, **kwargs):
            failed_result.rename(saved)
            try:
                started = original_start(*args, **kwargs)
                identifier = Path(started["task"]).name.removesuffix("-task.json")
                until = time.monotonic() + 60
                while time.monotonic() < until:
                    observed = attribution.journal.inspect(self.run / "operations", identifier)
                    if observed.get("status") == "finished":
                        break
                    time.sleep(.05)
                self.assertEqual("finished", observed.get("status"), observed)
                self.assertIn("Agent preflight failed", observed["result"].get("error", ""))
                self.assertFalse((self.run / "operations" / (identifier + "-process.json")).exists())
                return started
            finally:
                saved.rename(failed_result)
        with patch.object(attribution.phase, "start", side_effect=start_without_result):
            initial = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False)
        self.assertEqual("running", initial["status"], initial)
        blocked = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                      kind="pre-review", verify_models=False)
        self.assertEqual("blocked", blocked["status"], blocked)
        self.assertTrue(blocked["reconciliation_required"])
        self.assertIn("preflight refused dispatch", blocked["reason"])
        self.assertFalse((self.run / "telemetry" / (initial["phase_id"] + "-end.json")).exists())
        result_path = self.run / "operations" / (initial["phase_id"] + "-result.json")
        original_result = result_path.read_bytes()
        try:
            altered = json.loads(original_result)
            altered["error"] = "Agent preflight failed: Operation output changed after publication"
            result_path.write_text(json.dumps(altered))
            blocked = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="pre-review", verify_models=False)
            self.assertEqual("blocked", blocked["status"], blocked)
            self.assertTrue(blocked["reconciliation_required"])
            self.assertIn("preflight refused dispatch", blocked["reason"])
            self.assertFalse((self.run / "telemetry" / (initial["phase_id"] + "-end.json")).exists())
        finally:
            result_path.write_bytes(original_result)

    def run_step(self, module, args, **kwargs):
        result = module.advance(*args, **kwargs)
        deadline = time.monotonic() + 180
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = module.advance(*args, **kwargs)
        return result


class ObservationStopBoundaryTests(unittest.TestCase):
    def test_orders_first_start_and_refuses_missing_saved_lock(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("SHIP_TEST_TMPDIR")) as temporary, \
             patch.object(attribution.runtime, "guard"):
            run = Path(temporary)
            operations = run / "operations"
            operations.mkdir()
            contract = run / "contract.json"
            request = operations / "supervisor-request.lock"
            with attribution.observation_stop_boundary(contract):
                self.assertTrue(request.exists())
                other = os.open(request, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(other)
            request.unlink()
            (operations / "supervisor-config.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "request lock is missing"):
                with attribution.observation_stop_boundary(contract):
                    self.fail("A saved controller's missing lock was recreated")
            self.assertFalse(request.exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([ObservationStopBoundaryTests("test_orders_first_start_and_refuses_missing_saved_lock"),
                               SliceFailedAttributionTests("test_bound_resume_rejoins_stopped_live_attribution"),
                               SliceFailedAttributionTests("test_authorization_run_lock_respects_original_deadline"),
                               SliceFailedAttributionTests("test_historical_v1_authorization_and_reservation_remain_auditable"),
                               SliceFailedAttributionTests("test_historical_v1_authorization_with_exact_intent_remains_auditable"),
                               SliceFailedAttributionTests("test_independent_gate_attribution_binds_failure_and_original_writer"),
                               SliceFailedAttributionTests("test_independent_pre_review_attribution_binds_failure_and_original_writer"),
                               SliceFailedAttributionTests("test_attributed_pre_review_repairs_original_author_and_rechecks_slices"),
                               SliceFailedAttributionTests("test_attributed_pre_review_retries_confirmed_unstarted_author"),
                               SliceFailedAttributionTests("test_attributed_repository_gate_repairs_original_author_and_rechecks"),
                               SliceFailedAttributionTests("test_attributed_dependency_failure_repairs_its_original_author"),
                               SliceFailedAttributionTests("test_unavailable_live_attribution_rejoins_original_worker_without_spending_budget"),
                               SliceFailedAttributionTests("test_attribution_preflight_refusal_preserves_operation_for_reconciliation"),
                               SliceFailedAttributionTests("test_author_check_binds_real_guardian_until_process_group_exit")])

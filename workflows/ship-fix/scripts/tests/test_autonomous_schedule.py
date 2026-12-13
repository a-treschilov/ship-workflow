"""Exercise scheduler lifecycle scenarios and detached processes."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from autonomous_schedule_fixtures import author_script, gate_repair_script
from autonomous_schedule_fixtures import (
    AutonomousScheduleFixture, bootstrap, schedule, supervisor, workflow,
)


class AutonomousScheduleTests(AutonomousScheduleFixture, unittest.TestCase):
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
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("gates-passed", result["stage"])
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
        unsupported_proposal = json.loads(json.dumps(proposal))
        unsupported_proposal["contract"]["preflight_checks"]["api"][0] = {
            "id": "env.tests", "kind": "static", "verification": "inspect runtime"}
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys,time\nprompt=sys.stdin.read()\n'
            'if prompt.startswith("RESULT_MODE=proposal"):\n'
            '    p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            '    if len(p.read_text()) == 1: sys.exit(1)\n'
            'time.sleep(.4)\nanswer=(' + repr(json.dumps(proposal)) + ' if "Autonomous execution cannot run" in prompt else ('
            + repr(json.dumps(unsupported_proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
            + repr(json.dumps(invalid_proposal)) + ')) if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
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
        self.assertEqual(str(run / "contract.json"), json.loads(status_result.stdout).get("contract_path"))
        self.assertEqual("xxxx", counter.read_text())
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(2, len(validations))
        reasons = [json.loads(path.read_text())["reason"] for path in validations]
        self.assertTrue(any("environment" in reason for reason in reasons))
        self.assertTrue(any("preflight_checks/env.tests" in reason for reason in reasons))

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
            def main(argv):
                calls.append(None)
                if len(calls) == 1:
                    raise OSError("temporary IO failure")
                return real_runner.main(argv)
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
        self.assertTrue(all(item["status"] == "running" for item in launched), launched)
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
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "author-edited", self.project / "release-author"
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        pause = ('import time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
                 'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
                 'while not release.exists(): time.sleep(.02)\n')
        code = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer)
        self.executable.write_text(code.replace('rows = evidence / "rows.json"', pause + 'rows = evidence / "rows.json"'))
        args = (self.project, self.contract, "codex", str(self.executable))
        supervisor.start(*args)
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
            if outcome["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", outcome["status"])
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        release.touch()
        self.assertEqual("running", supervisor.start(*args)["status"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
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
        self.assertEqual("running", cli("start", "--host", "codex", "--executable", str(self.executable))["status"])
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
            if result["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", result["status"], result)
        release.touch()
        self.assertEqual("running", cli("resume")["status"])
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
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        with self.assertRaisesRegex(ValueError, "already running"):
            supervisor.start(*args)
        lock_path = self.run / "operations/supervisor.lock"
        saved_lock = lock_path.with_name("supervisor-original.lock")
        lock_path.rename(saved_lock)
        lock_path.touch(mode=0o600)
        try:
            with self.assertRaisesRegex(ValueError, "lock was replaced"):
                supervisor.status(self.contract)
            # A concurrent control operation can reject start before it reaches the replaced lock.
            with self.assertRaisesRegex(ValueError, "lock was replaced|already running"):
                supervisor.start(*args)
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
            if observed["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", observed["status"])
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])
        release.touch()
        self.assertEqual("running", supervisor.start(*args)["status"])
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
            if status.get("status") == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", status.get("status"), status)
        attempts = list((operations / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(1, len(attempts))
        resumed = supervisor.start(*args)
        self.assertEqual("running", resumed["status"])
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
            if status.get("status") == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", status.get("status"), status)
        self.assertEqual("Detached controller exited unexpectedly", status.get("reason"))
        self.assertEqual(2, len(list((operations / "controller-recovery").glob("*/attempt-*.json"))))


if __name__ == "__main__":
    unittest.main()

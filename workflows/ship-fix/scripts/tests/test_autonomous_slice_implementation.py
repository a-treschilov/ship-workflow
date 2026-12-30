"""Exercise a slice author's real operation-bound implementation handoff."""

import importlib.util
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import subprocess
from pathlib import Path
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_agent_review import SliceAgentReviewTests, workflow

path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_implementation.py"
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_implementation", path)
auto = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auto)
review_path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_review.py"
review_spec = importlib.util.spec_from_file_location("ship_test_slice_implementation_review", review_path)
slice_review = importlib.util.module_from_spec(review_spec)
review_spec.loader.exec_module(slice_review)
accept_path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_accept.py"
accept_spec = importlib.util.spec_from_file_location("ship_test_slice_implementation_accept", accept_path)
slice_accept = importlib.util.module_from_spec(accept_spec)
accept_spec.loader.exec_module(slice_accept)
checks_path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_checks.py"
checks_spec = importlib.util.spec_from_file_location("ship_test_slice_implementation_checks", checks_path)
slice_checks = importlib.util.module_from_spec(checks_spec)
checks_spec.loader.exec_module(slice_checks)
static_path = Path(__file__).resolve().parents[2] / "lib/autonomous_static_checks.py"
static_spec = importlib.util.spec_from_file_location("ship_test_slice_static_checks", static_path)
slice_static = importlib.util.module_from_spec(static_spec)
static_spec.loader.exec_module(slice_static)
repair_path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_repair.py"
repair_spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_repair", repair_path)
slice_repair = importlib.util.module_from_spec(repair_spec)
repair_spec.loader.exec_module(slice_repair)


def author_script():
    return '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
bound=json.loads(prompt.splitlines()[1])
task_path=bound["task_path"]
task=json.loads(pathlib.Path(task_path).read_text())
evidence=pathlib.Path(task["evidence_dir"])
evidence.mkdir(parents=True,exist_ok=True)
helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
call("begin-edit","a.txt")
(pathlib.Path(task["repo_path"])/"a.txt").write_text("a1\\n")
rows=evidence/"rows.json"
rows.write_text(json.dumps([{{"criterion_id":"fix.ac-1","part":"part a","assertion":"part asserted","status":"unverified","reason":"independent acceptance pending","runs":[]}}]))
matrix=call("matrix",str(rows)).split("matrix: ",1)[1]
draft=evidence/"draft.json"
draft.write_text(json.dumps({{"task":"implement","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
call("scope-check")
call("capsule-check",str(draft))
answer=json.dumps({{"status":"done","matrix":matrix,"capsule":str(draft)}})
for e in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(e))
'''.format(python=sys.executable)


class AutonomousSliceImplementationTests(SliceAgentReviewTests):
    def prepare_run(self, *, check_code=None, gate_code=None, checker=False, technical_retries=1, gate_fix_limit=3,
                    expanded_slice_scope=False, full_repair_policy=False, complete_inventory=False, scope_retries=2):
        if expanded_slice_scope:
            schedule = json.loads(Path(self.schedule).read_text())
            schedule["slices"][0]["write_scope"] = ["a*"]
            Path(self.schedule).write_text(json.dumps(schedule))
            self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True,
            "agent_implementation_required": True, "agent_slice_implementation_required": True}
        if full_repair_policy:
            self.c["telemetry_policy"].update(agent_repair_required=True, agent_gate_repair_required=True)
        if complete_inventory:
            self.c["telemetry_policy"].update(non_git_inventory_required=True, agent_checker_required=True,
                                              agent_plan_gap_required=True)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": gate_fix_limit, "technical_retries": technical_retries, "deadline_seconds": 86400}
        if complete_inventory:
            self.c["autonomy"]["scope_reconciliation_retries"] = scope_retries
        if checker:
            self.c["telemetry_policy"]["agent_checker_required"] = True
            self.c["criteria"][0]["kind"] = "static"
        if check_code is not None:
            self.c["pre_review_checks"]["api"][0].pop("command")
            self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", check_code]
        if gate_code is not None:
            self.c["required_gates"]["api"][0].pop("command")
            self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", gate_code]
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
            "description": "Fix the original scenario", "started_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()})
        if complete_inventory:
            path = Path(__file__).resolve().parents[2] / "lib/autonomous_setup.py"
            spec = importlib.util.spec_from_file_location("ship_test_gate_inventory_setup", path)
            setup = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(setup)
            descriptor = setup.descriptor_path(self.contract, "api")
            descriptor.parent.mkdir(parents=True, exist_ok=True)
            descriptor.write_text(json.dumps({"schema_version": 1, "run_id": self.run.name, "repo": "api",
                "contract_sha256": workflow.sha(self.contract), "scope": ["a.txt", "b.txt"],
                "source_scope": ["a.txt", "b.txt"], "excludes": []}))
            result = setup.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            self.assertEqual("initialized", result["status"], result)
            self.initial_repo = workflow.history(self.run / "api")[-1][2]["source_manifest"]
        else:
            self.repo_move("initialized", source_manifest=self.initial_repo)
        preflight = self.evidence("env.runtime", "static", source=self.initial_repo)
        self.repo_move("ready", source_manifest=self.initial_repo, preflight_path=self.save(
            "preflight.json", self.artifact(status="passed", evidence_paths=[preflight])))
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        if checker:
            (self.project / ".codex/agents/plan-checker.toml").write_text(
                'name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        reviewer_script = self.executable.read_text()
        self.executable.write_text(author_script())
        args = (self.project, self.contract, "api", "a", "codex", str(self.executable))
        return args, reviewer_script

    def run_step(self, module, args):
        result = module.advance(*args)
        deadline = time.monotonic() + 180
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = module.advance(*args)
        return result

    def test_initial_author_is_bound_and_historical_audit_rechecks_handoff(self):
        args, _ = self.prepare_run()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        event_path, event = workflow.history(self.run / "api/slices/a")[-1][1:]
        start_path = self.run / "telemetry" / (result["phase_id"] + "-start.json")
        start = json.loads(start_path.read_text())
        start["slice_author_source"]["scope_coverage"] = ["**"]
        start_path.write_text(json.dumps(start))
        event["artifact_hashes"][str(start_path)] = workflow.sha(start_path)
        event_path.write_text(json.dumps(event))
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_checkpoint_publication_interruption_reuses_slice_author(self):
        args, _ = self.prepare_run()
        initial = auto.advance(*args)
        identifier = initial["phase_id"]
        publish = auto.implementation.publish_once

        def interrupt_after_publication(contract, destination, value, **kwargs):
            result = publish(contract, destination, value, **kwargs)
            if destination.name == "checkpoint.json":
                raise OSError("controller interrupted after checkpoint")
            return result

        deadline = time.monotonic() + 120
        with patch.object(auto.implementation, "publish_once", side_effect=interrupt_after_publication):
            while time.monotonic() < deadline:
                time.sleep(.05)
                try:
                    result = auto.advance(*args)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
                self.assertIn(result["status"], {"running", "uncertain"}, result)
            else:
                self.fail("Slice author did not reach checkpoint publication")
        self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
        checkpoint = self.run / "api/slices/a/author" / identifier / "checkpoint.json"
        saved = checkpoint.read_bytes()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(identifier, result["phase_id"])
        self.assertEqual(saved, checkpoint.read_bytes())
        end = json.loads((self.run / "telemetry" / (identifier + "-end.json")).read_text())
        self.assertEqual("author-a", end["agent_id"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-slice-implement-*-task.json"))))
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def prepare_second_slice(self):
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')")
        first = self.run_step(auto, args)
        self.assertEqual("implemented", first["status"], first)
        checked = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", checked["status"], checked)
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        review_result = self.run_step(slice_review, args)
        self.assertEqual("reviewed", review_result["status"], review_result)
        slice_accept.advance(self.project, self.contract, "api", "a")
        self.executable.write_text(author_script().replace('a.txt', 'b.txt').replace('part a', 'part b').replace('author-a', 'author-b').replace('a1\\n', 'b1\\n'))
        return (self.project, self.contract, "api", "b", "codex", str(self.executable))

    def test_second_slice_author_preserves_and_recognizes_the_accepted_first_slice(self):
        second_args = self.prepare_second_slice()
        second = self.run_step(auto, second_args)
        stderr = self.run / "operations" / (second["phase_id"] + "-stderr")
        self.assertEqual("implemented", second["status"], {"result": second,
                                                          "stderr": stderr.read_text() if stderr.exists() else ""})
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        self.assertEqual("b1\n", (self.repo / "b.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])

    def test_second_slice_cannot_rewrite_an_accepted_sibling(self):
        second_args = self.prepare_second_slice()
        text = self.executable.read_text().replace(
            '(pathlib.Path(task["repo_path"])/"b.txt").write_text("b1\\n")',
            '(pathlib.Path(task["repo_path"])/"b.txt").write_text("b1\\n")\n'
            '(pathlib.Path(task["repo_path"])/"a.txt").write_text("unowned change\\n")')
        self.executable.write_text(text)
        second = self.run_step(auto, second_args)
        self.assertEqual("blocked", second["status"], second)
        self.assertEqual("unowned change\n", (self.repo / "a.txt").read_text())
        self.assertFalse(workflow.history(self.run / "api/slices/b"))

    def test_slice_pre_review_runs_declared_check_and_records_evidence(self):
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')")
        implemented = self.run_step(auto, args)
        self.assertEqual("implemented", implemented["status"], implemented)
        result = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", result["status"], result)
        self.assertEqual(1, len(result["evidence_paths"]))
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        reviewed = self.run_step(slice_review, args)
        self.assertEqual("reviewed", reviewed["status"], reviewed)
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_independent_static_slice_observation_binds_full_check_scope(self):
        self.c["pre_review_checks"]["api"][0]["kind"] = "static"
        dependency = self.root / "slice-input.txt"
        dependency.write_text("input\n")
        self.c["pre_review_checks"]["api"][0]["input_paths"] = [str(dependency)]
        args, reviewer_script = self.prepare_run(check_code="print('must not execute')")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        state_path = workflow.history(self.run / "api/slices/a")[-1][1]
        identifier = "auto-static-pre-review-" + workflow.sha(state_path)
        snapshot = self.run / "static-checks/api" / identifier / (workflow.state.digest("early.tests") + "-inputs") / "0.input"
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        self.executable.write_text(reviewer_script)
        self.response.write_text(json.dumps({"checks": [{"id": "early.tests", "status": "passed",
            "assertion": "The captured slice source is correct", "sites": ["a.txt", str(snapshot)], "reason": "Inspected source and input"}]}))
        call = lambda: slice_static.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                            stage="pre-review", slice_id="a", verify_models=False)
        result, deadline = call(), time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = call()
        self.assertEqual("observed", result["status"], result)
        evidence = json.loads(Path(result["evidence_paths"]["early.tests"]).read_text())
        self.assertEqual("a", evidence["static_check_slice_id"])
        source = json.loads(Path(evidence["after_manifest"]).read_text())
        self.assertTrue({"a.txt", "b.txt"} <= set(source["files"]))
        with self.assertRaisesRegex(ValueError, "different slice"):
            workflow.check_set(workflow.contract(self.contract), "api", "pre_review_checks",
                               [result["evidence_paths"]["early.tests"]], source, delivery=None, slice_id="b")
        checked = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", checked["status"], checked)
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_scheduler_dispatches_static_slice_before_its_pre_review_transition(self):
        self.c["pre_review_checks"]["api"][0]["kind"] = "static"
        self.c["pre_review_checks"]["api"].append({"id": "early.exec", "kind": "empirical",
            "verification": "execute fixture", "argv": [sys.executable, "-c", "print('slice check passed')"]})
        args, reviewer_script = self.prepare_run(check_code="raise SystemExit('must not run')")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        self.executable.write_text(reviewer_script)
        self.response.write_text(json.dumps({"checks": [{"id": "early.tests", "status": "passed",
            "assertion": "The slice is correct", "sites": ["a.txt"], "reason": "Inspected source"}]}))
        schedule_path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_static_slice_schedule", schedule_path)
        scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scheduler)
        original_load = scheduler.load
        def module_for(name):
            return slice_static if name == "autonomous_static_checks" else original_load(name)
        result, deadline = {"status": "running"}, time.monotonic() + 120
        with patch.object(scheduler, "load", side_effect=module_for), patch.object(slice_static.review, "ensure_models"):
            while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
                result = scheduler.step(self.project, self.contract, "codex", str(self.executable))
                time.sleep(.05)
        self.assertEqual("pre-review-passed", result.get("status"), result)
        event = workflow.history(self.run / "api/slices/a")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["pre_review_evidence_paths"]]
        evidence = next(item for item in records if item["kind"] == "static")
        self.assertEqual({("early.tests", "checker"), ("early.exec", "orchestrator")},
                         {(item["criterion_id"], item["producer"]) for item in records})
        self.assertEqual(("static", "checker", "a"),
                         (evidence["kind"], evidence["producer"], evidence["static_check_slice_id"]))
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        with self.assertRaisesRegex(ValueError, "independent of static"):
            workflow.require_independent_author(self.contract, workflow.contract(self.contract), "reviewer-id")
        inspection = Path(evidence["static_check_inspection_path"])
        original = inspection.read_bytes()
        inspection.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        inspection.write_bytes(original)
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewed = self.run_step(slice_review, args)
        self.assertEqual("reviewed", reviewed["status"], reviewed)
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_slice_repair_dispatch_rechecks_reviewed_source_after_phase_start(self):
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "inspect source",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        reviewed = self.run_step(slice_review, args)
        self.assertEqual("needs-fix", reviewed["status"], reviewed)
        previous = workflow.history(self.run / "api/slices/a")[-1][2]
        fields = {"phase": "review-fix", "repo": "api", "slice_id": "a", "action": "review-fix",
                  "agent_id": previous["author_agent_id"], "round": previous["latest_review_round"],
                  "previous_state_path": reviewed["state_path"], "previous_state_sha256": workflow.sha(reviewed["state_path"])}
        record = auto.phase.helper(self.project, self.contract, "slice-repair-test", "phase-start", fields)
        start = self.run / "telemetry/slice-repair-test-start.json"
        task = {"role": "implementer", "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                "phase_start_path": str(start), "phase_start_sha256": workflow.sha(start)}
        self.assertEqual(reviewed["state_path"], record["slice_repair_source"]["repair_state"]["path"])
        auto.phase.agent_operation.verify_repair_source(task)
        first_state = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = json.loads(Path(first_state["implementation_task_path"]).read_text())
        repair_task = self.run / "tasks/slice-repair-test.json"
        auto.implementation.artifact_helper(self.project, "init-task", "--contract", self.contract, "--repo", "api",
            "--touched", original_task["touched"], "--baseline", original_task["baseline_dir"],
            "--evidence-dir", self.run / "repair-evidence", "--out", repair_task, "--slice", "a",
            "--schedule", self.schedule, "--slice-phase-id", "slice-repair-test",
            "--findings", reviewed["review_path"], "--round-dir", self.run / "repair-round")
        auto.implementation.artifact_helper(self.project, "--task", repair_task, "scope-check")
        (self.repo / "a.txt").write_text("unrecorded edit\n")
        with self.assertRaises(ValueError):
            auto.phase.agent_operation.verify_repair_source(task)

    def test_slice_repair_resumes_after_checkpoint_publication(self):
        self.test_slice_repair_resumes_author_and_seals_finding_evidence(interrupt_checkpoint=True)

    def test_slice_repair_missing_handoff_file_is_blocked(self):
        self.test_slice_repair_resumes_author_and_seals_finding_evidence(missing_draft=True)

    def test_slice_repair_resumes_author_and_seals_finding_evidence(self, interrupt_checkpoint=False, missing_draft=False):
        from test_autonomous_repair import repair_script
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        reviewed = self.run_step(slice_review, args)
        self.assertEqual("needs-fix", reviewed["status"], reviewed)
        code = repair_script("author-a").replace("source.txt", "a.txt")
        if missing_draft:
            code = code.replace('answer = json.dumps(', 'draft.unlink()\nanswer = json.dumps(', 1)
        self.executable.write_text(code)
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            if interrupt_checkpoint:
                initial = slice_repair.advance(*args)
                identifier = initial["phase_id"]
                publish = slice_repair.implementation.publish_once
                def interrupt(contract, destination, value, **kwargs):
                    result = publish(contract, destination, value, **kwargs)
                    if destination.name == "checkpoint.json":
                        raise OSError("controller interrupted after checkpoint")
                    return result
                with patch.object(slice_repair.implementation, "publish_once", side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, "controller interrupted"):
                        self.run_step(slice_repair, args)
                self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
                checkpoint = self.run / "api/slices/a/repair" / identifier / "checkpoint.json"
                saved = checkpoint.read_bytes()
            result = self.run_step(slice_repair, args)
        if missing_draft:
            self.assertEqual("blocked", result["status"], result)
            end = self.run / "telemetry" / (result["phase_id"] + "-end.json")
            self.assertEqual("blocked", json.loads(end.read_text())["status"])
            return
        if interrupt_checkpoint:
            self.assertEqual(identifier, result["phase_id"])
            self.assertEqual(saved, checkpoint.read_bytes())
            self.assertEqual(1, workflow.history(self.run / "api/slices/a")[-1][2]["review_fix_count"])
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("fixed\n", (self.repo / "a.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        checked = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", checked["status"], checked)
        evidence_paths = json.loads(Path(result["applied_path"]).read_text())["applied"][0]["evidence_paths"]
        disposition = {"id": "api-1", "status": "resolved", "reason": "checked the correction",
                       "evidence_paths": evidence_paths}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 2, dispositions=[disposition])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        rechecked = self.run_step(slice_review, args)
        self.assertEqual("reviewed", rechecked["status"], rechecked)
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        applied = Path(result["applied_path"])
        applied.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def exercise_slice_repair_retry(self, *, partial=False, attempts=1, drift=False, no_identity=False, git=False):
        from test_autonomous_repair import repair_script
        if git:
            for command in (("init",), ("config", "user.name", "Workflow Test"),
                            ("config", "user.email", "workflow@example.invalid"), ("add", "."),
                            ("commit", "-m", "initial")):
                subprocess.run(["git", *command], cwd=self.repo, check=True, capture_output=True)
            self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
            self.bases = {"a": self.cap(["a.txt"], "base-a-git.json"),
                          "b": self.cap(["b.txt"], "base-b-git.json")}
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')", technical_retries=attempts)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        self.assertEqual("needs-fix", self.run_step(slice_review, args)["status"])
        marker = self.project / "first-repair-attempt"
        partial_edit = (''' bound=json.loads(prompt.splitlines()[1])
 task_path=bound["task_path"]
 task=json.loads(pathlib.Path(task_path).read_text())
 subprocess.run([sys.executable,"-I","-B",".agents/workflows/ship-fix/scripts/ship_artifacts.py",
                 "--task",task_path,"begin-edit","a.txt"],check=True,capture_output=True,text=True)
 (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial-"+str(counter)+"\\n")
''' if partial else "")
        output = (' sys.exit(9)\n' if no_identity else
                  ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                  '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                  '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                  ' sys.exit(0)\n')
        first = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                 'counter=int(marker.read_text()) if marker.exists() else 0\n'
                 'if counter < ' + str(attempts) + ':\n'
                 ' counter+=1\n marker.write_text(str(counter))\n'
                 + partial_edit + output)
        code = repair_script("author-a").replace("source.txt", "a.txt").replace("prompt = sys.stdin.read()\n",
                                                                                       "prompt = sys.stdin.read()\n" + first, 1)
        self.executable.write_text(code)
        if drift:
            original_start = slice_repair.phase.start
            def start_with_drift(*args, **kwargs):
                if "-retry-" in args[2]:
                    (self.repo / "a.txt").write_text("external change\n")
                return original_start(*args, **kwargs)
            with patch.object(slice_repair.implementation.review, "ensure_models"), \
                    patch.object(slice_repair.phase, "start", side_effect=start_with_drift):
                with self.assertRaises(ValueError):
                    self.run_step(slice_repair, args)
            self.assertEqual("external change\n", (self.repo / "a.txt").read_text())
            self.assertEqual("needs-fix", workflow.history(self.run / "api/slices/a")[-1][2]["status"])
            return
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        if partial and no_identity:
            self.assertEqual("blocked", result["status"], result)
            self.assertIn("Partial repair author identity was not observed", result["reason"])
            self.assertEqual("partial-1\n", (self.repo / "a.txt").read_text())
            self.assertEqual("needs-fix", workflow.history(self.run / "api/slices/a")[-1][2]["status"])
            return
        if partial:
            self.assertEqual("edited-unverified", result["status"], result)
            self.assertEqual("fixed\n", (self.repo / "a.txt").read_text())
            recoveries = list((self.run / "api/slices/a/repair").glob("*/recovery.json"))
            self.assertEqual(attempts, len(recoveries))
            record = json.loads(recoveries[0].read_text())
            self.assertEqual(["a.txt"], record["changed_paths"])
            self.assertEqual(["api-1"], record["finding_ids"])
            event = workflow.history(self.run / "api/slices/a")[-1][2]
            original = json.loads(Path(event["base_manifest"]).read_text())
            self.assertEqual(hashlib.sha256(b"a0\n").hexdigest(), original["files"]["a.txt"]["sha256"])
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(attempts, result["technical_retries_used"])
        self.assertEqual(1, workflow.history(self.run / "api/slices/a")[-1][2]["review_fix_count"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        if partial:
            data = json.loads(recoveries[0].read_text())
            data["changed_paths"] = ["b.txt"]
            recoveries[0].write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_slice_repair_retries_unsubmitted_failure_without_consuming_a_review_pass(self):
        self.exercise_slice_repair_retry()

    def test_slice_repair_retries_failed_host_without_agent_identity_on_unchanged_source(self):
        self.exercise_slice_repair_retry(no_identity=True)

    def test_partial_slice_repair_without_observed_author_preserves_work(self):
        self.exercise_slice_repair_retry(partial=True, no_identity=True)

    def test_partial_slice_repair_is_recovered_without_losing_its_baseline(self):
        self.exercise_slice_repair_retry(partial=True)

    def test_multiple_partial_slice_repairs_preserve_the_recovery_chain(self):
        self.exercise_slice_repair_retry(partial=True, attempts=2)

    def test_partial_slice_repair_rejects_source_drift_before_retry(self):
        self.exercise_slice_repair_retry(partial=True, drift=True)

    def test_git_partial_slice_repair_preserves_baseline_and_history(self):
        self.exercise_slice_repair_retry(partial=True, git=True)

    def test_dependency_change_after_check_prevents_slice_review(self):
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        (self.repo / "b.txt").write_text("changed dependency\n")
        self.executable.write_text(reviewer_script)
        with self.assertRaises(ValueError):
            slice_review.advance(*args)
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api/slices/a")[-1][2]["status"])

    def test_failed_slice_check_does_not_advance_the_lifecycle(self):
        args, _ = self.prepare_run(check_code="raise SystemExit(4)")
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        result = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("failed", result["phase_status"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual(["early.tests"], [failure["id"] for failure in result["repairable_failures"]])
        self.assertEqual(result["evidence_paths"]["early.tests"], result["repairable_failures"][0]["path"])
        failure = result["repairable_failures"][0]
        self.assertEqual(workflow.sha(failure["source_path"]), failure["source_sha256"])
        self.assertEqual(workflow.sha(failure["capture_scope_path"]), failure["capture_scope_sha256"])
        self.assertEqual("implemented", workflow.history(self.run / "api/slices/a")[-1][2]["status"])

    def test_failed_slice_check_can_pass_on_bounded_retry(self):
        marker = self.project / "slice-check-attempt"
        code = ("import pathlib,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                "present=p.exists(); p.touch(); sys.exit(0 if present else 1)")
        args, _ = self.prepare_run(check_code=code, technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        result = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", result["status"], result)
        self.assertIn("-retry-1", result["phase_id"])
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_slice_check_retry_rejects_rewritten_failure(self):
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        until = time.monotonic() + 180
        while time.monotonic() < until:
            result = slice_checks.advance(self.project, self.contract, "api", "a")
            if result.get("reason") == "Retrying failed slice check":
                break
            time.sleep(.05)
        else:
            self.fail("Slice check did not reach its retry decision")
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
        value = workflow.contract(str(self.contract))
        state_path = workflow.history(self.run / "api/slices/a")[-1][1]
        state_hash = workflow.guarded_sha(state_path, value)
        self.assertEqual(1, slice_checks.check_attempt(Path(self.contract), value, "api", "a", state_hash))
        self.assertEqual(1, slice_checks.check_attempt(Path(self.contract), value, "api", "a", state_hash))
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        output.write_text('{}')
        with self.assertRaises(ValueError):
            slice_checks.advance(self.project, self.contract, "api", "a")

    def test_slice_check_does_not_retry_mixed_failed_and_unsupported(self):
        extra = dict(self.c["pre_review_checks"]["api"][0])
        extra["id"] = "early.unsupported"
        extra["kind"] = "static"
        extra.pop("command", None)
        extra.pop("argv", None)
        self.c["pre_review_checks"]["api"].append(extra)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        result = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(0, result["technical_retries_used"])
        self.assertEqual("failed", result["checks"]["early.tests"]["status"])
        self.assertEqual("unsupported", result["checks"]["early.unsupported"]["status"])

    def test_slice_failure_proof_refuses_changed_dependency(self):
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        result = slice_checks.advance(self.project, self.contract, "api", "a")
        self.assertEqual("running", result["status"], result)
        until = time.monotonic() + 180
        while time.monotonic() < until:
            observed = slice_checks.journal.inspect(self.run / "operations", result["phase_id"])
            if observed["status"] == "finished":
                break
            time.sleep(.05)
        else:
            self.fail("Slice check did not finish")
        (self.repo / "b.txt").write_text("dependency changed after check\n")
        try:
            result = slice_checks.advance(self.project, self.contract, "api", "a")
        except ValueError:
            return
        self.fail(str(result))

    def test_slice_failure_proof_rejects_rewritten_capture_scope(self):
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        result = slice_checks.advance(self.project, self.contract, "api", "a")
        self.assertEqual("running", result["status"], result)
        until = time.monotonic() + 180
        while time.monotonic() < until:
            observed = slice_checks.journal.inspect(self.run / "operations", result["phase_id"])
            if observed["status"] == "finished":
                break
            time.sleep(.05)
        else:
            self.fail("Slice check did not finish")
        scope_path = self.run / "pre-review" / "api" / result["phase_id"] / "capture-scope.json"
        scope_path.write_text(json.dumps(["a.txt"]))
        with self.assertRaises(ValueError):
            slice_checks.advance(self.project, self.contract, "api", "a")

    def test_bound_slice_failure_seals_its_handoff(self):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_bound_slice_gate_failure", path)
        failure = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(failure)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with slice_checks.runtime.state.controller_binding.scope(self.contract, policy, selected):
                result = slice_checks.advance(self.project, self.contract, "api", "a")
            if result["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        with slice_checks.runtime.state.controller_binding.scope(self.contract, policy, selected):
            value = workflow.contract(str(self.contract))
            published = failure.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                        workflow=workflow, checks=slice_checks)
            record = published["record"]
            marker = self.run / "operations" / (result["phase_id"] + "-handoff-complete.json")
            self.assertEqual(workflow.sha(marker), record["artifact_hashes"][str(marker)])
            marker.write_bytes(marker.read_bytes() + b" ")
            with self.assertRaises(ValueError):
                failure.verify_historical(Path(self.contract), value, "api", "a", published["path"],
                                          published["sha256"], record["state_path"], workflow=workflow,
                                          checks=slice_checks)

    def test_bound_slice_failure_seals_handoffs_for_both_attempts(self):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_bound_slice_retry_failure", path)
        failure = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(failure)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with slice_checks.runtime.state.controller_binding.scope(self.contract, policy, selected):
                result = slice_checks.advance(self.project, self.contract, "api", "a")
            if result["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"))
        with slice_checks.runtime.state.controller_binding.scope(self.contract, policy, selected):
            value = workflow.contract(str(self.contract))
            published = failure.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                        workflow=workflow, checks=slice_checks)
        record = published["record"]
        markers = list((self.run / "operations").glob("auto-slice-pre-review-*-handoff-complete.json"))
        self.assertEqual(2, len(markers))
        for marker in markers:
            self.assertEqual(workflow.sha(marker), record["artifact_hashes"][str(marker)])
        historical_value = workflow.contract(str(self.contract), inherited_policy=policy, expected_sha256=selected)
        verify_args = (Path(self.contract), historical_value, "api", "a", published["path"],
                       published["sha256"], record["state_path"])
        self.assertEqual(record, failure.verify_historical(*verify_args, workflow=workflow, checks=slice_checks))
        prior = next(marker for marker in markers if "-retry-" not in marker.name)
        prior.write_bytes(prior.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            failure.verify_historical(*verify_args, workflow=workflow, checks=slice_checks)

    def test_slice_failure_candidate_binds_operation_and_source(self):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_failure", path)
        binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binding)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        failed = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", failed["status"], failed)
        value = workflow.contract(str(self.contract))
        record = binding.prepare(Path(self.project), Path(self.contract), value, "api", "a",
                                 workflow=workflow, checks=slice_checks)
        self.assertEqual(["early.tests"], [item["id"] for item in record["failures"]])
        self.assertEqual(record["state_sha256"], record["artifact_hashes"][record["state_path"]])
        self.assertEqual(record["schedule_sha256"], record["artifact_hashes"][record["schedule_path"]])
        self.assertEqual(record, binding.prepare(Path(self.project), Path(self.contract), value, "api", "a",
                                                workflow=workflow, checks=slice_checks))
        published = binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                    workflow=workflow, checks=slice_checks)
        self.assertEqual(record, published["record"])
        self.assertEqual(workflow.sha(published["path"]), published["sha256"])
        self.assertEqual(published, binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                                    workflow=workflow, checks=slice_checks))
        args = (Path(self.contract), value, "api", "a", published["path"], published["sha256"], record["state_path"])
        self.assertEqual(record, binding.verify_historical(*args, workflow=workflow, checks=slice_checks))
        author_path = Path(__file__).resolve().parents[2] / "lib/slice_author_binding.py"
        author_spec = importlib.util.spec_from_file_location("ship_test_gate_author_binding", author_path)
        author_binding = importlib.util.module_from_spec(author_spec)
        author_spec.loader.exec_module(author_binding)
        reference = {"path": published["path"], "sha256": published["sha256"]}
        observed = author_binding.observe(self.contract, value, "api", "a", workflow=workflow,
                                           repair_state=record["state_path"], gate_failure=reference)
        at = datetime.now(timezone.utc).isoformat()
        sealed = author_binding.verify_historical(self.contract, value, "api", "a", observed, at, workflow=workflow)
        self.assertIn(published["path"], sealed)
        before_failure = (workflow.timestamp(at) - timedelta(days=1)).isoformat()
        with self.assertRaises(ValueError):
            author_binding.verify_historical(self.contract, value, "api", "a", observed, before_failure,
                                              workflow=workflow)
        forged = dict(observed)
        forged["gate_failure"] = {**reference, "sha256": "0" * 64}
        with self.assertRaises(ValueError):
            author_binding.verify_historical(self.contract, value, "api", "a", forged, at, workflow=workflow)
        with self.assertRaises(ValueError):
            author_binding.observe(self.contract, value, "api", "a", workflow=workflow, gate_failure=reference)
        with self.assertRaises(ValueError):
            author_binding.observe(self.contract, value, "api", "a", workflow=workflow,
                                   repair_state=record["state_path"])
        with self.assertRaises(ValueError):
            binding.verify_historical(*args[:-1], str(self.run / "api/slices/a/state-2.json"), workflow=workflow, checks=slice_checks)
        with self.assertRaises(ValueError):
            binding.verify_historical(*args[:5], "0" * 64, args[6], workflow=workflow, checks=slice_checks)
        (self.repo / "b.txt").write_text("changed after check\n")
        (self.repo / "a.txt").write_text("repaired slice\n")
        self.assertEqual(record, binding.verify_historical(*args, workflow=workflow, checks=slice_checks))
        self.assertEqual(sealed, author_binding.verify_historical(self.contract, value, "api", "a", observed, at,
                                                                  workflow=workflow))
        with self.assertRaises(ValueError):
            author_binding.observe(self.contract, value, "api", "a", workflow=workflow,
                                   repair_state=record["state_path"], gate_failure=reference)
        with self.assertRaises(ValueError):
            binding.prepare(Path(self.project), Path(self.contract), value, "api", "a",
                            workflow=workflow, checks=slice_checks)
        Path(record["failures"][0]["path"]).write_text("{}")
        with self.assertRaises(ValueError):
            binding.verify_historical(*args, workflow=workflow, checks=slice_checks)

    def test_published_slice_failure_is_not_rewritten(self):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_failure_immutable", path)
        binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binding)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        value = workflow.contract(str(self.contract))
        published = binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                    workflow=workflow, checks=slice_checks)
        Path(published["path"]).write_text("{}")
        with self.assertRaises(ValueError):
            binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                            workflow=workflow, checks=slice_checks)

    def test_slice_failure_with_static_check_preserves_earlier_attempts(self):
        self.test_slice_failure_preserves_earlier_check_attempts(static=True)

    def test_slice_failure_preserves_earlier_check_attempts(self, static=False):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_failure_retry_history", path)
        binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binding)
        if static:
            self.c["pre_review_checks"]["api"].append({"id": "early.static", "kind": "static", "verification": "inspect"})
        args, reviewer_script = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        if static:
            (self.project / ".codex/agents/plan-checker.toml").write_text(
                'name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
            self.executable.write_text(reviewer_script)
            self.response.write_text(json.dumps({"checks": [{"id": "early.static", "status": "passed",
                "assertion": "Source is present", "sites": ["a.txt"], "reason": "Inspected source"}]}))
            deadline, observed = time.monotonic() + 90, {"status": "running"}
            while observed.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
                observed = slice_static.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                                stage="pre-review", slice_id="a", verify_models=False)
                time.sleep(.05)
            self.assertEqual("observed", observed.get("status"), observed)
            evidence_path = Path(observed["evidence_paths"]["early.static"])
            original_evidence = evidence_path.read_bytes()
            evidence_path.write_text("{}")
            blocked = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
            self.assertEqual(("blocked", 0), (blocked["status"], blocked["technical_retries_used"]), blocked)
            evidence_path.write_bytes(original_evidence)
        result = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"))
        value = workflow.contract(str(self.contract))
        published = binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                    workflow=workflow, checks=slice_checks)
        record = published["record"]
        original = result["phase_id"].removesuffix("-retry-1")
        output = self.run / "operations" / (original + "-stdout")
        self.assertIn(str(output), record["artifact_hashes"])
        args = (Path(self.contract), value, "api", "a", published["path"], published["sha256"], record["state_path"])
        self.assertEqual(record, binding.verify_historical(*args, workflow=workflow, checks=slice_checks))
        if static:
            self.assertIn(str(evidence_path), record["artifact_hashes"])
            (self.repo / "a.txt").write_text("authorized later change\n")
            self.assertEqual(record, binding.verify_historical(*args, workflow=workflow, checks=slice_checks))
            evidence_path.write_text("{}")
            with self.assertRaises(ValueError):
                binding.verify_historical(*args, workflow=workflow, checks=slice_checks)
            evidence_path.write_bytes(original_evidence)
        output.write_text("{}")
        with self.assertRaises(ValueError):
            binding.verify_historical(*args, workflow=workflow, checks=slice_checks)
        altered = json.loads(Path(published["path"]).read_text())
        altered["artifact_hashes"][str(output)] = workflow.sha(output)
        Path(published["path"]).write_text(json.dumps(altered))
        with self.assertRaises(ValueError):
            binding.verify_historical(*args[:5], workflow.sha(published["path"]), args[6],
                                      workflow=workflow, checks=slice_checks)

    def test_slice_gate_reservation_consumes_repository_budget_once(self):
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation"):
            spec = importlib.util.spec_from_file_location("ship_test_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation = modules
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        before = workflow.validate_history(str(self.contract), "api")["gate_fix_budget"]
        result = reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                     checks=slice_checks, failure=failure)
        after = workflow.validate_history(str(self.contract), "api")["gate_fix_budget"]
        self.assertEqual(before["current_used_attempts"] + 1, after["current_used_attempts"])
        self.assertEqual(before["remaining_attempts"] - 1, after["remaining_attempts"])
        author_path = lib / "slice_author_binding.py"
        spec = importlib.util.spec_from_file_location("ship_test_reserved_author_binding", author_path)
        binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binding)
        reference = result["reservation"]
        observation = binding.observe(self.contract, workflow.contract(str(self.contract)), "api", "a",
            workflow=workflow, repair_state=reference["slice_state_path"],
            gate_failure={"path": reference["path"], "sha256": reference["sha256"]})
        self.assertEqual(result["state_path"], observation["ready_state"]["path"])
        self.assertEqual(result, reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                                    checks=slice_checks, failure=failure))
        self.assertEqual(after, workflow.validate_history(str(self.contract), "api")["gate_fix_budget"])
        successor = {**workflow.contract(str(self.contract)), "run_id": "successor"}
        lineage = workflow.GateFixLineage(successor, "api")
        lineage.audit(Path(self.contract), set())
        self.assertEqual(1, lineage.summary(0)["historical_used_attempts"])
        prior = workflow.history(self.run / "api/slices/a")[-1][2]
        self.move_slice("a", "blocked", prior["touched"], base_manifest=prior["base_manifest"], reason="test later state")
        self.assertEqual(after, workflow.validate_history(str(self.contract), "api")["gate_fix_budget"])
        state_path = Path(result["state_path"])
        state = json.loads(state_path.read_text())
        state["gate_fix_count"] = 0
        state_path.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            workflow.validate_history(str(self.contract), "api")

    def test_slice_gate_reservation_refuses_exhausted_budget(self):
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation"):
            spec = importlib.util.spec_from_file_location("ship_test_exhausted_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation = modules
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0, gate_fix_limit=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        before = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                checks=slice_checks, failure=failure)
        self.assertEqual(before, workflow.history(self.run / "api"))

    def test_slice_gate_reservation_obeys_run_deadline(self):
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation"):
            spec = importlib.util.spec_from_file_location("ship_test_deadline_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation = modules
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        before = workflow.history(self.run / "api")
        with patch.object(slice_checks.journal, "autonomous_deadline",
                          return_value=datetime.now(timezone.utc) - timedelta(seconds=1)):
            with self.assertRaises(TimeoutError):
                reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                    checks=slice_checks, failure=failure)
        self.assertEqual(before, workflow.history(self.run / "api"))

    def test_concurrent_slice_gate_reservations_consume_one_attempt(self):
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation"):
            spec = importlib.util.spec_from_file_location("ship_test_concurrent_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation = modules
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0, gate_fix_limit=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        def reserve():
            return reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                       checks=slice_checks, failure=failure)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(1, workflow.validate_history(str(self.contract), "api")["gate_fix_budget"]["current_used_attempts"])

    def test_slice_gate_author_dispatch_rechecks_reserved_source(self):
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation"):
            spec = importlib.util.spec_from_file_location("ship_test_dispatch_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation = modules
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        reserved = reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                       checks=slice_checks, failure=failure)
        ref = reserved["reservation"]
        previous = workflow.history(self.run / "api/slices/a")[-1][2]
        fields = {"phase": "gate-fix", "repo": "api", "slice_id": "a", "action": "gate-fix",
                  "agent_id": previous["author_agent_id"], "previous_state_path": ref["slice_state_path"],
                  "previous_state_sha256": ref["slice_state_sha256"], "gate_reservation_state_path": reserved["state_path"],
                  "gate_reservation_state_sha256": workflow.sha(reserved["state_path"])}
        identifier = "auto-slice-gate-fix-" + fields["gate_reservation_state_sha256"]
        with self.assertRaises(ValueError):
            auto.phase.helper(self.project, self.contract, "slice-gate-wrong-reservation", "phase-start",
                              {**fields, "gate_reservation_state_sha256": "0" * 64})
        with self.assertRaises(ValueError):
            auto.phase.helper(self.project, self.contract, identifier, "phase-start",
                              {**fields, "agent_id": "another-author"})
        start = self.run / "telemetry" / (identifier + "-start.json")
        record = auto.phase.helper(self.project, self.contract, identifier, "phase-start", fields)
        self.assertEqual(ref["path"], record["slice_repair_source"]["gate_failure"]["path"])
        task = {"role": "implementer", "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                "phase_start_path": str(start), "phase_start_sha256": workflow.sha(start)}
        auto.phase.agent_operation.verify_repair_source(task)
        original = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = json.loads(Path(original["implementation_task_path"]).read_text())
        artifact_task = self.run / "tasks" / (identifier + ".json")
        auto.implementation.artifact_helper(self.project, "init-task", "--contract", self.contract, "--repo", "api",
            "--touched", original_task["touched"], "--baseline", original_task["baseline_dir"],
            "--evidence-dir", self.run / "gate-repair-evidence", "--out", artifact_task, "--slice", "a",
            "--schedule", self.schedule, "--slice-phase-id", identifier)
        auto.implementation.artifact_helper(self.project, "--task", artifact_task, "scope-check")
        (self.repo / "b.txt").write_text("changed after phase start\n")
        with self.assertRaises(ValueError):
            auto.phase.agent_operation.verify_repair_source(task)
        with self.assertRaises(ValueError):
            auto.implementation.artifact_helper(self.project, "--task", artifact_task, "scope-check")

    def test_slice_gate_repair_runs_author_and_rechecks_slice(self, retry_author=False, partial_author=False, new_file=False,
                                                             git=False, unregistered=False, mixed_unregistered=False,
                                                             interrupt_checkpoint=False, interrupt_reconciliation=False):
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
        spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_gate_repair", path)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        if git:
            for command in (("init",), ("config", "user.name", "Workflow Test"),
                            ("config", "user.email", "workflow@example.invalid"), ("add", "."), ("commit", "-m", "initial")):
                subprocess.run(["git", *command], cwd=self.repo, check=True, capture_output=True)
            self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
            self.bases = {"a": self.cap(["a.txt"], "base-a-git.json"), "b": self.cap(["b.txt"], "base-b-git.json")}
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path('a.txt').read_text()=='a2\\n' else 1)"
        partial_rounds = int(partial_author)
        args, reviewer_script = self.prepare_run(check_code=code,
                                                  technical_retries=max(1 if retry_author or mixed_unregistered else 0, partial_rounds),
                                                  expanded_slice_scope=new_file, full_repair_policy=True,
                                                  complete_inventory=unregistered, scope_retries=1 if mixed_unregistered else 2)
        if workflow.state.controller_binding.current() is None:
            self.enterContext(workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract)))
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        script = '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
bound=json.loads(prompt.splitlines()[1])
task_path=bound["task_path"]
task=json.loads(pathlib.Path(task_path).read_text())
evidence=pathlib.Path(task["evidence_dir"])
evidence.mkdir(parents=True,exist_ok=True)
helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
call("begin-edit","a.txt")
(pathlib.Path(task["repo_path"])/"a.txt").write_text("a2\\n")
draft=evidence/"draft.json"
draft.write_text(json.dumps({{"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
call("scope-check")
call("capsule-check",str(draft))
answer=json.dumps({{"status":"done","capsule":str(draft)}})
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        if retry_author:
            marker = self.project / "first-gate-author-attempt"
            first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                     ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                     ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                     ' sys.exit(0)\n')
            script = script.replace('prompt=sys.stdin.read()\n', 'prompt=sys.stdin.read()\n' + first, 1)
        if partial_author:
            marker = self.project / "first-gate-partial-attempt"
            first = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                     'number=int(marker.read_text()) if marker.exists() else 0\n'
                     'if number < ' + str(partial_rounds) + ':\n'
                     ' if number: assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial-"+str(number)+"\\n"\n'
                     ' marker.write_text(str(number+1))\n'
                     ' call("begin-edit","a.txt")\n'
                     ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial-"+str(number+1)+"\\n")\n'
                     ' call("scope-check")\n'
                     ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                     ' sys.exit(0)\n'
                     'assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial-"+str(number)+"\\n"\n')
            script = script.replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1)
        if unregistered:
            marker = self.project / "first-gate-unregistered-completed"
            edit = (' (pathlib.Path(task["repo_path"])/"a-new.txt").unlink()\n' if unregistered == "deleted" else
                    ' (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("unregistered\\n")\n')
            condition = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'number=int(marker.read_text()) if marker.exists() else 0\n'
                         'if number < 2:\n marker.write_text(str(number+1))\n' if mixed_unregistered else
                         'if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n')
            first = (condition + edit +
                     ' first=evidence/"unregistered-draft.json"; first.write_text("{}")\n'
                     ' answer=json.dumps({"status":"done","capsule":str(first)})\n'
                     + (' if number==0: answer="not json"\n' if mixed_unregistered else '') +
                     ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                     ' sys.exit(0)\n'
                     'call("adopt-edit","a-new.txt")\n')
            script = script.replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1)
        if new_file and not unregistered:
            if partial_author:
                script = script.replace(' call("scope-check")\n', ' call("begin-edit","a-new.txt")\n'
                    ' (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("new\\n")\n call("scope-check")\n', 1)
            else:
                script = script.replace('call("scope-check")\n', 'call("begin-edit","a-new.txt")\n'
                    '(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("new\\n")\ncall("scope-check")\n', 1)
        self.executable.write_text(script)
        advance = gate.advance
        gate.advance = lambda *values, **_: advance(*values, verify_models=False)
        schedule_path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        schedule_spec = importlib.util.spec_from_file_location("ship_test_slice_gate_schedule", schedule_path)
        schedule = importlib.util.module_from_spec(schedule_spec)
        schedule_spec.loader.exec_module(schedule)
        original_load = schedule.load
        def load_module(name):
            return gate if name == "autonomous_slice_gate_repair" else original_load(name)
        with patch.object(schedule, "load", side_effect=load_module):
            if interrupt_checkpoint or interrupt_reconciliation:
                publish = gate.implementation.publish_once
                def interrupt(contract, destination, value, **kwargs):
                    result = publish(contract, destination, value, **kwargs)
                    expected = "reconciliation.json" if interrupt_reconciliation else "checkpoint.json"
                    if destination.name == expected:
                        raise OSError("controller interrupted after publication")
                    return result
                with patch.object(gate.implementation, "publish_once", side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, "controller interrupted"):
                        repaired = schedule.step(self.project, self.contract, "codex", str(self.executable))
                        deadline = time.monotonic() + 600
                        while repaired["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                            time.sleep(.05)
                            repaired = schedule.step(self.project, self.contract, "codex", str(self.executable))
                tasks = list((self.run / "operations").glob("auto-slice-gate-fix-*-task.json"))
                self.assertEqual(1, len(tasks))
                identifier = tasks[0].name.removesuffix("-task.json")
                self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
                name = "reconciliation.json" if interrupt_reconciliation else "checkpoint.json"
                checkpoint = self.run / "api/slices/a/gate-repair" / identifier / name
                saved = checkpoint.read_bytes()
            repaired = schedule.step(self.project, self.contract, "codex", str(self.executable))
            deadline = time.monotonic() + 600
            while repaired["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.05)
                repaired = schedule.step(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("edited-unverified", repaired["status"], repaired)
        if interrupt_checkpoint or interrupt_reconciliation:
            if interrupt_checkpoint:
                self.assertEqual(identifier, repaired["phase_id"])
            self.assertEqual(saved, checkpoint.read_bytes())
            tasks = list((self.run / "operations").glob("auto-slice-gate-fix-*-task.json"))
            self.assertEqual(2 if interrupt_reconciliation else 1, len(tasks))
            self.assertEqual(1, workflow.validate_history(str(self.contract), "api")["gate_fix_budget"]["current_used_attempts"])
        if retry_author or partial_author or unregistered:
            self.assertTrue(repaired["phase_id"].endswith("-retry-" + str(2 if mixed_unregistered else partial_rounds or 1)))
        self.assertEqual("a2\n", (self.repo / "a.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        reviewed_paths = ["a.txt", "a-new.txt"] if new_file else ["a.txt"]
        body = json.loads(Path(self.slice_review("a", reviewed_paths, 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        self.assertEqual("reviewed", self.run_step(slice_review, args)["status"])
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        if new_file:
            original = workflow.history(self.run / "api/slices/a")[0][2]
            touched_path = Path(json.loads(Path(original["implementation_task_path"]).read_text())["touched"])
            saved_touched = touched_path.read_bytes()
            touched_path.write_text(json.dumps([*json.loads(saved_touched), "a-unauthorized.txt"]))
            with self.assertRaises(ValueError):
                workflow.audit_slice_history(self.contract, "api", "a", strict=True)
            touched_path.write_text("[]")
            with self.assertRaises(ValueError):
                workflow.audit_slice_history(self.contract, "api", "a", strict=True)
            touched_path.write_bytes(saved_touched)
        (self.run / "telemetry" / (repaired["phase_id"] + "-end.json")).write_text("{}")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_slice_gate_repair_resumes_after_checkpoint_publication(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(interrupt_checkpoint=True)

    def test_slice_gate_repair_resumes_after_reconciliation_publication(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True, unregistered=True,
                                                                  interrupt_reconciliation=True)

    def test_slice_gate_repair_retries_unchanged_technical_failure(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(retry_author=True)

    def test_slice_gate_repair_recovers_partial_author_failure(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(partial_author=True)

    def test_slice_gate_repair_recovers_multiple_partial_failures(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(partial_author=2)

    def test_slice_gate_repair_can_add_file_in_author_scope(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True)

    def test_git_slice_gate_repair_recovers_partial_author_failure(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(partial_author=True, git=True)

    def test_slice_gate_partial_recovery_keeps_new_registered_file(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(partial_author=True, new_file=True)

    def test_slice_gate_reconciles_completed_author_with_separate_scope_budget(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True, unregistered=True)

    def test_slice_gate_accounts_technical_and_scope_retries_separately(self):
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True, unregistered=True, mixed_unregistered=True)

    def test_slice_gate_reconciliation_preserves_existing_user_baseline(self):
        (self.repo / "a-new.txt").write_text("existing user work\n")
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True, unregistered=True)
        records = list((self.run / "api/slices/a/gate-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        data = json.loads(records[0].read_text())
        self.assertEqual(hashlib.sha256(b"existing user work\n").hexdigest(), data["baseline"]["state"]["sha256"])

    def test_slice_gate_reconciliation_preserves_deleted_user_baseline(self):
        (self.repo / "a-new.txt").write_text("existing user work\n")
        self.test_slice_gate_repair_runs_author_and_rechecks_slice(new_file=True, unregistered="deleted")
        records = list((self.run / "api/slices/a/gate-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        data = json.loads(records[0].read_text())
        self.assertEqual(hashlib.sha256(b"existing user work\n").hexdigest(), data["baseline"]["state"]["sha256"])
        self.assertFalse((self.repo / "a-new.txt").exists())

    def test_slice_gate_partial_recovery_refuses_source_drift(self):
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_partial_drift", path)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        script = '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
task_path=json.loads(prompt.splitlines()[1])["task_path"]
task=json.loads(pathlib.Path(task_path).read_text())
helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True)
call("begin-edit","a.txt")
(pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")
call("scope-check")
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":"not json"}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        self.executable.write_text(script)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = gate.advance(*args, verify_models=False)
            if result.get("reason") == "Retrying unsubmitted slice gate repair":
                break
            self.assertIn(result["status"], {"running", "uncertain"}, result)
            time.sleep(.05)
        else:
            self.fail("Slice gate repair did not record its first failure")
        (self.repo / "a.txt").write_text("user change after failure\n")
        stopped = gate.advance(*args, verify_models=False)
        self.assertEqual("blocked", stopped["status"], stopped)
        self.assertIn("changed after its recorded boundary", stopped["reason"])
        self.assertEqual("user change after failure\n", (self.repo / "a.txt").read_text())

    def test_slice_gate_reconciliation_refuses_source_drift(self, after_start=False, tamper_report=False):
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_reconciliation_drift", path)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1,
                                   expanded_slice_scope=True, full_repair_policy=True, complete_inventory=True)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        script = '''#!{python}
import json,pathlib,sys
prompt=sys.stdin.read()
task=json.loads(pathlib.Path(json.loads(prompt.splitlines()[1])["task_path"]).read_text())
(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("unregistered\\n")
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":"not json"}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        self.executable.write_text(script)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = gate.advance(*args, verify_models=False)
            if result.get("reason") == "Retrying unsubmitted slice gate repair":
                break
            self.assertIn(result["status"], {"running", "uncertain"}, result)
            time.sleep(.05)
        else:
            self.fail("Slice gate repair did not record its first failure")
        if after_start:
            prior_task = self.run / "tasks" / (result["phase_id"] + ".json")
            report = json.loads(auto.implementation.artifact_helper(self.project, "--task", prior_task, "scope-check", "--reconcile"))
            self.assertEqual(["a-new.txt"], report["unowned_paths"])
            with patch.object(gate.phase.agent_operation, "start", return_value=None):
                staged = gate.advance(*args, verify_models=False)
            self.assertEqual("running", staged["status"], staged)
            operation = self.run / "operations" / (staged["phase_id"] + "-task.json")
            task = json.loads(operation.read_text())
            gate.phase.agent_operation.verify_repair_source(task)
            if tamper_report:
                reports = list((self.run / "api/slices/a/gate-repair").glob("*/reconciliation.json"))
                self.assertEqual(1, len(reports))
                reports[0].write_text("{}")
                with self.assertRaises(ValueError):
                    gate.phase.agent_operation.verify_repair_source(task)
                return
            (self.repo / "a-new.txt").write_text("later user work\n")
            with self.assertRaises(ValueError):
                gate.phase.agent_operation.verify_repair_source(task)
            self.assertEqual("later user work\n", (self.repo / "a-new.txt").read_text())
            return
        (self.repo / "a-new.txt").write_text("later user work\n")
        stopped = gate.advance(*args, verify_models=False)
        self.assertEqual("blocked", stopped["status"], stopped)
        self.assertIn("changed after its recorded boundary", stopped["reason"])
        self.assertEqual("later user work\n", (self.repo / "a-new.txt").read_text())
        self.assertFalse((self.run / "api/slices/a/state-2.json").exists())

    def test_slice_gate_reconciliation_rechecks_source_after_phase_start(self):
        self.test_slice_gate_reconciliation_refuses_source_drift(after_start=True)

    def test_slice_gate_reconciliation_rejects_rewritten_report(self):
        self.test_slice_gate_reconciliation_refuses_source_drift(after_start=True, tamper_report=True)

    def test_slice_gate_reconciliation_exhaustion_reports_unregistered_paths(self, technical_failure=False):
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_scope_exhausted", path)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0, expanded_slice_scope=True,
                                   full_repair_policy=True, complete_inventory=True,
                                   scope_retries=2 if technical_failure else 0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        script = '''#!{python}
import json,pathlib,sys
prompt=sys.stdin.read()
task=json.loads(pathlib.Path(json.loads(prompt.splitlines()[1])["task_path"]).read_text())
(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("unregistered\\n")
evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
draft=evidence/"draft.json"; draft.write_text("{{}}")
answer=json.dumps({{"status":"done","capsule":str(draft)}})
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        if technical_failure:
            script = script.replace('answer=json.dumps({"status":"done","capsule":str(draft)})', 'answer="not json"')
        self.executable.write_text(script)
        advance = gate.advance
        gate.advance = lambda *values: advance(*values, verify_models=False)
        result = self.run_step(gate, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("technical retries exhausted" if technical_failure else "scope reconciliation retries exhausted", result["reason"])
        self.assertEqual(["a-new.txt"], result["unregistered_paths"])
        self.assertEqual("unregistered\n", (self.repo / "a-new.txt").read_text())

    def test_slice_gate_technical_exhaustion_reports_unregistered_paths(self):
        self.test_slice_gate_reconciliation_exhaustion_reports_unregistered_paths(technical_failure=True)

    def test_slice_gate_reconciliation_refuses_unidentified_author(self):
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_scope_unidentified", path)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=1, expanded_slice_scope=True,
                                   full_repair_policy=True, complete_inventory=True)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        script = '''#!{python}
import json,pathlib,sys
prompt=sys.stdin.read()
task=json.loads(pathlib.Path(json.loads(prompt.splitlines()[1])["task_path"]).read_text())
(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("unidentified\\n")
sys.exit(9)
'''.format(python=sys.executable)
        self.executable.write_text(script)
        advance = gate.advance
        gate.advance = lambda *values: advance(*values, verify_models=False)
        result = self.run_step(gate, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("observed author checkpoint", result["reason"])
        self.assertEqual("unidentified\n", (self.repo / "a-new.txt").read_text())
        self.assertFalse((self.run / "api/slices/a/state-2.json").exists())

    def test_slice_gate_repair_binds_failed_check_after_review_repair(self):
        from test_autonomous_repair import repair_script
        lib = Path(__file__).resolve().parents[2] / "lib"
        modules = []
        for name in ("slice_gate_failure", "slice_gate_reservation", "slice_author_binding"):
            spec = importlib.util.spec_from_file_location("ship_test_review_gate_" + name, lib / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        failure, reservation, binding = modules
        code = "import pathlib,sys; sys.exit(1 if pathlib.Path('a.txt').read_text()=='fixed\\n' else 0)"
        args, reviewer_script = self.prepare_run(check_code=code, technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        self.assertEqual("needs-fix", self.run_step(slice_review, args)["status"])
        self.executable.write_text(repair_script("author-a").replace("source.txt", "a.txt"))
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            repaired = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", repaired["status"], repaired)
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        reserved = reservation.reserve(self.project, self.contract, "api", "a", workflow=workflow,
                                       checks=slice_checks, failure=failure)
        reference = reserved["reservation"]
        observed = binding.observe(self.contract, workflow.contract(str(self.contract)), "api", "a", workflow=workflow,
            repair_state=reference["slice_state_path"], gate_failure={"path": reference["path"], "sha256": reference["sha256"]})
        self.assertEqual(reference["slice_state_path"], observed["repair_state"]["path"])

    def test_slice_failure_recovers_observed_process_exit_without_result(self):
        path = Path(__file__).resolve().parents[2] / "lib/slice_gate_failure.py"
        spec = importlib.util.spec_from_file_location("ship_test_slice_gate_failure_recovered", path)
        binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binding)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=0)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        failed = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", failed["status"], failed)
        phase = failed["phase_id"]
        operations = self.run / "operations"
        (operations / (phase + "-result.json")).unlink()
        value = workflow.contract(str(self.contract))
        record = binding.prepare(Path(self.project), Path(self.contract), value, "api", "a",
                                 workflow=workflow, checks=slice_checks)
        self.assertIn(str(operations / (phase + "-process-end.json")), record["artifact_hashes"])
        self.assertNotIn(str(operations / (phase + "-result.json")), record["artifact_hashes"])
        published = binding.publish(Path(self.project), Path(self.contract), value, "api", "a",
                                    workflow=workflow, checks=slice_checks)
        self.assertEqual(record, binding.verify_historical(Path(self.contract), value, "api", "a", published["path"],
            published["sha256"], record["state_path"], workflow=workflow, checks=slice_checks))
        (operations / (phase + "-result.json")).write_text("{}")
        self.assertEqual(record, binding.verify_historical(Path(self.contract), value, "api", "a", published["path"],
            published["sha256"], record["state_path"], workflow=workflow, checks=slice_checks))
        (operations / (phase + "-stdout")).write_text("{}")
        with self.assertRaises(ValueError):
            binding.verify_historical(Path(self.contract), value, "api", "a", published["path"],
                published["sha256"], record["state_path"], workflow=workflow, checks=slice_checks)

    def test_interrupted_slice_author_retries_from_preserved_partial_work(self):
        args, _ = self.prepare_run()
        marker = self.project / "first-author-attempt"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n'
                 'assert "PREVIOUS_ATTEMPT" in prompt\n'
                 'assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial\\n"\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1))
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        event = workflow.history(self.run / "api/slices/a")[-1][2]
        base = json.loads(Path(event["base_manifest"]).read_text())
        self.assertEqual(hashlib.sha256(b"a0\n").hexdigest(), base["files"]["a.txt"]["sha256"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_failed_slice_process_without_agent_identity_is_retried(self):
        args, _ = self.prepare_run()
        marker = self.project / "first-process"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' sys.exit(1)\n')
        self.executable.write_text(author_script().replace('prompt=sys.stdin.read()\n', 'prompt=sys.stdin.read()\n' + first, 1))
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_slice_retry_budget_exhaustion_preserves_partial_work(self):
        args, _ = self.prepare_run()
        text = author_script().replace('answer=json.dumps({"status":"done","matrix":matrix,"capsule":str(draft)})',
                                       'answer="not json"')
        self.executable.write_text(text)
        result = self.run_step(auto, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("invalid-handoff", result["failure"])
        self.assertEqual(result["technical_retries_limit"], result["technical_retries_used"])
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        self.assertFalse(workflow.history(self.run / "api/slices/a"))

    def test_slice_retry_rejects_source_changed_after_its_decision(self):
        args, _ = self.prepare_run()
        marker = self.project / "first-author-attempt"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1))
        original = auto.phase.start
        def interrupt(*args, **kwargs):
            if args[2].endswith("-retry-1"):
                raise OSError("controller interrupted before retry")
            return original(*args, **kwargs)
        deadline = time.monotonic() + 60
        with patch.object(auto.phase, "start", side_effect=interrupt):
            result = auto.advance(*args)
            while time.monotonic() < deadline:
                time.sleep(.05)
                try:
                    result = auto.advance(*args)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Retry decision was not reached: {result}")
        decisions = list((self.run / "api/slices/a/author").glob("*/retry-decision.json"))
        self.assertEqual(1, len(decisions))
        (self.repo / "a.txt").write_text("external change\n")
        with self.assertRaises(ValueError):
            auto.advance(*args)
        self.assertEqual("external change\n", (self.repo / "a.txt").read_text())
        self.assertFalse(workflow.history(self.run / "api/slices/a"))

    def test_multiple_partial_slice_attempts_preserve_the_original_base_and_chain(self):
        args, _ = self.prepare_run(technical_retries=2)
        counter = self.project / "attempt-counter"
        first = ('counter=pathlib.Path(' + repr(str(counter)) + ')\n'
                 'number=int(counter.read_text()) if counter.exists() else 0\n'
                 'counter.write_text(str(number+1))\n'
                 'if number < 2:\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial"+str(number)+"\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"partial-"+str(number)},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n'
                 'assert "PREVIOUS_ATTEMPT" in prompt\n'
                 'assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial1\\n"\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1))
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        event = workflow.history(self.run / "api/slices/a")[-1][2]
        original = json.loads(Path(event["base_manifest"]).read_text())
        self.assertEqual(hashlib.sha256(b"a0\n").hexdigest(), original["files"]["a.txt"]["sha256"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])


def combined_host_script():
    return '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
bound=json.loads(prompt.splitlines()[1])
if prompt.startswith("Bound assessment inputs"):
 answer=json.dumps({{"assessment":{{"requirements_match":True,"criteria":[{{"criterion_id":"fix.ac-1",
  "implementation":"met","verification":"verified","reason":"inspected both parts",
  "evidence_paths":["evidence:inspection-1"]}}]}},"static_evidence":[{{"id":"inspection-1",
  "criterion_id":"fix.ac-1","assertion":"both parts are correct","sites":["a.txt","b.txt"],
  "environment":"fixture","data_scope":"null"}}]}})
 for e in [{{"type":"thread.started","thread_id":"checker-repo"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(e))
 sys.exit(0)
item=bound["slice_id"]
if prompt.startswith("Bound slice implementation inputs"):
 task_path=bound["task_path"]
 task=json.loads(pathlib.Path(task_path).read_text())
 evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
 helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
 def call(*args):
  return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
 filename=item+".txt"
 call("begin-edit",filename)
 (pathlib.Path(task["repo_path"])/filename).write_text(item+"1\\n")
 rows=evidence/"rows.json"
 rows.write_text(json.dumps([{{"criterion_id":"fix.ac-1","part":"part "+item,"assertion":"part asserted","status":"unverified","reason":"independent acceptance pending","runs":[]}}]))
 matrix=call("matrix",str(rows)).split("matrix: ",1)[1]
 draft=evidence/"draft.json"
 draft.write_text(json.dumps({{"task":"implement","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
 call("scope-check"); call("capsule-check",str(draft))
 answer=json.dumps({{"status":"done","matrix":matrix,"capsule":str(draft)}})
 agent="author-"+item
else:
 source=json.loads(pathlib.Path(bound["source_manifest"]).read_text())
 files=[item+".txt"] if item else sorted(source["files"])
 body={{"schema_version":2,"run_id":"run-1","repo":"api","round":1,"source_fingerprint":source["fingerprint"],"accepted":True,
  "coverage":{{"read":files,"skipped":[],"mandatory_passes":[{{"id":"logic","status":"inspected","reason":"checked","sites":files}},
  {{"id":"wiring","status":"not-applicable","reason":"no constructors","sites":[]}}]}},"findings":[],"dispositions":[]}}
 answer=json.dumps({{"review":body,"static_evidence":[]}})
 agent="reviewer-"+(item or "repo")
for e in [{{"type":"thread.started","thread_id":agent}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(e))
'''.format(python=sys.executable)


def combined_host_with_slice_repair():
    from test_autonomous_repair import repair_script
    code = combined_host_script()
    repair = "\n".join(repair_script("author-a").replace("source.txt", "a.txt").splitlines()[1:])
    repair = repair.replace("prompt = sys.stdin.read()", "prompt = _repair_prompt", 1)
    dispatch = ('item=bound["slice_id"]\n'
                'if prompt.startswith("Bound slice review repair inputs"):\n'
                ' _repair_prompt=prompt\n exec(' + repr(repair) + ')\n sys.exit(0)\n')
    code = code.replace('item=bound["slice_id"]\n', dispatch, 1)
    answer = ''' extra=[]
 if item=="a":
  actual=(pathlib.Path(bound["repo_path"])/"a.txt").read_text()
  if actual=="a1\\n":
   body["findings"]=[{"id":"api-1","file":"a.txt","line":1,"severity":"Warning","status":"new",
    "category":"Logic","description":"wrong output","recommendation":"fix result","failure_scenario":"wrong result",
    "verification_expectation":"inspect correction","criterion_ids":["fix.ac-1"],"verification_kind":"static"}]
  elif actual=="fixed\\n":
   body["round"]=2
   body["dispositions"]=[{"id":"api-1","status":"resolved","reason":"inspected correction",
                            "evidence_paths":["evidence:inspection-1"]}]
   extra=[{"id":"inspection-1","finding_id":"api-1","assertion":"corrected source is present",
           "sites":["a.txt"],"environment":"fixture","data_scope":"original case"}]
 answer=json.dumps({"review":body,"static_evidence":extra})
'''
    return code.replace(' answer=json.dumps({"review":body,"static_evidence":[]})\n', answer, 1)


class AutomaticTwoSliceTests(SliceAgentReviewTests):
    prepare_run = AutonomousSliceImplementationTests.prepare_run
    run_step = AutonomousSliceImplementationTests.run_step
    def test_scheduler_repairs_slice_finding_and_completes(self):
        args, _ = self.prepare_run(check_code="print('slice check passed')", gate_code="print('gate passed')",
                                   checker=True)
        self.executable.write_text(combined_host_with_slice_repair())
        schedule_path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        schedule_spec = importlib.util.spec_from_file_location("ship_test_slice_repair_scheduler", schedule_path)
        schedule = importlib.util.module_from_spec(schedule_spec)
        schedule_spec.loader.exec_module(schedule)
        selection, _, _, _, _, slice_gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, slice_gate)
        scheduler_args = (self.project, self.contract, "codex", str(self.executable))
        original_load = schedule.load
        def load_module(name):
            return slice_repair if name == "autonomous_slice_repair" else original_load(name)
        deadline = time.monotonic() + 360
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(schedule, "load", side_effect=load_module), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"), \
                patch.object(slice_repair.implementation.review, "ensure_models"), \
                patch.object(schedule.review, "ensure_models"), \
                patch.object(schedule.assessment.review, "ensure_models"):
            result = schedule.step(*scheduler_args)
            while result["status"] not in {"completed", "blocked"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = schedule.step(*scheduler_args)
        self.assertEqual("completed", result["status"], result)
        self.assertTrue(Path(result["certificate_path"]).is_file())
        history = workflow.history(self.run / "api/slices/a")
        self.assertEqual("accepted", history[-1][2]["status"])
        self.assertEqual(1, history[-1][2]["review_fix_count"])
        self.assertEqual(2, history[-1][2]["latest_review_round"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_scheduler_implements_checks_reviews_and_accepts_two_slices(self):
        from unittest.mock import patch
        args, _ = self.prepare_run(check_code="print('slice check passed')", gate_code="print('gate passed')",
                                   checker=True)
        self.executable.write_text(combined_host_script())
        schedule_path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        schedule_spec = importlib.util.spec_from_file_location("ship_test_two_slice_scheduler", schedule_path)
        schedule = importlib.util.module_from_spec(schedule_spec)
        schedule_spec.loader.exec_module(schedule)
        selection, _, _, _, _, slice_gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, slice_gate)
        scheduler_args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 360
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"):
            result = schedule.step(*scheduler_args)
            while (result["status"] in {"running", "uncertain", "implemented", "pre-review-passed", "reviewed", "accepted"}
                   and not (result["status"] == "implemented" and result.get("gate_path"))
                   and time.monotonic() < deadline):
                time.sleep(.05)
                result = schedule.step(*scheduler_args)
        self.assertEqual("implemented", result["status"], result)
        self.assertTrue(Path(result["gate_path"]).is_file())
        for item in ("a", "b"):
            self.assertEqual("accepted", workflow.history(self.run / "api/slices" / item)[-1][2]["status"])
            self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", item, strict=True)["status"])
        workflow.validate_history(self.contract, "api")
        matrix_path = Path(result["matrix_path"])
        matrix_bytes = matrix_path.read_bytes()
        forged = json.loads(matrix_bytes)
        forged["criteria"][0]["status"] = "verified"
        matrix_path.write_text(json.dumps(forged))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        matrix_path.write_bytes(matrix_bytes)
        result = schedule.step(*scheduler_args)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = schedule.step(*scheduler_args)
        self.assertEqual("pre-review-passed", result["status"], result)
        workflow.validate_history(self.contract, "api")
        with patch.object(schedule.review, "ensure_models"):
            result = schedule.step(*scheduler_args)
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = schedule.step(*scheduler_args)
        self.assertEqual("reviewed", result["status"], result)
        workflow.validate_history(self.contract, "api")
        result = schedule.step(*scheduler_args)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = schedule.step(*scheduler_args)
        self.assertEqual("gates-passed", result["status"], result)
        workflow.validate_history(self.contract, "api")
        with patch.object(schedule.assessment.review, "ensure_models"):
            result = schedule.step(*scheduler_args)
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = schedule.step(*scheduler_args)
        self.assertEqual("verified", result["status"], result)
        workflow.validate_history(self.contract, "api")
        result = schedule.step(*scheduler_args)
        self.assertEqual("completed", result["status"], result)
        certificate = Path(result["certificate_path"])
        self.assertTrue(certificate.is_file())
        workflow.validate_history(self.contract, "api")
        original_certificate = certificate.read_bytes()
        forged_certificate = json.loads(original_certificate)
        forged_certificate["artifact_hashes"][self.contract] = "0" * 64
        certificate.write_text(json.dumps(forged_certificate))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        certificate.write_bytes(original_certificate)

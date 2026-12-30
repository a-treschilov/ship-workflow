"""Exercise read-only reviewer results through existing lifecycle validators."""

import importlib.util
import fcntl
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from slice_fixtures import SliceLifecycleFixture


HERE = Path(__file__).resolve().parents[2] / "lib"


def load(name):
    spec = importlib.util.spec_from_file_location("test_" + name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


phase = load("agent_phase")
review = load("agent_review")
autonomous_review = load("autonomous_review")


class AgentReviewTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/reviewer.toml").write_text(
            'name = "reviewer"\ndeveloper_instructions = "Review"\n')
        self.executable = self.project / "codex"
        self.response = self.project / "response.json"
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys\n'
            'sys.stdin.read()\n'
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        self.executable.chmod(0o755)

    def test_record_evidence_child_keeps_inherited_exclusion(self):
        private = self.repo.resolve() / "private"
        private.mkdir()
        source = private / "evidence.json"
        source.write_text('{}')
        output = self.run / "evidence.json"
        policy = ((str(self.repo.resolve()), ("private",)),)
        expected = workflow.sha(self.contract)
        with review.agent.runtime_access.state.controller_binding.scope(self.contract, policy, expected):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                review.record_evidence(self.project, self.contract, "api", source, output)
        self.assertFalse(output.exists())

    def test_read_only_phase_observation_does_not_restore_removed_end(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        end = self.run / "telemetry" / "review-agent-1-end.json"
        original_read = phase.journal.read
        removed = False
        def remove_after_read(path, *args, **kwargs):
            nonlocal removed
            result = original_read(path, *args, **kwargs)
            if Path(path) == end and not removed:
                removed = True
                end.unlink()
            return result
        with patch.object(phase.journal, "read", side_effect=remove_after_read), \
             patch.object(phase, "helper", side_effect=AssertionError("unexpected phase publication")):
            with self.assertRaises((FileNotFoundError, ValueError)):
                phase.finish(self.project, self.contract, "review-agent-1", status="passed", require_existing=True)
        self.assertTrue(removed)
        self.assertFalse(end.exists())

    def test_read_only_phase_observation_rejects_replaced_end(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        end = self.run / "telemetry" / "review-agent-1-end.json"
        original_read = phase.journal.read
        changed = False
        def change_after_read(path, *args, **kwargs):
            nonlocal changed
            result = original_read(path, *args, **kwargs)
            if Path(path) == end and not changed:
                changed = True
                end.write_bytes(end.read_bytes() + b" ")
            return result
        with patch.object(phase.journal, "read", side_effect=change_after_read), \
             patch.object(phase, "helper", side_effect=AssertionError("unexpected phase publication")):
            with self.assertRaisesRegex(ValueError, "changed during observation"):
                phase.finish(self.project, self.contract, "review-agent-1", status="passed", require_existing=True)
        self.assertTrue(changed)

    def test_reviewer_dispatch_callback_precedes_worker_creation(self):
        self.ready()
        self.implement()
        captured = []
        def interrupted(identifier):
            captured.append(identifier)
            raise RuntimeError("simulated controller interruption")
        with patch.object(autonomous_review.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaisesRegex(RuntimeError, "controller interruption"):
                autonomous_review.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          before_dispatch=interrupted)
        self.assertEqual(1, len(captured))
        self.assertFalse((self.run / "operations" / (captured[0] + "-task.json")).exists())

    def test_observe_reviewer_rejoins_original_worker_without_dispatch(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        started = datetime.now(timezone.utc) - timedelta(minutes=1)
        run_path = self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
            "repos": ["api"], "started_at": started.isoformat(), "description": "Fix the original scenario"})
        self.save("operations/scheduler-start.json", {"schema_version": 1, "run_id": self.run.name,
            "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
            "run_sha256": workflow.sha(run_path), "started_at": started.isoformat(),
            "deadline_at": (started + timedelta(days=1)).isoformat()})
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.root / "review-started", self.root / "review-release"
        self.addCleanup(lambda: release.touch())
        script = self.executable.read_text().replace('sys.stdin.read()\n',
            'sys.stdin.read()\nimport time\npathlib.Path(' + repr(str(marker)) + ').touch()\n'
            'while not pathlib.Path(' + repr(str(release)) + ').exists(): time.sleep(.02)\n')
        self.executable.write_text(script)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        binding = workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract))
        with binding:
            identifier = autonomous_review.advance(*args)["phase_id"]
        limit = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < limit:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        binding = workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract))
        with binding, patch.object(autonomous_review.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            with (self.run / "operations" / "review-step.lock").open("rb") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                busy = autonomous_review.advance(*args, enforce_deadline=True)
                self.assertEqual("uncertain", busy["status"], busy)
                self.assertTrue(busy["reconciliation_required"])
                self.assertIn("busy", busy["reason"])
            observed = autonomous_review.advance(*args, observe_phase_id=identifier)
            self.assertEqual("running", observed["status"], observed)
            with patch.object(autonomous_review.phase.agent_operation, "inspect", return_value={"status": "absent"}):
                absent = autonomous_review.advance(*args, observe_phase_id=identifier)
            self.assertEqual("uncertain", absent["status"], absent)
            unverified = {"status": "running", "binding_status": "unverified", "binding_reason": "binding changed"}
            with patch.object(autonomous_review.phase.agent_operation, "inspect", return_value=unverified):
                refused = autonomous_review.advance(*args, observe_phase_id=identifier)
            self.assertEqual("uncertain", refused["status"], refused)
            self.assertTrue(refused["reconciliation_required"])
            release.touch()
            limit = time.monotonic() + 90
            while time.monotonic() < limit:
                operation = autonomous_review.phase.agent_operation.inspect(self.run / "operations", identifier)
                if operation["status"] == "result":
                    break
                time.sleep(.05)
            self.assertEqual("result", operation["status"], operation)
            original_publish = autonomous_review.review.journal.publish
            class ExpiredClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime.now(tz) + timedelta(days=2)
            def expire_review(path, value, **kwargs):
                if path.name == "review-draft.json":
                    callback = kwargs["before_link"]
                    def expire():
                        with patch.object(autonomous_review, "datetime", ExpiredClock):
                            callback()
                    kwargs["before_link"] = expire
                return original_publish(path, value, **kwargs)
            with patch.object(autonomous_review.review.journal, "publish", side_effect=expire_review):
                with self.assertRaisesRegex(TimeoutError, "deadline"):
                    autonomous_review.advance(*args, enforce_deadline=True)
            self.assertFalse((self.run / "reviews" / "api" / identifier / "review-draft.json").exists())
            while time.monotonic() < limit:
                observed = autonomous_review.advance(*args, observe_phase_id=identifier)
                if observed["status"] not in {"running", "uncertain"}:
                    break
                time.sleep(.05)
        self.assertEqual("reviewed", observed["status"], observed)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("*-task.json"))))

    def test_missing_reviewer_executable_after_preparation_does_not_record_dispatch(self):
        self.ready()
        self.implement()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "prepare", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                autonomous_review.advance(*args)
        state = workflow.history(self.run / "api")[-1][1]
        identifier = "auto-review-" + workflow.sha(state)
        self.assertTrue((self.run / "operations" / (identifier + "-dispatch.json")).exists())
        self.executable.unlink()
        with self.assertRaises(FileNotFoundError):
            autonomous_review.advance(*args, before_dispatch=lambda _: self.fail("dispatch recorded"))

    def dispatch(self, envelope):
        self.response.write_text(envelope if isinstance(envelope, str) else json.dumps(envelope))
        previous = workflow.history(self.run / "api")[-1][2]
        prompt = "RESULT_MODE=return Review source manifest " + previous["source_manifest"]
        phase.start(self.project, self.contract, "review-agent-1", "review", "api", "codex",
                    str(self.executable), prompt)
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = phase.finish(self.project, self.contract, "review-agent-1", status="passed")
        self.assertEqual("recorded", outcome["status"])

    def test_returned_review_is_validated_and_can_advance_lifecycle(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        self.assertEqual("reviewed", result["status"])
        self.assertEqual(result, review.materialize(self.project, self.contract, "review-agent-1"))
        state = self.move("reviewed", review_path=result["review_path"])
        self.assertEqual("reviewed", state["status"])

    def test_autonomous_review_recovers_after_materialization_interruption(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        self.assertEqual("running", autonomous_review.advance(*args)["status"])
        deadline = time.monotonic() + 20
        outcome = {"status": "running"}
        while time.monotonic() < deadline:
            time.sleep(.02)
            with patch.object(autonomous_review.review, "materialize", side_effect=OSError("interrupted")):
                try:
                    outcome = autonomous_review.advance(*args)
                except OSError as error:
                    self.assertIn("interrupted", str(error))
                    break
        else:
            self.fail(f"Reviewer did not complete: {outcome}")
        outcome = autonomous_review.advance(*args)
        self.assertEqual("reviewed", outcome["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        tasks = list((self.run / "operations").glob("*-task.json"))
        self.assertEqual(1, len(tasks))
        prompt = json.loads(tasks[0].read_text())["prompt"]
        marker = next(line.removeprefix("SHIP_USAGE=") for line in prompt.splitlines() if line.startswith("SHIP_USAGE="))
        self.assertEqual({"run_dir": str(self.run), "phase_id": outcome["phase_id"]}, json.loads(marker))

    def test_autonomous_review_records_findings_as_needs_fix(self):
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "inspect source",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
        body = json.loads(Path(self.review([finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        deadline = time.monotonic() + 20
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = autonomous_review.advance(*args)
        self.assertEqual("needs-fix", outcome["status"])
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("api-1", json.loads(Path(outcome["review_path"]).read_text())["findings"][0]["id"])

    def test_autonomous_review_preserves_reported_blocker(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 2, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.response.write_text(json.dumps({"status": "blocked", "reason": "Cannot inspect source"}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        deadline = time.monotonic() + 20
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = autonomous_review.advance(*args)
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("Cannot inspect source", outcome["reason"])
        self.assertIn("Cannot inspect source", outcome["observation"]["agent"]["result"])
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("blocked", autonomous_review.advance(*args)["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("*-task.json"))))


    def test_autonomous_review_retries_invalid_response_within_authorized_limit(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        counter = self.project / "first-attempt"
        code = self.executable.read_text()
        code = code.replace("answer=pathlib.Path(",
                            "marker=pathlib.Path(" + repr(str(counter)) + ")\n"
                            "first=not marker.exists()\nmarker.touch()\nanswer=pathlib.Path(")
        code = code.replace("for e in [", "if first: answer='not a JSON review'\nfor e in [")
        self.executable.write_text(code)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = autonomous_review.advance(*args)
        self.assertEqual("reviewed", outcome["status"])
        self.assertEqual(1, outcome["technical_retries_used"])
        self.assertEqual(2, len(list((self.run / "operations").glob("*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_autonomous_review_stops_after_authorized_technical_retries(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.response.write_text("invalid JSON")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = autonomous_review.advance(*args)
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual((1, 1, "invalid-review-response"),
                         (outcome["technical_retries_used"], outcome["technical_retries_limit"], outcome["failure"]))
        self.assertEqual("blocked", autonomous_review.advance(*args)["status"])
        self.assertEqual(2, len(list((self.run / "operations").glob("*-task.json"))))
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_autonomous_review_retries_a_failed_host_process(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        counter = self.project / "first-attempt"
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "marker=pathlib.Path(" + repr(str(counter)) + ")\n"
            "first=not marker.exists()\nmarker.touch()\nif first: sys.exit(1)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        deadline = time.monotonic() + 30
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = autonomous_review.advance(*args)
        self.assertEqual("reviewed", outcome["status"])
        self.assertEqual(1, outcome["technical_retries_used"])
        self.assertEqual(2, len(list((self.run / "operations").glob("*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_autonomous_review_refuses_a_changed_source(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = autonomous_review.advance(*args)
        self.source.write_text("changed during review\n")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            time.sleep(.02)
            try:
                outcome = autonomous_review.advance(*args)
            except ValueError:
                break
            if outcome["status"] == "blocked":
                break
            self.assertIn(outcome["status"], {"running", "uncertain"})
        else:
            self.fail("Source change was not rejected")
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_autonomous_review_preserves_result_when_absent_observation_is_stale(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        started = autonomous_review.advance(*args)
        directory = self.run / "operations"
        identifier = started["phase_id"]
        deadline = time.monotonic() + 15
        while phase.agent_operation.inspect(directory, identifier)["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual("result", phase.agent_operation.inspect(directory, identifier)["status"])
        diagnostic = directory / (identifier + "-worker-stderr")
        diagnostic.write_text("simulated lock acquisition failure")
        with patch.object(autonomous_review.phase.agent_operation, "inspect", return_value={"status": "absent"}):
            outcome = autonomous_review.advance(*args)
        self.assertEqual("running", outcome["status"])
        marker, *_ = autonomous_review.preintent_retry.paths(self.contract, identifier)
        self.assertFalse(marker.exists())
        outcome = autonomous_review.advance(*args)
        self.assertEqual("reviewed", outcome["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_contract_can_require_a_source_bound_independent_reviewer(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        unbound = self.review()
        with self.assertRaisesRegex(ValueError, "operation-bound reviewer"):
            self.move("reviewed", review_path=unbound)
        body = json.loads(Path(unbound).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        self.assertEqual("reviewed", self.move("reviewed", review_path=result["review_path"])["status"])


    def test_static_inspection_is_bound_to_disposition_and_source(self):
        self.exercise_static_inspection(guarded=False)

    def test_static_inspection_preserves_deadline_and_controller_binding(self):
        self.exercise_static_inspection(guarded=True)

    def exercise_static_inspection(self, *, guarded):
        if guarded:
            self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                                  "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                                  "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                                  "technical_retries": 3, "deadline_seconds": 86400}
            self.save("contract.json", self.c)
            started = datetime.now(timezone.utc) - timedelta(minutes=1)
            run_path = self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                "repos": ["api"], "started_at": started.isoformat(), "description": "Fix the original scenario"})
            self.save("operations/scheduler-start.json", {"schema_version": 1, "run_id": self.run.name,
                "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                "run_sha256": workflow.sha(run_path), "started_at": started.isoformat(),
                "deadline_at": (started + timedelta(days=1)).isoformat()})
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "inspect source",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        self.source.write_text("fixed\n")
        proof = self.evidence("fix.ac-1", kind="static")
        proof_data = json.loads(Path(proof).read_text())
        proof_data["claims"] = [{"id": "api-1", "assertion": "source was corrected"}]
        self.save(Path(proof).name, proof_data)
        applied = self.save("applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "source checked", "verification_kind": "static", "evidence_paths": [proof]}],
            failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        disposition = {"id": "api-1", "status": "resolved", "reason": "source now handles the case",
                       "evidence_paths": ["evidence:inspection-1"]}
        body = json.loads(Path(self.review(dispositions=[disposition])).read_text())
        binding = (workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract))
                   if guarded else nullcontext())
        with binding:
            self.dispatch({"review": body, "static_evidence": [{"id": "inspection-1", "finding_id": "api-1",
                          "assertion": "source handles the original case", "sites": ["source.txt:1"],
                          "environment": "source inspection", "data_scope": "original case"}]})
            options = ({"before_link": lambda: None, "lock_deadline": (started + timedelta(days=1)).isoformat()}
                       if guarded else {})
            if guarded:
                run_file = self.run / "run.json"
                scheduler_file = self.run / "operations" / "scheduler-start.json"
                original_run, original_scheduler = run_file.read_bytes(), scheduler_file.read_bytes()
                expired_start = started - timedelta(days=2)
                run_data = json.loads(original_run)
                scheduler_data = json.loads(original_scheduler)
                try:
                    run_data["started_at"] = expired_start.isoformat()
                    run_file.write_text(json.dumps(run_data))
                    scheduler_data.update(started_at=expired_start.isoformat(), run_sha256=workflow.sha(run_file),
                                          deadline_at=(expired_start + timedelta(days=1)).isoformat())
                    scheduler_file.write_text(json.dumps(scheduler_data))
                    with self.assertRaisesRegex(ValueError, "deadline"):
                        review.materialize(self.project, self.contract, "review-agent-1", **options)
                    self.assertFalse((self.run / "reviews/api/review-agent-1/evidence-inspection-1.json").exists())
                finally:
                    run_file.write_bytes(original_run)
                    scheduler_file.write_bytes(original_scheduler)
            result = review.materialize(self.project, self.contract, "review-agent-1", **options)
            self.assertEqual(result, review.materialize(self.project, self.contract, "review-agent-1", **options))
        saved = json.loads(Path(result["review_path"]).read_text())
        evidence = Path(saved["dispositions"][0]["evidence_paths"][0])
        self.assertTrue(evidence.is_file())
        self.assertEqual("reviewer", json.loads(evidence.read_text())["producer"])
        self.assertEqual("reviewed", self.move("reviewed", review_path=result["review_path"])["status"])

    def test_reviewer_response_cannot_certify_changed_source(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        self.source.write_text("unrecorded change\n")
        with self.assertRaises(ValueError):
            review.materialize(self.project, self.contract, "review-agent-1")
        self.assertFalse((self.run / "reviews/api/review-agent-1/review.json").exists())

    def test_implementation_author_cannot_supply_independent_review(self):
        self.enable_policy()
        self.ready()
        self.implement()
        self.executable.write_text(self.executable.read_text().replace("reviewer-id", "original-1"))
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        with self.assertRaisesRegex(ValueError, "independent"):
            review.materialize(self.project, self.contract, "review-agent-1")

    def test_unreferenced_static_observation_is_refused(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": [{"id": "inspection", "finding_id": "api-1",
                      "assertion": "observed", "sites": ["source.txt:1"],
                      "environment": "inspection", "data_scope": "source"}]})
        with self.assertRaisesRegex(ValueError, "static observation"):
            review.materialize(self.project, self.contract, "review-agent-1")
        self.assertFalse((self.run / "reviews/api/review-agent-1/review.json").exists())



    def test_metadata_comes_from_observed_state_and_prose_wrapping_is_accepted(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        body.update(schema_version=9, run_id="wrong", repo="wrong", round=999, source_fingerprint="mis-copied")
        envelope = {"review": body, "static_evidence": []}
        self.dispatch("Here is the review.\n```json\n" + json.dumps(envelope) + "\n```\nDone.")
        result = review.materialize(self.project, self.contract, "review-agent-1")
        saved = json.loads(Path(result["review_path"]).read_text())
        previous = workflow.history(self.run / "api")[-1][2]
        self.assertEqual((2, "run-1", "api", 1, previous["source_fingerprint"]),
                         (saved["schema_version"], saved["run_id"], saved["repo"], saved["round"],
                          saved["source_fingerprint"]))
        self.assertEqual("reviewed", self.move("reviewed", review_path=result["review_path"])["status"])

    def test_source_change_after_review_blocks_passed_phase(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        previous = workflow.history(self.run / "api")[-1][2]
        prompt = "RESULT_MODE=return Review source manifest " + previous["source_manifest"]
        phase.start(self.project, self.contract, "review-agent-1", "review", "api", "codex",
                    str(self.executable), prompt)
        deadline = time.monotonic() + 15
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = phase.agent_operation.inspect(self.run / "operations", "review-agent-1")
        self.assertEqual("result", observation["status"])
        self.source.write_text("unrecorded change\n")
        with self.assertRaisesRegex(ValueError, "source states differ"):
            phase.finish(self.project, self.contract, "review-agent-1", status="passed")
        self.assertFalse((self.run / "telemetry/review-agent-1-end.json").exists())
        failed = phase.finish(self.project, self.contract, "review-agent-1", status="failed")
        self.assertEqual("failed", failed["phase"]["status"])

    def test_interrupted_review_can_close_after_lifecycle_state_changes(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        previous = workflow.history(self.run / "api")[-1][2]
        prompt = "RESULT_MODE=return Review source manifest " + previous["source_manifest"]
        phase.start(self.project, self.contract, "review-agent-1", "review", "api", "codex",
                    str(self.executable), prompt)
        deadline = time.monotonic() + 15
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = phase.agent_operation.inspect(self.run / "operations", "review-agent-1")
        self.assertEqual("result", observation["status"])
        self.move("blocked", reason="An independent interruption was observed")
        failed = phase.finish(self.project, self.contract, "review-agent-1", status="failed")
        self.assertEqual("failed", failed["phase"]["status"])
        self.assertEqual(previous["source_fingerprint"], failed["phase"]["review_source"]["manifest"]["fingerprint"])

    def test_lost_reviewer_response_can_close_blocked_and_retry(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.root / "lost-started", self.root / "lost-release"
        self.addCleanup(lambda: release.touch())
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys,time\n'
            'prompt=sys.stdin.read()\n'
            'if "FIRST_ATTEMPT" in prompt:\n'
            ' print(json.dumps({"type":"thread.started","thread_id":"lost-reviewer"}),flush=True)\n'
            ' pathlib.Path(' + repr(str(started)) + ').touch()\n'
            ' p=pathlib.Path(' + repr(str(release)) + ')\n'
            ' while not p.exists(): time.sleep(.02)\n'
            'else:\n'
            ' answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            ' for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        previous = workflow.history(self.run / "api")[-1][2]
        prompt = "RESULT_MODE=return Review source manifest " + previous["source_manifest"]
        worker = phase.start(self.project, self.contract, "review-lost", "review", "api", "codex",
                             str(self.executable), prompt + " FIRST_ATTEMPT")
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        os.kill(worker["worker_pid"], signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "incomplete-result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = phase.agent_operation.inspect(self.run / "operations", "review-lost")
        self.assertEqual("incomplete-result", observation["status"])
        self.assertEqual("lost-reviewer", observation["session_id"])
        with self.assertRaisesRegex(ValueError, "only close a phase as blocked"):
            phase.finish(self.project, self.contract, "review-lost", status="passed")
        closed = phase.finish(self.project, self.contract, "review-lost", status="blocked")
        self.assertEqual("lost-reviewer", closed["phase"]["agent_id"])
        self.assertIsNone(closed["observation"]["process"]["exit_code"])
        phase.start(self.project, self.contract, "review-retry", "review", "api", "codex", str(self.executable), prompt)
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = phase.finish(self.project, self.contract, "review-retry", status="passed")
        self.assertEqual("recorded", outcome["status"])
        result = review.materialize(self.project, self.contract, "review-retry")
        self.assertEqual("reviewed", self.move("reviewed", review_path=result["review_path"])["status"])

    def test_published_review_must_match_the_recorded_response(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        path = Path(result["review_path"])
        changed = json.loads(path.read_text())
        changed["coverage"]["mandatory_passes"][0]["reason"] = "different inspection"
        path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "differs from the recorded reviewer response"):
            self.move("reviewed", review_path=str(path))

    def test_review_transition_seals_reviewer_operation(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        event = self.move("reviewed", review_path=result["review_path"])
        output = str(self.run / "operations/review-agent-1-stdout")
        self.assertEqual(workflow.sha(output), event["artifact_hashes"][output])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.source.write_text("later work\n")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        Path(output).write_bytes(Path(output).read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_inherited_exclusion_applies_before_agent_operation_access(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        value = workflow.with_read_policy(workflow.contract(self.contract),
                                          ((self.run, ("operations/review-agent-1-stdout",)),))
        previous = workflow.history(self.run / "api")[-1][2]
        final = workflow.manifest(value, "api", previous["source_manifest"])
        with patch.object(workflow.agent_review_proof_module.agent, "load_task",
                          side_effect=AssertionError("Excluded operation was accessed")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.review(value, "api", result["review_path"], final, previous["scope"], [], str(self.run),
                                previous.get("artifact_hashes", {}))

    def test_history_rejects_removing_required_reviewer_binding(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        self.move("reviewed", review_path=result["review_path"])
        path, event = workflow.history(self.run / "api")[-1][1:]
        event.pop("agent_review_phase_id")
        Path(path).write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "lacks its required agent operation"):
            workflow.validate_history(self.contract, "api")

    def test_history_rejects_rewritten_review_even_if_state_hash_is_replaced(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.dispatch({"review": body, "static_evidence": []})
        result = review.materialize(self.project, self.contract, "review-agent-1")
        self.move("reviewed", review_path=result["review_path"])
        path, event = workflow.history(self.run / "api")[-1][1:]
        review_path = Path(result["review_path"])
        changed = json.loads(review_path.read_text())
        changed["coverage"]["mandatory_passes"][0]["reason"] = "different inspection"
        review_path.write_text(json.dumps(changed))
        event["artifact_hashes"][str(review_path)] = workflow.sha(review_path)
        Path(path).write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "differs from the recorded reviewer response"):
            workflow.validate_history(self.contract, "api")


class SliceAgentReviewTests(SliceLifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.schedule = str(Path(self.schedule).resolve())
        self.c["slice_schedules"]["api"]["path"] = self.schedule
        self.save("contract.json", self.c)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/reviewer.toml").write_text(
            'name = "reviewer"\ndeveloper_instructions = "Review"\n')
        self.response = self.project / "response.json"
        self.executable = self.project / "codex"
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys\n'
            'sys.stdin.read()\n'
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        self.executable.chmod(0o755)

    def test_returned_slice_review_is_bound_and_accepted(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        touched = ["a.txt"]
        (self.repo / "a.txt").write_text("a1\n")
        self.move_slice("a", "implemented", touched, author_agent_id="author-a", matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        body = json.loads(Path(self.slice_review("a", touched, 1)).read_text())
        with self.assertRaisesRegex(ValueError, "operation-bound reviewer"):
            self.move_slice("a", "reviewed", touched, review_path=self.slice_review("a", touched, 1))
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        previous = workflow.history(self.run / "api/slices/a")[-1][2]
        prompt = "RESULT_MODE=return Review source manifest " + previous["source_manifest"]
        phase.start(self.project, self.contract, "slice-review-1", "review", "api", "codex",
                    str(self.executable), prompt, phase_fields={"slice_id": "a"})
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = phase.finish(self.project, self.contract, "slice-review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])
        result = review.materialize(self.project, self.contract, "slice-review-1")
        event = self.move_slice("a", "reviewed", touched, review_path=result["review_path"])
        output = str(self.run / "operations/slice-review-1-stdout")
        self.assertEqual(workflow.sha(output), event["artifact_hashes"][output])
        self.assertEqual("accepted", self.move_slice("a", "accepted", touched)["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        (self.repo / "a.txt").write_text("later work\n")
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])


if __name__ == "__main__":
    unittest.main()

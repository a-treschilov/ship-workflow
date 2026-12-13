"""Exercise an autonomous slice reviewer through the real workflow helpers."""

import importlib.util
import json
from pathlib import Path
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_agent_review import SliceAgentReviewTests, workflow

path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_review.py"
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_review", path)
auto = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auto)
accept_path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_accept.py"
accept_spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_accept", accept_path)
accept = importlib.util.module_from_spec(accept_spec)
accept_spec.loader.exec_module(accept)
schedule_path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
schedule_spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice_scheduler", schedule_path)
schedule = importlib.util.module_from_spec(schedule_spec)
schedule_spec.loader.exec_module(schedule)
binding_path = Path(__file__).resolve().parents[2] / "lib/slice_author_binding.py"
binding_spec = importlib.util.spec_from_file_location("ship_test_slice_repair_binding", binding_path)
binding = importlib.util.module_from_spec(binding_spec)
binding_spec.loader.exec_module(binding)


class AutonomousSliceReviewTests(SliceAgentReviewTests):
    def prepare_slice(self, *, retries=0):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        if retries:
            self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
                "gate_fix_limit": 3, "technical_retries": retries, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.repo_move("initialized", source_manifest=self.initial_repo)
        proof = self.evidence("env.runtime", "static", source=self.initial_repo)
        self.repo_move("ready", source_manifest=self.initial_repo, preflight_path=self.save(
            "preflight.json", self.artifact(status="passed", evidence_paths=[proof])))
        touched = ["a.txt"]
        (self.repo / "a.txt").write_text("a1\n")
        self.move_slice("a", "implemented", touched, author_agent_id="author-a", matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        body = json.loads(Path(self.slice_review("a", touched, 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        return (self.project, self.contract, "api", "a", "codex", str(self.executable)), touched

    def test_autonomous_slice_review_is_bound_to_the_actual_source_and_audited(self):
        args, touched = self.prepare_slice()
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = auto.advance(*args)
        self.assertEqual("reviewed", result["status"], result)
        self.assertEqual("accepted", accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_resume_reuses_review_after_materialization_interruption(self):
        args, _ = self.prepare_slice()
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        with patch.object(auto.review, "materialize", side_effect=OSError("controller interrupted")):
            while time.monotonic() < deadline:
                time.sleep(.05)
                try:
                    result = auto.advance(*args)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Review did not reach materialization: {result}")
        dispatches = list((self.run / "operations").glob("auto-slice-review-*-dispatch.json"))
        self.assertEqual(1, len(dispatches))
        result = auto.advance(*args)
        self.assertEqual("reviewed", result["status"], result)
        self.assertEqual(dispatches, list((self.run / "operations").glob("auto-slice-review-*-dispatch.json")))

    def test_invalid_review_response_is_retried_without_skipping_independent_review(self):
        args, touched = self.prepare_slice(retries=1)
        marker = self.project / "first-review"
        text = self.executable.read_text().replace(
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n',
            'marker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text() if marker.exists() else "not json"\n'
            'marker.touch()\n')
        self.executable.write_text(text)
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = auto.advance(*args)
        self.assertEqual("reviewed", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("accepted", self.move_slice("a", "accepted", touched)["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_records_real_findings_as_needing_a_fix(self):
        args, touched = self.prepare_slice()
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "inspect source",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
        body = json.loads(Path(self.slice_review("a", touched, 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = auto.advance(*args)
        self.assertEqual("needs-fix", result["status"], result)
        self.assertEqual("api-1", json.loads(Path(result["review_path"]).read_text())["findings"][0]["id"])
        value = workflow.contract(self.contract)
        state_path = result["state_path"]
        observation = binding.observe(self.contract, value, "api", "a", workflow=workflow, repair_state=state_path)
        when = datetime.now(timezone.utc).isoformat()
        sealed = binding.verify_historical(self.contract, value, "api", "a", observation, when, workflow=workflow)
        self.assertIn(state_path, sealed)
        (self.repo / "a.txt").write_text("unrecorded edit\n")
        with self.assertRaises(ValueError):
            binding.observe(self.contract, value, "api", "a", workflow=workflow, repair_state=state_path)
        with self.assertRaisesRegex(ValueError, "current validated review"):
            accept.advance(self.project, self.contract, "api", "a")

    def test_explicit_reviewer_blocker_is_preserved_without_retry(self):
        args, _ = self.prepare_slice(retries=2)
        self.response.write_text(json.dumps({"status": "blocked", "reason": "Cannot inspect source"}))
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = auto.advance(*args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Cannot inspect source", result["reason"])
        self.assertIn("Cannot inspect source", result["observation"]["agent"]["result"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-slice-review-*-task.json"))))

    def test_source_change_after_dispatch_cannot_be_recorded_as_reviewed(self):
        args, _ = self.prepare_slice()
        result = auto.advance(*args)
        identifier = result["phase_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            observed = auto.phase.agent_operation.inspect(self.run / "operations", identifier)
            if observed["status"] == "result":
                break
            time.sleep(.05)
        else:
            self.fail("Reviewer did not produce its result")
        (self.repo / "a.txt").write_text("unrecorded change\n")
        with self.assertRaises(ValueError):
            auto.advance(*args)
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api/slices/a")[-1][2]["status"])

    def test_acceptance_rechecks_source_after_clean_review(self):
        args, _ = self.prepare_slice()
        result = auto.advance(*args)
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = auto.advance(*args)
        self.assertEqual("reviewed", result["status"], result)
        (self.repo / "a.txt").write_text("changed after review\n")
        with self.assertRaises(ValueError):
            accept.advance(self.project, self.contract, "api", "a")
        self.assertEqual("reviewed", workflow.history(self.run / "api/slices/a")[-1][2]["status"])

    def test_scheduler_resumes_existing_slice_review_and_accepts_it(self):
        self.prepare_slice(retries=1)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
            "description": "Fix the original scenario", "started_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()})
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 60
        selection, slice_implementation, slice_checks, _, _, slice_gate = schedule.slice_components()
        components = (selection, slice_implementation, slice_checks, auto, accept, slice_gate)
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(auto.repository_review, "ensure_models"):
            result = schedule.step(*args)
            while result["status"] in {"running", "uncertain", "reviewed", "accepted"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = schedule.step(*args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("slice-implement", result["stage"])
        self.assertEqual("b", result["slice_id"])
        self.assertEqual("accepted", workflow.history(self.run / "api/slices/a")[-1][2]["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-slice-review-*-task.json"))))
        (self.repo / "b.txt").write_text("b1\n")
        self.move_slice("b", "implemented", ["b.txt"], author_agent_id="author-b", matrix_path=self.slice_matrix("b"))
        self.move_slice("b", "pre-review-passed", ["b.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        body = json.loads(Path(self.slice_review("b", ["b.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(auto.repository_review, "ensure_models"):
            result = schedule.step(*args)
            while result["status"] in {"running", "uncertain", "reviewed", "accepted"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = schedule.step(*args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("slice-integration", result["stage"])
        self.assertTrue(Path(result["gate_path"]).is_file())
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])

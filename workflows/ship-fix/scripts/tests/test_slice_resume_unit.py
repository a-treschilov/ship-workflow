"""Reobserve one recorded slice worker before continuing its controller."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from autonomous_schedule_fixtures import supervisor


class SliceResumeTests(unittest.TestCase):
    def setUp(self):
        self.identifier = "auto-slice-implement-" + "a" * 64
        self.request = {"status": "running", "stage": "slice-implement", "repo": "api", "slice_id": "a",
                        "phase_id": self.identifier,
                        "deadline_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}

    def test_selects_original_stopped_operation_and_rejects_mismatches(self):
        stopped = {"status": "stopped", "last_result": self.request}
        self.assertEqual(self.request, supervisor.operation_observation_request(stopped))
        for change in ({"stage": "slice-review"}, {"slice_id": None},
                       {"observation": {"operation": "another"}}, {"unresolved_operations": [{}]}):
            self.assertIsNone(supervisor.operation_observation_request({"status": "stopped",
                                                                     "last_result": {**self.request, **change}}))
        marker = {**self.request, "status": "uncertain", "observation_only": True,
                  "reconciliation_required": True, "observation": {"status": "unavailable", "possibly_live": True}}
        self.assertEqual(marker, supervisor.operation_observation_request(marker))
        uncertain = {**self.request, "status": "uncertain"}
        self.assertEqual(uncertain, supervisor.operation_observation_request({"status": "stopped", "last_result": uncertain}))
        for stage, name in (("preflight", "preflight"), ("pre-review", "pre-review"), ("gates", "gates"),
                            ("gates", "gate-repair"), ("assessment", "checker"),
                            ("assessment", "plan-gap"), ("review-fix", "repair"),
                            ("static-preflight", "static-preflight"), ("static-pre-review", "static-pre-review"),
                            ("static-gates", "static-gates"), ("scenario-before", "scenario"),
                            ("scenario-after", "scenario")):
            repo = {key: value for key, value in self.request.items() if key != "slice_id"}
            repo.update(stage=stage, phase_id="auto-" + name + "-" + "b" * 64)
            self.assertEqual(repo, supervisor.operation_observation_request({"status": "stopped", "last_result": repo}))

    def test_observes_same_bound_worker_without_dispatch(self):
        contract = Path("/run/contract.json")
        operations = contract.parent / "operations"
        task_path = operations / (self.identifier + "-task.json")
        start_path = contract.parent / "telemetry" / (self.identifier + "-start.json")
        task = {"id": self.identifier, "contract_path": str(contract), "contract_sha256": "contract-hash",
                "phase_start_path": str(start_path), "phase_start_sha256": "start-hash"}
        start = {"event": "phase-start", "phase": "implement", "phase_id": self.identifier,
                 "repo": "api", "slice_id": "a"}
        value = {"repos": ["api"], "slice_schedules": {"api": {"path": "/schedule"}}}
        def read(path):
            return (task, "task-hash") if Path(path) == task_path else (start, "start-hash")
        agent = supervisor.schedule.review.phase.agent_operation
        inspect = Mock(side_effect=[{"status": "running"}, {"status": "result"}, {"status": "uncertain"},
                                    {"status": "running", "binding_status": "unverified"}])
        with patch.object(supervisor.runtime, "guard"), patch.object(supervisor.workflow, "selected_slice"), \
             patch.object(supervisor.workflow, "guarded_sha", return_value="contract-hash"), \
             patch.object(supervisor.journal, "read", side_effect=read), patch.object(agent, "inspect", inspect), \
             patch.object(agent, "start", side_effect=AssertionError("must not dispatch")):
            self.assertEqual("running", supervisor.observe_recorded_operation(contract, value, self.request)["status"])
            self.assertEqual("finished", supervisor.observe_recorded_operation(contract, value, self.request)["status"])
            self.assertEqual("uncertain", supervisor.observe_recorded_operation(contract, value, self.request)["status"])
            self.assertEqual("uncertain", supervisor.observe_recorded_operation(contract, value, self.request)["status"])
            start["slice_id"] = "other"
            with self.assertRaisesRegex(ValueError, "phase differs"):
                supervisor.observe_recorded_operation(contract, value, self.request)
        self.assertEqual(4, inspect.call_count)

    def test_gate_requires_matching_intent_and_confirmed_group_output(self):
        contract = Path("/run/contract.json")
        identifier = "auto-slice-pre-review-" + "b" * 64
        request = {**self.request, "stage": "slice-pre-review", "phase_id": identifier}
        task = {"id": identifier, "contract_path": str(contract), "contract_sha256": "contract-hash",
                "repo": "api", "slice_id": "a", "argv": ["check"], "cwd": "/project", "locks": []}
        intent = {"schema_version": 1, "id": identifier, "argv": ["check"], "cwd": "/project", "locks": [], "stdin_sha256": None,
                  "policy_contract": str(contract)}
        observed = {"status": "uncertain", "intent": intent, "process": {"status": "exited",
                    "stdout_sha256": "output-hash", "stderr_sha256": "output-hash"}}
        value = {"repos": ["api"], "slice_schedules": {"api": {"path": "/schedule"}}}
        def digest(path, _value):
            if Path(path) == contract:
                return "contract-hash"
            return "c" * 64 if Path(path).name == "state-1.json" else "output-hash"
        with patch.object(supervisor.runtime, "guard"), patch.object(supervisor.workflow, "selected_slice"), \
             patch.object(supervisor.workflow, "guarded_sha", side_effect=digest), \
             patch.object(supervisor.journal, "read", return_value=(task, "task-hash")), \
             patch.object(supervisor.journal, "inspect_current", return_value=observed):
            self.assertEqual("finished", supervisor.observe_recorded_operation(contract, value, request)["status"])
            intent["argv"] = ["different"]
            with self.assertRaisesRegex(ValueError, "intent differs"):
                supervisor.observe_recorded_operation(contract, value, request)
            intent["argv"] = ["check"]
            observed["process"]["stdout_sha256"] = "changed"
            with self.assertRaisesRegex(ValueError, "output changed"):
                supervisor.observe_recorded_operation(contract, value, request)
            observed["process"]["stdout_sha256"] = "output-hash"
            for stage, name in (("preflight", "preflight"), ("pre-review", "pre-review"), ("gates", "gates"),
                                ("scenario-before", "scenario")):
                repo_request = {key: item for key, item in request.items() if key != "slice_id"}
                repo_request.update(stage=stage, phase_id="auto-" + name + "-" + "c" * 64)
                task.update(id=repo_request["phase_id"], slice_id=None)
                intent["id"] = repo_request["phase_id"]
                if stage.startswith("scenario-"):
                    task["repo"] = "api"
                    task["boundary"] = "before"
                else:
                    task.pop("repo", None)
                    task.update(state_path="/run/api/state-1.json", state_sha256="c" * 64,
                                argv=["check", "--repo", "api", "--contract", str(contract)])
                    intent["argv"] = task["argv"]
                self.assertEqual("finished", supervisor.observe_recorded_operation(contract, value, repo_request)["status"])


if __name__ == "__main__":
    unittest.main()

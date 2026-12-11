"""A dependent slice can recover a launch failure during dependency recheck."""

import importlib.util
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_sliced_dependency_gate_real import SlicedDependencyGateRealTests
from test_sliced_plan_gap_coordinator_real import auto, slice_accept, slice_checks, slice_review, workflow


class SlicedDependencyPreintentTests(SlicedDependencyGateRealTests):
    def test_checker_gap_reopens_contributors_and_rechecks_to_completion(self):
        self.prepare_run(check_code=self.slice_check_code, gate_code="print('gate passed')", checker=True,
                         complete_inventory=True, full_repair_policy=True, technical_retries=1)
        self.executable.write_text(self.host_code())
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_dependency_preintent_schedule", path)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        selection, _, _, _, _, gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        coordinator = schedule.load("autonomous_slice_plan_gap")
        coordinator_load = coordinator.load
        original_load = schedule.load
        injected = {}

        def coordinator_modules(name):
            module = coordinator_load(name)
            if name != "autonomous_slice_checks":
                return module
            original = module.advance
            def advance(project, contract, repo, slice_id, **kwargs):
                if slice_id != "b" or not kwargs.get("integration_path") or injected:
                    return original(project, contract, repo, slice_id, **kwargs)
                def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
                    injected["id"] = identifier
                    launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                              "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract}
                    (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
                    (directory / (identifier + "-worker-stderr")).write_text("dependency worker failed before intent")
                    return None
                with patch.object(module.journal, "start_worker", side_effect=fail):
                    return original(project, contract, repo, slice_id, **kwargs)
            module.advance = advance
            return module

        def loaded(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda *args: coordinator.advance(*args, verify_models=False))
            return original_load(name)

        args, deadline, result = (self.project, self.contract, "codex", str(self.executable)), time.monotonic() + 1800, {}
        with patch.object(schedule, "slice_components", return_value=components), \
             patch.object(schedule, "load", side_effect=loaded), \
             patch.object(coordinator, "load", side_effect=coordinator_modules), \
             patch.object(auto.implementation.review, "ensure_models"), \
             patch.object(slice_review.repository_review, "ensure_models"), \
             patch.object(schedule.review, "ensure_models"), \
             patch.object(schedule.assessment.review, "ensure_models"):
            while time.monotonic() < deadline:
                result = schedule.step(*args)
                if result["status"] in {"completed", "blocked"}:
                    break
                time.sleep(.1)
        self.assertEqual("completed", result["status"], result)
        self.assertTrue(injected, "Dependent slice did not exercise its launch retry")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (injected["id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedDependencyPreintentTests("test_dependency_failed_check_resumes_its_author")])

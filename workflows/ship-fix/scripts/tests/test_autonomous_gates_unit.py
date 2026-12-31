"""Preflight decision checks without lifecycle state or worker processes."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("autonomous_gates_unit", HERE / "autonomous_gates.py")
gates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gates)


class AutonomousGateUnitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("/synthetic")
        self.repo = self.root / "source"
        self.run = self.root / "run-1"
        self.contract = str(self.run / "contract.json")
        self.scope = str(self.run / "scope.json")
        self.initial = str(self.run / "initial.json")
        self.project = self.root / "project"

    def test_check_budget_counts_retirements_not_recovery_attempt_numbers(self):
        state_hash = "a" * 64
        for kind, group, retry in (("pre-review", "pre_review_checks", gates.preintent_retry),
                                   ("gates", "required_gates", gates.gate_preintent_retry)):
            base = ("auto-pre-review-" if kind == "pre-review" else "auto-gates-") + state_hash
            retired = base + "-retry-1"
            value = {"autonomy": {"technical_retries": 2, "recovery_retries": 1},
                     group: {"api": [{"id": "check", "kind": "empirical"}]}}
            def marker(_contract, identifier):
                return (Path("/synthetic") / (identifier + "-retired"),)
            def successful(_contract, _value, _repo, _state_hash, identifier, **_kwargs):
                return {"request_path": "/recovery"} if identifier == base else None
            budget = {}
            with self.subTest(kind=kind), patch.object(gates.runtime, "guard"), \
                 patch.object(retry, "paths", side_effect=marker), patch.object(retry, "validate"), \
                 patch.object(gates.review.phase, "artifact_exists", side_effect=lambda path: path.name == retired + "-retired"), \
                 patch.object(gates.workflow, "guarded_exists", return_value=False), \
                 patch.object(gates, "load", return_value=SimpleNamespace(successful=successful)):
                selected = gates.check_attempt(Path(self.contract), value, "api", state_hash, kind=kind,
                                               retry_budget=budget)
            self.assertEqual(2, selected)
            self.assertEqual({"technical_retries_used": 1, "technical_retries_limit": 2}, budget)

    def test_locked_consumer_preflight_rechecks_producer_before_execution(self):
        contract = Path(self.contract)
        previous_path = self.run / "api/state-1.json"
        identifier = "auto-preflight-" + "a" * 64
        argv = [sys.executable, "-c", "pass"]
        locks = [{"path": str(self.root / "fake.lock"), "mode": "exclusive"}]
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

"""Executable v2 lifecycle fixtures, without agents, Docker or product repositories."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture, SCRIPT, state, workflow

class WorkflowRecoveryTests(LifecycleFixture, unittest.TestCase):
    def test_repair_recovery_does_not_read_excluded_declarations(self):
        protected = self.run / "private"
        protected.mkdir()
        source = protected / "recovery.json"
        source.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        for operation, field in ((workflow.phase_binding_recovery, "phase_binding_recovery_path"),
                                 (workflow.author_identity_recovery, "author_identity_recovery_path")):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    operation(self.contract, value, "api", {field: str(source)}, [], {})

    def test_budget_grant_does_not_read_excluded_file(self):
        protected = self.run / "private"
        protected.mkdir()
        grant = protected / "grant.json"
        grant.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        events = [(1, self.run / "api/state-1.json", {"status": "needs-fix"})]
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.apply_budget_grant(self.contract, value, "api",
                                        {"status": "needs-fix", "budget_grant_path": str(grant)}, events, {}, {})

    def test_replacement_freezes_bootstrap_read_policy(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        for run in (old, new):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        prior = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        old_contract = old / "contract.json"
        old_contract.write_text(json.dumps(prior))
        state.validate_run(str(old_contract), "first", workflow)
        draft = new / "inputs/replacement-contract.json"
        draft.write_text(json.dumps({**prior, "run_id": "new"}))
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("fixture")
        bootstrap = ((str(self.repo), ("private",)),)
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=bootstrap,
                                         check=True)
        self.assertEqual("ready", checked["status"])
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=(),
                                   expected_check=checked["check_sha256"])
        workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=bootstrap,
                               expected_check=checked["check_sha256"])
        published = new / "contract.json"
        self.assertEqual(bootstrap, state.contract_read_policy(str(published)))
        value = workflow.contract(str(published))
        self.assertEqual(bootstrap, workflow.read_policy(value))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.guarded_load(private / "secret.txt", value)

    def test_replace_setup_preserves_files_and_binds_successor(self):
        plans = self.root / "plans"
        old_run = plans / ".fix-runs" / "old"
        new_run = plans / ".fix-runs" / "new"
        old_run.mkdir(parents=True)
        (new_run / "inputs").mkdir(parents=True)
        old = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        new = {**old, "run_id": "new"}
        for run, contract in ((old_run, old), (new_run, new)):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        old_contract = old_run / "contract.json"
        old_contract.write_text(json.dumps(old))
        state.validate_run(str(old_contract), "first", workflow)
        original = {p: p.read_bytes() for p in old_run.rglob("*") if p.is_file()}
        draft = new_run / "inputs/replacement-contract.json"
        draft.write_text(json.dumps(new))
        missing_policy = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup",
                                         "--contract", str(old_contract), "--successor-draft", str(draft),
                                         "--reason", "Correct the approved scope"], capture_output=True, text=True)
        self.assertNotEqual(0, missing_policy.returncode)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        draft.write_text(json.dumps({**new, "budget_work_items": {"api": "different"}}))
        with self.assertRaisesRegex(ValueError, "work item mismatch"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertFalse((old_run / "setup-replacement.json").exists())
        other_repo = self.root / "other-repository"
        other_repo.mkdir()
        draft.write_text(json.dumps({**new, "repo_paths": {"api": str(other_repo)}}))
        with self.assertRaisesRegex(ValueError, "repository mismatch"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertFalse((old_run / "setup-replacement.json").exists())
        draft.write_text(json.dumps(new))
        before_check = {p: p.read_bytes() for run in (old_run, new_run)
                        for p in run.rglob("*") if p.is_file()}
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("ready", checked["status"])
        original_metadata = (old_run / "run.json").read_bytes()
        validate_stores = workflow.validate_store_roots
        def change_setup_during_check(value):
            validate_stores(value)
            (old_run / "run.json").write_bytes(original_metadata + b" ")
        with patch.object(workflow, "validate_store_roots", side_effect=change_setup_during_check):
            with self.assertRaisesRegex(ValueError, "Original setup changed during replacement check"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=())
        (old_run / "run.json").write_bytes(original_metadata)
        original_draft = draft.read_bytes()
        def change_draft_during_check(value):
            validate_stores(value)
            draft.write_bytes(original_draft + b" ")
        with patch.object(workflow, "validate_store_roots", side_effect=change_draft_during_check):
            with self.assertRaisesRegex(ValueError, "Successor setup changed during replacement check"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=(), expected_check=checked["check_sha256"])
        draft.write_bytes(original_draft)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        self.assertEqual(before_check, {p: p.read_bytes() for run in (old_run, new_run)
                                        for p in run.rglob("*") if p.is_file()})
        policy = self.root / "read-policy.json"
        policy.write_text("{}")
        with self.assertRaisesRegex(ValueError, "read policy changed while acquiring locks"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), policy_path=policy, policy_sha256="0" * 64)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", str(policy),
                                 "--bootstrap-read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ready", json.loads(result.stdout)["status"])
        old_work = old_run / "state-1.json"
        new_work = new_run / "state-1.json"
        old_work.write_text("{}")
        new_work.write_text("{}")
        draft.write_text(json.dumps({**new, "slice_schedules": []}))
        blocked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("blocked", blocked["status"])
        self.assertTrue({"original_setup", "successor_setup", "slice_schedules"} <=
                        {item.get("check") for item in blocked["blockers"]})
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual({"original_setup", "successor_setup", "slice_schedules"},
                         {item.get("check") for item in json.loads(result.stdout)["blockers"]})
        old_work.unlink()
        new_work.unlink()
        draft.write_text(json.dumps(new))
        private = self.repo / "private"
        private.mkdir()
        forbidden_policy = private / "policy.json"
        forbidden_policy.write_text("not JSON")
        bootstrap = json.dumps({"repo_paths": {"api": str(self.repo)}, "read_excludes": {"api": ["private"]}})
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", str(forbidden_policy),
                                 "--bootstrap-read-policy", bootstrap], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("read_excludes", result.stderr)
        forbidden_policy.unlink()
        private.rmdir()
        draft.write_text(json.dumps({**new, "slice_schedules": []}))
        with patch.object(workflow, "budget_continuity", side_effect=ValueError("broken predecessor history")):
            diagnostic = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                                bootstrap_policy=(), check=True)
        self.assertEqual("blocked", diagnostic["status"])
        self.assertTrue({"predecessor_discovery", "slice_schedules"} <=
                        {item.get("check") for item in diagnostic["blockers"]})
        draft.write_text(json.dumps(new))
        excluded = plans / ".fix-runs" / "unreadable"
        excluded.mkdir()
        (excluded / "contract.json").write_text("{")
        guarded_names = workflow.guarded_names
        def refuse_excluded(directory, value, **kwargs):
            self.assertNotEqual(excluded, Path(directory))
            return guarded_names(directory, value, **kwargs)
        with patch.object(workflow, "guarded_names", side_effect=refuse_excluded):
            skipped = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                             bootstrap_policy=(), check=True,
                                             excluded_related_runs=["unreadable"])
        self.assertEqual("blocked", skipped["status"])
        self.assertTrue(any(item.get("check") == "related_runs" for item in skipped["blockers"]))
        policy = ((str(plans / ".fix-runs"), ("unreadable",)),)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            state.guard_excluded_paths(excluded / "contract.json", policy, pinned=True)
        draft.write_text(json.dumps({**new, "budget_continuity": [{"repo": "api",
                         "source_contract_path": str(excluded / "contract.json") }]}))
        with patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=(), check=True,
                                       excluded_related_runs=["unreadable"])
        self.assertNotIn(excluded / "contract.json", [Path(call.args[0]) for call in loads.call_args_list])
        draft.write_text(json.dumps(new))
        with self.assertRaisesRegex(ValueError, "requires check mode"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), excluded_related_runs=["unreadable"])
        (excluded / "contract.json").unlink()
        excluded.rmdir()
        unrelated = plans / ".fix-runs" / "unrelated"
        unrelated.mkdir()
        unrelated_contract = unrelated / "contract.json"
        unrelated_contract.write_text(json.dumps({**new, "run_id": "unrelated",
                                                   "budget_work_items": {"api": "other"}}))
        observed = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                          bootstrap_policy=(), check=True)
        self.assertEqual("ready", observed["status"])
        unrelated_contract.write_text(unrelated_contract.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), expected_check=observed["check_sha256"])
        unrelated_contract.unlink()
        unrelated.rmdir()
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "A different reason", bootstrap_policy=(),
                                   expected_check=checked["check_sha256"])
        self.assertFalse((old_run / "setup-replacement.json").exists())
        unexpected_contract = new_run / "contract.json"
        unexpected_contract.write_text(json.dumps(new))
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("blocked", checked["status"])
        self.assertTrue(any(item.get("check") == "publication" for item in checked["blockers"]))
        unexpected_contract.unlink()
        publish = workflow.publish_once
        def interrupt_temporary(path, payload, value, **kwargs):
            if path == old_run / "setup-replacement.json":
                kwargs["temporary_path"].write_bytes(b"partial")
                raise OSError("interrupted temporary write")
            publish(path, payload, value, **kwargs)
        with patch.object(workflow, "publish_once", side_effect=interrupt_temporary):
            with self.assertRaisesRegex(OSError, "interrupted temporary write"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        def interrupt_publication(path, payload, value, **kwargs):
            if path == new_run / "contract.json":
                raise OSError("interrupted")
            publish(path, payload, value, **kwargs)
        with patch.object(workflow, "publish_once", side_effect=interrupt_publication):
            with self.assertRaisesRegex(OSError, "interrupted"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertTrue((old_run / "setup-replacement.json").is_file())
        self.assertFalse((new_run / "contract.json").exists())
        with self.assertRaisesRegex(ValueError, "Conflicting replacement"):
            workflow.replace_setup(str(old_contract), str(draft), "Different reason", bootstrap_policy=())
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--contract", str(old_contract),
                                 "--successor-draft", str(draft), "--reason", "Correct the approved scope", "--read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        new_contract = new_run / "contract.json"
        result = workflow.contract(new_contract)
        self.assertEqual("old", result["_setup_replacements"][0]["run_id"])
        state.validate_run(str(new_contract), "replacement", workflow)
        digest = workflow.digest(str(new_contract), "api")
        self.assertEqual("old", digest["setup_replacements"][0]["run_id"])
        self.assertEqual("uninitialized", digest["current_status"])
        self.assertEqual("replaced", workflow.digest(str(old_contract), "api")["current_status"])
        self.assertEqual(original, {p: p.read_bytes() for p in original})
        closure = old_run / "setup-replacement.json"
        closure_bytes = closure.read_bytes()
        closure.write_bytes(closure_bytes + b" ")
        with self.assertRaisesRegex(ValueError, "closure mismatch"):
            workflow.contract(new_contract)
        closure.write_bytes(closure_bytes)
        setup_end = old_run / "telemetry/setup-first-end.json"
        original_end = setup_end.read_bytes()
        setup_end.write_bytes(original_end + b" ")
        with self.assertRaisesRegex(ValueError, "setup artifacts changed"):
            workflow.contract(new_contract)
        setup_end.write_bytes(original_end)
        third_run = plans / ".fix-runs/third"
        (third_run / "inputs").mkdir(parents=True)
        (third_run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": "third",
                                                         "workflow": "fix", "repos": ["api"]}))
        third_draft = third_run / "inputs/replacement-contract.json"
        third_draft.write_text(json.dumps({**new, "run_id": "third"}))
        workflow.replace_setup(str(new_contract), str(third_draft), "Correct it again", bootstrap_policy=())
        third = workflow.contract(third_run / "contract.json")
        self.assertEqual(["new", "old"], [item["run_id"] for item in third["_setup_replacements"]])
        with self.assertRaisesRegex(ValueError, "replacement cycle"):
            workflow.replacement_chain({**new, "setup_replacement": {
                "contract_path": str(new_contract), "contract_sha256": "f" * 64, "reason": "cycle", "files": {}}},
                new_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.contract(old_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.mark_work_started(old_contract)
        self.assertFalse((old_run / "activity-started.json").exists())
        validation = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-run", "--contract",
                                     str(old_contract), "--attempt-id", "after-closure"],
                                    capture_output=True, text=True)
        self.assertNotEqual(0, validation.returncode)
        self.assertFalse((old_run / "telemetry/setup-after-closure-start.json").exists())
        captured = old_run / "late-capture.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(captured)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(captured.exists())
        alias = self.root / "run-alias"
        alias.symlink_to(old_run, target_is_directory=True)
        aliased_output = alias / "aliased-capture.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(aliased_output)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(aliased_output.exists())
        contract_alias = self.root / "alias-contract.json"
        contract_alias.symlink_to(old_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.mark_work_started(contract_alias, "api")
        validation = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-run", "--contract",
                                     str(contract_alias), "--attempt-id", "aliased"], capture_output=True, text=True)
        self.assertNotEqual(0, validation.returncode)
        self.assertFalse((old_run / "telemetry/setup-aliased-start.json").exists())
        old_contract.write_bytes(old_contract.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            workflow.contract(third_run / "contract.json")

    def test_concurrent_replacements_have_one_winner(self):
        group = self.root / "plans/.fix-runs"
        old = group / "old"
        old.mkdir(parents=True)
        metadata = {"schema_version": 2, "workflow": "fix", "repos": ["api"]}
        (old / "run.json").write_text(json.dumps({**metadata, "run_id": "old"}))
        old_contract = old / "contract.json"
        original = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        old_contract.write_text(json.dumps(original))
        state.validate_run(str(old_contract), "first", workflow)
        processes = []
        for identifier in ("one", "two"):
            run = group / identifier
            (run / "inputs").mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({**metadata, "run_id": identifier}))
            draft = run / "inputs/replacement-contract.json"
            draft.write_text(json.dumps({**original, "run_id": identifier}))
            processes.append(subprocess.Popen(["python3", "-I", "-B", str(SCRIPT), "replace-setup",
                                              "--contract", str(old_contract), "--successor-draft", str(draft),
                                              "--reason", "Correct scope", "--read-policy", "{}"], stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True))
        results = [process.communicate(timeout=30) for process in processes]
        self.assertEqual([0, 1], sorted(process.returncode for process in processes), results)
        winners = [group / name / "contract.json" for name in ("one", "two") if (group / name / "contract.json").exists()]
        self.assertEqual(1, len(winners))
        workflow.contract(winners[0])

    def test_predecessor_repair_telemetry_requires_charged_state(self):
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("actual", run_group=group)
        self.ready()
        source = self.contract
        start = self.run / "telemetry/repair-start.json"
        end = self.run / "telemetry/repair-end.json"
        workflow.phase_from_flags(source, str(start), phase_id="repair", phase="review-fix", event="phase-start",
                                  repo="api", at="2025-01-01T00:00:00Z")
        self.new_budget_run("new", predecessor=source, run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        with self.assertRaisesRegex(ValueError, "open work phase"):
            workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c)
        second_start = Path(source).parent / "telemetry/other-start.json"
        workflow.phase_from_flags(source, str(second_start), phase_id="other", phase="review-fix",
                                  event="phase-start", repo="api", at="2025-01-01T00:00:00Z")
        malformed = Path(source).parent / "telemetry/bad-start.json"
        malformed.write_text("{")
        diagnostics = []
        workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c,
                                      diagnostics=diagnostics)
        self.assertEqual({"repair", "other", "bad"}, {item["phase_id"] for item in diagnostics})
        self.assertIn("start.repair_source", next(item for item in diagnostics
                                                  if item["phase_id"] == "repair")["missing_bindings"])
        malformed.unlink()
        second_start.unlink()
        workflow.phase_from_flags(source, str(end), phase_id="repair", phase="review-fix", event="phase-end",
                                  repo="api", status="passed", at="2025-01-01T00:01:00Z")
        with self.assertRaisesRegex(ValueError, "repair phase repair is missing"):
            workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c)
        self.assertFalse((Path(source).parent / "api/successor-reservation.json").exists())

    def test_replace_setup_recovers_legacy_repair_with_approved_observations(self):
        self.legacy_replacement()

    def test_replace_setup_refuses_reverted_write_outside_legacy_scope(self):
        self.legacy_replacement(outside_scope=True)

    def test_replace_setup_refuses_legacy_failed_launch_overlapping_work(self):
        self.legacy_replacement(overlap=True)

    def test_replace_setup_refuses_unapproved_legacy_author(self):
        self.legacy_replacement(unauthorized=True)

    def test_replace_setup_refuses_gaps_in_signed_legacy_observation(self):
        self.legacy_replacement(coverage_gap=True)

    def test_replace_setup_refuses_writer_after_legacy_submission(self):
        self.legacy_replacement(settlement_writer=True)

    def test_generic_capture_refuses_reserved_legacy_run(self):
        reservation = self.run / "api/successor-reservation.json"
        reservation.write_text("{}")
        output = self.run / "unexpected.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(output)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("reserved for a successor", result.stderr)
        self.assertFalse(output.exists())

    def test_replacement_applies_bootstrap_exclusions_before_reading_contracts(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        contract = old / "contract.json"
        draft = new / "inputs/replacement-contract.json"
        contract.write_text("{}")
        draft.write_text("{}")
        for protected in (contract, draft):
            relative = protected.relative_to(self.root).as_posix()
            with self.subTest(protected=protected):
                with patch.object(workflow.state, "load", side_effect=AssertionError("excluded file was read")):
                    with self.assertRaisesRegex(ValueError, "read_excludes"):
                        workflow.replace_setup(str(contract), str(draft), "correct scope",
                                               bootstrap_policy=((str(self.root), (relative,)),))

    def test_replace_setup_keeps_predecessor_gate_budget(self):
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("actual", run_group=group)
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        self.source.write_text("review repair\n")
        proof = self.evidence("fix.ac-1")
        proof_record = state.load(proof)
        proof_record["claims"] = [{"id": "api-1", "assertion": "observable fix verified"}]
        self.save(Path(proof).name, proof_record)
        applied = self.save("round-1-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [proof]}], failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        disposition = [{"id": "api-1", "status": "resolved", "reason": "fix checked", "evidence_paths": [proof]}]
        self.move("reviewed", review_path=self.review(dispositions=disposition))
        failed = self.evidence("gate.tests", status="failed")
        legacy_start = self.run / "telemetry/legacy-gate-start.json"
        legacy_end = self.run / "telemetry/legacy-gate-end.json"
        legacy = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repo": None,
                  "phase_id": "legacy-gate", "phase": "gate-fix", "event": "phase-start", "session_id": "",
                  "at": datetime.now(timezone.utc).isoformat()}
        state.write_once(legacy_start, legacy)
        self.source.write_text("gate repair\n")
        state.write_once(legacy_end, {**legacy, "event": "phase-end", "status": "passed",
                                     "at": datetime.now(timezone.utc).isoformat(),
                                     "start_sha256": workflow.sha(legacy_start)})
        self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        actual = self.contract
        audit = workflow.validate_history(actual, "api")
        self.assertEqual(1, audit["gate_fix_budget"]["current_used_attempts"])
        phase_start = self.run / "telemetry/legacy-review-start.json"
        phase_end = self.run / "telemetry/legacy-review-end.json"
        workflow.phase_from_flags(actual, str(phase_start), phase_id="legacy-review", phase="review", event="phase-start",
                                  repo="api", at="2025-01-01T00:00:00Z")
        workflow.phase_from_flags(actual, str(phase_end), phase_id="legacy-review", phase="review", event="phase-end",
                                  repo="api", status="passed", at="2025-01-01T00:01:00Z")
        self.new_budget_run("setup", predecessor=actual, run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "setup", "workflow": "fix", "repos": ["api"]})
        setup = self.contract
        state.validate_run(setup, "setup", workflow)
        self.new_budget_run("replacement", predecessor=actual, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 1
        self.save("run.json", {"schema_version": 2, "run_id": "replacement", "workflow": "fix", "repos": ["api"]})
        self.c["telemetry_policy"] = {"repair_phase_required": True, "run_local_seals": True}
        draft = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        missing = copy.deepcopy(self.c)
        missing.pop("budget_continuity")
        missing.pop("successor_scopes")
        Path(draft).write_text(json.dumps(missing))
        with self.assertRaisesRegex(ValueError, "predecessor is missing"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        Path(draft).write_text(json.dumps(self.c))
        with self.assertRaisesRegex(ValueError, "cannot reduce carried budget"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        self.c["budget_continuity"][0]["used_passes"] = 2
        Path(draft).write_text(json.dumps(self.c))
        duplicate_start = Path(actual).parent / "telemetry/legacy-gate-duplicate-start.json"
        duplicate_end = Path(actual).parent / "telemetry/legacy-gate-duplicate-end.json"
        state.write_once(duplicate_start, {**state.load(legacy_start), "phase_id": "legacy-gate-duplicate"})
        state.write_once(duplicate_end, {**state.load(legacy_end), "phase_id": "legacy-gate-duplicate",
                                        "start_sha256": workflow.sha(duplicate_start)})
        with self.assertRaisesRegex(ValueError, "Multiple repair phases claim the same lifecycle state"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        duplicate_start.unlink()
        duplicate_end.unlink()
        workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        reservation = Path(actual).parent / "api/successor-reservation.json"
        self.assertTrue(reservation.is_file())
        with self.assertRaisesRegex(ValueError, "reserved for a successor"):
            workflow.mark_work_started(actual, "api")
        reserved_bytes = reservation.read_bytes()
        reservation.unlink()
        with self.assertRaisesRegex(ValueError, "reservation is missing"):
            workflow.contract(self.contract)
        reservation.write_bytes(reserved_bytes)
        end_before = phase_end.read_bytes()
        phase_end.write_bytes(end_before + b" ")
        with self.assertRaisesRegex(ValueError, "already reserved|reservation mismatch"):
            workflow.contract(self.contract)
        phase_end.write_bytes(end_before)
        value = workflow.contract(self.contract)
        lineage = workflow.GateFixLineage(value, "api")
        workflow.budget_continuity(value, "api", self.contract, gate_lineage=lineage)
        self.assertEqual(1, lineage.summary(0)["historical_used_attempts"])
        self.assertEqual(audit["history_sha256"], self.c["budget_continuity"][0]["source_history_sha256"])
        self.ready()
        setup_closure = Path(setup).parent / "setup-replacement.json"
        closure_before = setup_closure.read_bytes()
        setup_closure.write_bytes(closure_before + b" ")
        with self.assertRaisesRegex(ValueError, "closure mismatch"):
            workflow.validate_history(self.contract, "api")
        setup_closure.write_bytes(closure_before)
        self.implement()
        self.verify()
        completion = self.run / "completion.json"
        workflow.complete(self.contract, str(completion))
        certificate = state.load(completion)
        self.assertEqual("setup", certificate["setup_replacements"][0]["run_id"])
        self.assertEqual(1, certificate["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual(2, certificate["repos"]["api"]["review_budget"]["historical_used_passes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        replacement = self.contract
        self.new_budget_run("later", predecessor=replacement, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        summary = workflow.digest(self.contract, "api")
        self.assertEqual("ok", summary["status"], summary.get("errors"))
        self.assertEqual("setup", summary["setup_replacements"][0]["run_id"])
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))
        later = state.load(self.run / "completion.json")
        self.assertEqual("setup", later["setup_replacements"][0]["run_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        completion_path = self.run / "completion.json"
        original_certificate = completion_path.read_bytes()
        altered = dict(later)
        altered.pop("setup_replacements")
        completion_path.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "Completion replacement chain mismatch"):
            workflow.validate_history(self.contract, "api")
        completion_path.write_bytes(original_certificate)
        later_contract = self.contract
        self.new_budget_run("setup-again", predecessor=later_contract, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "setup-again", "workflow": "fix", "repos": ["api"]})
        setup_again = self.contract
        state.validate_run(setup_again, "first", workflow)
        self.new_budget_run("replacement-again", predecessor=later_contract, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("run.json", {"schema_version": 2, "run_id": "replacement-again", "workflow": "fix", "repos": ["api"]})
        draft_again = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        workflow.replace_setup(setup_again, draft_again, "Correct scope again", bootstrap_policy=())
        value = workflow.contract(self.contract)
        self.assertEqual("setup-again", value["_setup_replacements"][0]["run_id"])
        state.validate_run(self.contract, "first", workflow)
        third_run = group / "replacement-third"
        (third_run / "inputs").mkdir(parents=True)
        (third_run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": "replacement-third",
                                                         "workflow": "fix", "repos": ["api"]}))
        third_draft = third_run / "inputs/replacement-contract.json"
        third_draft.write_text(json.dumps({**self.c, "run_id": "replacement-third"}))
        workflow.replace_setup(self.contract, str(third_draft), "Correct scope once more", bootstrap_policy=())
        third = workflow.contract(third_run / "contract.json")
        self.assertEqual(["replacement-again", "setup-again"],
                         [entry["run_id"] for entry in third["_setup_replacements"]])

    def test_recovery_reconciles_independent_histories_and_seals_decision(self):
        sources, audits = [], {}
        for number, used in enumerate((2, 1, 1), 1):
            run = self.root / f"old-{number}"
            run.mkdir()
            contract = run / "contract.json"
            contract.write_text(json.dumps({"run_id": run.name, "repos": ["api"],
                                            "repo_paths": {"api": str(self.repo)}}))
            history = run / "state.json"
            history.write_text("{}")
            source = {"run_id": run.name, "contract_path": str(contract),
                      "contract_sha256": workflow.sha(contract), "state_path": str(history),
                      "state_sha256": workflow.sha(history), "used_passes": used}
            sources.append(source)
            audits[str(contract)] = {"run_id": run.name, "state_path": str(history),
                                     "state_sha256": workflow.sha(history), "review_fix_count": used,
                                     "grants": [], "granted_additional_passes": 0}
        item = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                "user_authorization": "4 used and +2", "approval_question": "Approve 4 and +2?",
                "approved_at": "2026-01-01T00:00:00Z", "reason": "Reconcile histories",
                "additional_passes": 2, "used_passes": 4, "effective_limit": 5,
                "recovery_sources": sources}
        decision = self.save("recovery.json", item)
        item.update({"decision_path": decision, "decision_sha256": workflow.sha(decision)})
        self.c["budget_continuity"] = [item]
        with patch.object(workflow, "validate_history", side_effect=lambda path, repo, **kw: audits[str(path)]):
            self.assertEqual(1, workflow.review_budget([], self.contract, self.c, "api")[0])
            item["recovery_sources"] = [sources[0], sources[0]]
            Path(decision).write_text(json.dumps({k: v for k, v in item.items()
                                                  if k not in {"decision_path", "decision_sha256"}}))
            item["decision_sha256"] = workflow.sha(decision)
            with self.assertRaisesRegex(ValueError, "Duplicate or cyclic"):
                workflow.review_budget([], self.contract, self.c, "api")
            item["recovery_sources"] = sources
            Path(decision).write_text(json.dumps({k: v for k, v in item.items()
                                                  if k not in {"decision_path", "decision_sha256"}}))
            item["decision_sha256"] = workflow.sha(decision)
            item["used_passes"] = 3
            with self.assertRaisesRegex(ValueError, "decision does not match"):
                workflow.review_budget([], self.contract, self.c, "api")
            item["used_passes"] = 4
            Path(sources[0]["contract_path"]).write_text("{}")
            with self.assertRaisesRegex(ValueError, "contract seal mismatch"):
                workflow.review_budget([], self.contract, self.c, "api")

    def test_identified_related_run_requires_continuity(self):
        plans = self.root / "plans"
        current = plans / ".fix-runs" / "current" / "contract.json"
        current.parent.mkdir(parents=True)
        other = plans / ".ship-runs" / "earlier" / "contract.json"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"budget_work_items": {"api": "work-1"},
                                     "repo_paths": {"api": str(self.repo)}}))
        value = {"budget_work_items": {"api": "work-1"}, "repo_paths": {"api": str(self.repo)}}
        with self.assertRaisesRegex(ValueError, "missing from budget continuity"):
            workflow.check_related_budgets(value, "api", current)
        other.write_text(json.dumps({"budget_work_items": {"api": "other"},
                                     "repo_paths": {"api": str(self.repo)}}))
        workflow.check_related_budgets(value, "api", current)

    def test_repo_review_budget_uses_continuity_allowance(self):
        continuity = {"used_passes": 10, "effective_limit": 12}
        with patch.object(workflow, "budget_continuity", return_value=continuity):
            limit, grants = workflow.review_budget([], self.contract, self.c, "api")
        self.assertEqual((2, []), (limit, grants))

    def test_declared_successor_requires_budget_continuity(self):
        self.c["successor_scopes"] = [{"repo": "api", "slice_id": "s2", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "requires matching budget continuity"):
            workflow.contract(self.contract)

    def test_successor_review_base_binds_history_and_first_touch(self):
        self.ready()
        self.implement()
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        seals = workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))
        self.assertIn(audit["state_path"], seals)
        with self.assertRaisesRegex(ValueError, "Review omits predecessor changes"):
            workflow.successor_review_base(value, "api", self.contract, [], str(self.base))
        value["original_review_base"]["initial_manifest"] = latest["source_manifest"]
        with self.assertRaisesRegex(ValueError, "initial manifest differs"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))
        value["original_review_base"]["initial_manifest"] = latest["initial_manifest"]
        (self.base / "source.txt").write_text("substituted")
        with self.assertRaisesRegex(ValueError, "first-touch record differs"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_review_transition_uses_predecessor_base(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        audit = workflow.validate_history(predecessor, "api")
        latest = state.load(audit["state_path"])
        old_baseline = self.base
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["from_review"] = True
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        self.c["original_review_base"]["initial_manifest"] = latest["source_manifest"]
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "initial manifest differs"):
            workflow.contract(self.contract)
        self.c["original_review_base"]["initial_manifest"] = latest["initial_manifest"]
        self.save("contract.json", self.c)
        self.base = old_baseline
        self.ready()
        matrix = self.save("successor-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "expected output",
            "status": "unverified", "reason": "independent assessment pending", "evidence_paths": []}]))
        self.move("pre-review-passed", matrix_path=matrix, pre_review_evidence_paths=[self.evidence("early.tests")])
        review_path = self.review()
        with self.assertRaisesRegex(ValueError, "Successor review packet needs an absolute path"):
            self.move("reviewed", review_path=review_path)
        packet = self.run / "review-packet"
        workflow.packet(self.contract, "api", self.scope, str(old_baseline), str(packet))
        review = state.load(review_path)
        review["packet_path"] = str(packet / "index.json")
        review["packet_sha256"] = workflow.sha(review["packet_path"])
        Path(review_path).write_text(json.dumps(review))
        delta_path = packet / "delta.json"
        saved_delta = delta_path.read_bytes()
        delta_path.write_text(json.dumps({"repo_path": str(self.repo), "diff_base": "baseline", "changes": []}))
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("reviewed", review_path=review_path)
        delta_path.write_bytes(saved_delta)
        index_path = packet / "index.json"
        saved_index = index_path.read_bytes()
        delta = state.load(delta_path)
        delta["changes"] = []
        delta_path.write_text(json.dumps(delta))
        index = state.load(index_path)
        index["artifact_hashes"][str(delta_path)] = workflow.sha(delta_path)
        index_path.write_text(json.dumps(index))
        review["packet_sha256"] = workflow.sha(index_path)
        Path(review_path).write_text(json.dumps(review))
        with self.assertRaisesRegex(ValueError, "packet delta differs"):
            self.move("reviewed", review_path=review_path)
        delta_path.write_bytes(saved_delta)
        index_path.write_bytes(saved_index)
        review["packet_sha256"] = workflow.sha(index_path)
        Path(review_path).write_text(json.dumps(review))
        reviewed = self.move("reviewed", review_path=review_path)
        self.assertEqual(workflow.sha(predecessor), reviewed["artifact_hashes"][predecessor])
        self.assertEqual(workflow.sha(audit["state_path"]), reviewed["artifact_hashes"][audit["state_path"]])
        delta = state.load(packet / "delta.json")
        self.assertEqual(["source.txt"], [entry["path"] for entry in delta["changes"]])
        self.assertEqual(state.file_state(self.source), delta["changes"][0]["after"])

    def test_successor_review_base_rejects_unrecorded_blocked_edit(self):
        self.ready()
        self.implement()
        self.source.write_text("unrecorded edit\n")
        self.move("blocked", reason="Interrupted before repair was recorded")
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        with self.assertRaisesRegex(ValueError, "unrecorded changes after the last repair"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_review_base_rejects_unrecorded_reversion(self):
        self.ready()
        self.implement()
        self.source.write_text("before\n")
        self.move("blocked", reason="Source was reverted without recording a repair")
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        with self.assertRaisesRegex(ValueError, "unrecorded changes after the last repair"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_implementation_keeps_old_base_after_new_edit(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        latest = state.load(workflow.validate_history(predecessor, "api")["state_path"])
        old_baseline = self.base
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        self.base = old_baseline
        self.ready()
        self.source.write_text("edited again by successor\n")
        matrix = self.save("successor-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "expected output",
            "status": "unverified", "reason": "independent assessment pending", "evidence_paths": []}]))
        event = self.move("implemented", matrix_path=matrix)
        self.assertEqual(str(old_baseline), event["baseline_dir"])
        self.assertNotEqual(event["initial_manifest"], latest["initial_manifest"])

    def test_successor_initialization_refuses_unattributed_edit_in_old_scope(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        latest = state.load(workflow.validate_history(predecessor, "api")["state_path"])
        old_baseline = self.base
        self.source.write_text("someone else's work\n")
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        self.base = old_baseline
        with self.assertRaisesRegex(ValueError, "startup differs from predecessor on scoped paths"):
            self.move("initialized")
        self.assertFalse((self.run / "api/state-1.json").exists())

    def test_budget_continuity_preserves_human_decision_and_rejects_changed_source(self):
        prior = self.root / "prior-run"
        prior.mkdir()
        contract = prior / "contract.json"
        contract.write_text(json.dumps({"schema_version": 2, "workflow": "fix", "run_id": "prior-run",
                                        "repos": ["api"], "repo_paths": {"api": str(self.repo)}}))
        directory = prior / "api" / "slices" / "s2"
        directory.mkdir(parents=True)
        source = directory / "state-1.json"
        source.write_text(json.dumps({"schema_version": 2, "run_id": "prior-run", "repo": "api",
                                      "slice_id": "s2", "status": "implemented",
                                      "review_fix_count": 0,
                                      "artifact_hashes": {str(contract): workflow.sha(contract)}}))
        decision = self.root / "decision.txt"
        decision.write_text("User decision: 10 of 12")
        item = {"repo": "api", "slice_id": "s2", "source_slice_id": "s2", "approved_by": "user",
                "work_item": "work-1", "user_authorization": "10 of 12", "reason": "reconciled history",
                "approved_at": "2026-01-01T00:00:00Z", "used_passes": 10, "effective_limit": 12,
                "source_contract_path": str(contract), "source_contract_sha256": workflow.sha(contract),
                "source_state_path": str(source), "source_state_sha256": workflow.sha(source),
                "decision_path": str(decision), "decision_sha256": workflow.sha(decision)}
        self.c["budget_continuity"] = [item]
        self.c["successor_scopes"] = [{"repo": "api", "slice_id": "s2", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-history",
                                 "--contract", str(contract), "--repo", "api", "--slice", "s2"],
                                capture_output=True, text=True, check=True)
        audit = json.JSONDecoder().raw_decode(result.stdout)[0]
        self.assertEqual((str(source), 0), (audit["state_path"], audit["review_fix_count"]))
        item["source_history_sha256"] = audit["history_sha256"]
        workflow.budget_continuity(self.c, "api", self.contract, "s2")
        item["source_history_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "Slice history SHA-256 mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")
        item["source_history_sha256"] = audit["history_sha256"]
        self.assertEqual(2, item["effective_limit"] - workflow.budget_continuity(
            self.c, "api", self.contract, "s2")["used_passes"])
        original = source.read_bytes()
        source.write_text("{}")
        with self.assertRaisesRegex(ValueError, "state seal mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")
        source.write_bytes(original)
        decision.write_text("modified")
        with self.assertRaisesRegex(ValueError, "decision seal mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")

    def test_deferred_cross_repo_assessment_preserves_local_and_legacy_requirements(self):
        local_a = {"id": "a.local", "mandatory": True, "repos": ["a"]}
        local_b = {"id": "b.local", "mandatory": True, "repos": ["b"]}
        cross = {"id": "cross", "mandatory": True, "repos": ["a", "b"]}
        value = {"criteria": [local_a, local_b, cross]}
        self.assertEqual(["a.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "a")])
        cross["assessment_repo"] = "b"
        self.assertEqual(["a.local"], [x["id"] for x in workflow.criteria_for(value, "a")])
        self.assertEqual(["b.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "b")])

    def test_transition_recovers_after_partial_publication(self):
        self.move("initialized")
        first = self.run / "api/state-1.json"
        original = first.read_bytes()
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        request = self.save("ready-request.json", {"status": "ready", "source_manifest": self.initial,
                            "scope_path": self.scope, "baseline_dir": str(self.base), "preflight_path": preflight})
        output = self.run / "api/state-2.json"
        publish = state.publish_once

        def interrupted(path, writer, **kwargs):
            def partial(handle):
                handle.write(b'{"status":')
                handle.flush()
                raise OSError("partial write")
            return publish(path, partial, **kwargs)

        with patch.object(state, "publish_once", interrupted):
            with self.assertRaisesRegex(OSError, "partial write"):
                workflow.transition(self.contract, "api", request, str(output))
        self.assertFalse(output.exists())
        self.assertEqual(original, first.read_bytes())
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["states"])
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                                 "--repo", "api", "--file", request, "--out", str(output)],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-history", "--contract",
                                 self.contract, "--repo", "api"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(2, json.JSONDecoder().raw_decode(result.stdout)[0]["states"])

    def test_legacy_alias_manifest_can_continue_without_rewriting_review(self):
        if not (self.repo / "SOURCE.TXT").exists():
            self.skipTest("filesystem distinguishes case")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.source.rename(self.repo / "rename.tmp")
        (self.repo / "rename.tmp").rename(self.repo / "SOURCE.TXT")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)

        def legacy_manifest(label):
            current = state.capture(self.repo, [], read_excludes=["private"])
            current.pop("fingerprint")
            current["files"]["SOURCE.TXT"] = current["files"]["source.txt"]
            return self.save(label, {**current, "fingerprint": state.digest(current)})

        initial = legacy_manifest("legacy-initial.json")
        self.move("initialized", source_manifest=initial)
        preflight = self.save("preflight.json", self.artifact(
            status="passed", evidence_paths=[self.evidence("env.runtime", "static", source=initial)]))
        self.move("ready", preflight_path=preflight, source_manifest=initial)
        self.scope = self.save("alias-scope.json", ["source.txt", "SOURCE.TXT"])
        self.implement()
        reviewed_source = legacy_manifest("legacy-reviewed.json")
        review_path = self.review()
        review = state.load(review_path)
        review["source_fingerprint"] = state.checked_manifest(reviewed_source)["fingerprint"]
        review["coverage"]["read"] = ["SOURCE.TXT"]
        self.save("round-1-findings.json", review)
        self.move("reviewed", source_manifest=reviewed_source, review_path=review_path)
        state_path = self.run / "api/state-5.json"
        history = {path: Path(path).read_bytes() for path in [initial, reviewed_source, review_path, state_path]}
        self.assertTrue(workflow.review_budget_status(self.contract, "api")["source_matches_state"])
        unowned = self.repo / "unowned.txt"
        unowned.write_text("concurrent change")
        with self.assertRaisesRegex(ValueError, "Changes outside touched scope"):
            self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        unowned.unlink()
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(history, {path: Path(path).read_bytes() for path in history})

    def test_user_budget_grants_reject_premature_and_invalid_requests(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)

        def grant(name, previous_path, additional=1):
            grant_path = self.run / "budget-grants" / f"{name}.json"
            grant_path.parent.mkdir(parents=True, exist_ok=True)
            grant_path.write_text(json.dumps(self.artifact(
                workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=additional,
                purpose="review-fix", reason=f"Continue {name}", approved_by="user",
                user_authorization=f"Grant {additional} pass", approval_question=f"Grant {additional}?",
                approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
                previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
                review_sha256=workflow.sha(review_path), review_round=1, finding_ids=["api-1"], criterion_ids=[])))
            return str(grant_path)

        first_previous = workflow.history(self.run / "api")[-1][1]
        first_grant = grant("one", first_previous)
        with self.assertRaisesRegex(ValueError, "not exhausted"):
            self.move("needs-fix", budget_grant_path=first_grant)
        for index, invalid_count in enumerate((0, -1, 1.5, True)):
            invalid_grant = grant(f"invalid-{index}", first_previous, invalid_count)
            with self.subTest(additional_passes=invalid_count), self.assertRaisesRegex(
                    ValueError, "positive integer"):
                self.move("needs-fix", budget_grant_path=invalid_grant)
        with self.assertRaisesRegex(ValueError, "Request overrides"):
            self.move("needs-fix", budget_grant_path=first_grant, review_fix_limit=99)
        self.assertEqual(3, workflow.review_budget(
            workflow.history(self.run / "api"), self.contract, self.c, "api")[0])

    def test_repo_partial_review_fix_rejects_exhausted_budget(self):
        self.exercise_repo_partial_review_fix(exhausted=True)

    def test_review_fix_next_after_grant(self):
        from datetime import datetime, timezone
        self.enable_policy()
        self.ready()
        self.implement()
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            phase = self.repair_pair(f"grant-gap-{number}", action="plan-gap")
            self.move("edited-unverified", action="plan-gap", repair_phase_id=phase)
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review = self.review([finding])
        self.move("needs-fix", review_path=review)
        self.assertEqual("record-capped", workflow.review_fix_next(self.contract, "api")["action"])
        self.move("capped", reason="review-fix budget exhausted")
        previous = workflow.history(self.run / "api")[-1]
        self.assertEqual("request-budget-decision", workflow.review_fix_next(self.contract, "api")["action"])
        grant = self.save("budget-grants/next.json", self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="Resolve finding", approved_by="user",
            user_authorization="Grant one pass", approval_question="Grant one pass?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=4, finding_ids=["api-1"], criterion_ids=[]))
        self.move("needs-fix", budget_grant_path=grant)
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("ready", "resume", 1),
                         (decision["status"], decision["action"], decision["budget"]["remaining_passes"]), decision)

    def test_review_budget_precheck_is_read_only_and_reports_open_findings(self):
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        latest_review = self.review([finding])
        self.move("needs-fix", review_path=latest_review)
        states_before = [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))]
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((3, 3, 0, True), (status["limit"], status["used_passes"],
                                           status["remaining_passes"], status["exhausted"]))
        self.assertEqual(["api-1"], status["open_finding_ids"])
        self.assertEqual([finding], status["open_findings"])
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("blocked", "record-capped", "budget-exhausted"),
                         (decision["status"], decision["action"], decision["blocker"]["code"]))
        Path(self.scope).write_text(json.dumps(["different.txt"]))
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertIsNone(decision["action"])
        self.assertIn("Stale scope_path", decision["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["source.txt"]))
        self.assertEqual({"Critical": 0, "Warning": 1, "Suggestion": 0}, status["findings_by_severity"])
        self.assertTrue(status["source_matches_state"])
        with self.assertRaisesRegex(ValueError, "Review-fix budget exhausted"):
            self.move("edited-unverified", action="review-fix")
        self.assertEqual(states_before,
                         [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))])
        self.move("capped", reason="review-fix budget exhausted")
        capped = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(("capped", ["api-1"]),
                         (capped["latest_status"], capped["open_finding_ids"]))
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("blocked", "request-budget-decision"), (decision["status"], decision["action"]))
        from datetime import datetime, timezone
        previous = workflow.history(self.run / "api")[-1]
        decision = self.artifact(workflow="fix", approved_by="user", approval_question="Accept findings?",
                                 user_authorization="Accept", approved_at=datetime.now(timezone.utc).isoformat(),
                                 contract_sha256=workflow.sha(self.contract), previous_state_path=str(previous[1]),
                                 previous_state_sha256=workflow.sha(previous[1]), review_path=latest_review,
                                 review_sha256=workflow.sha(latest_review), review_round=4,
                                 finding_ids=["api-1"], source_fingerprint=previous[2]["source_fingerprint"])
        invalid = self.save("invalid-acceptance.json", {**decision, "finding_ids": []})
        with self.assertRaisesRegex(ValueError, "finding scope"):
            self.move("reviewed-with-findings", review_acceptance_path=invalid)
        for index, changes in enumerate(({"approved_by": "reviewer"}, {"previous_state_sha256": "bad"},
                                         {"review_sha256": "bad"}, {"repo": "other"})):
            invalid = self.save(f"invalid-acceptance-{index}.json", {**decision, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.move("reviewed-with-findings", review_acceptance_path=invalid)
        accepted = self.save("acceptance.json", decision)
        original_source = self.source.read_text()
        self.source.write_text("unapproved change")
        with self.assertRaisesRegex(ValueError, "source changed"):
            self.move("reviewed-with-findings", review_acceptance_path=accepted)
        self.source.write_text(original_source)
        result = self.move("reviewed-with-findings", review_acceptance_path=accepted)
        self.assertEqual(accepted, result["review_acceptance_path"])
        self.assertEqual(4, result["latest_review_round"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        failed_gate = self.evidence("gate.tests", status="failed")
        with self.assertRaisesRegex(ValueError, "did not pass"):
            self.move("gates-passed", gate_evidence_paths=[failed_gate])
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        failed_assessment = self.save("failed-assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "partial", "verification": "unverified",
                       "reason": "original scenario remains unverified", "evidence_paths": []}]))
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path=failed_assessment)
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        assessment = self.save("accepted-assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        recorded = state.load(self.run / "completion.json")["repos"]["api"]["open_findings"]
        self.assertEqual(["api-1"], [item["id"] for item in recorded])
        self.assertEqual(accepted, recorded[0]["review_acceptance_path"])

    def test_review_fix_grant_binds_unchanged_source_and_precedes_repair(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous = workflow.history(self.run / "api")[-1][1]
        grant_path = self.run / "budget-grants/review-fix.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=2,
            purpose="review-fix", reason="Resolve remaining finding", approved_by="user",
            user_authorization="Grant two additional review-fix passes", approval_question="Grant +2 or stop?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=workflow.history(self.run / "api")[-1][2]["latest_review_round"],
            finding_ids=["api-1"], criterion_ids=[])))
        self.source.write_text("unauthorized edit before grant\n")
        self.assertFalse(workflow.review_budget_status(self.contract, "api")["source_matches_state"])
        with self.assertRaisesRegex(ValueError, "Grant cannot accompany source edits"):
            self.move("needs-fix", budget_grant_path=str(grant_path))
        self.source.write_text("plan-gap-2\n")
        approved = self.move("needs-fix", budget_grant_path=str(grant_path))
        self.assertTrue(approved["budget_grant_applied"])
        self.assertEqual((3, 5), (approved["review_fix_count"], approved["review_fix_limit"]))
        self.assertEqual("needs-fix", approved["status"])
        self.source.write_text("approved review repair\n")
        proof_path = self.evidence("fix.ac-1", kind="static")
        proof_record = state.load(proof_path)
        proof_record["claims"] = [{"id": "api-1", "assertion": "finding is resolved"}]
        Path(proof_path).write_text(json.dumps(proof_record))
        applied_path = self.save("review-fix-applied.json", self.artifact(
            round=approved["latest_review_round"], applied=[{"id": "api-1", "verified": "output checked",
            "verification_kind": "static", "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        repaired = self.move("edited-unverified", action="review-fix", applied_path=applied_path)
        self.assertEqual((4, 5), (repaired["review_fix_count"], repaired["review_fix_limit"]))

    def test_budget_grant_carries_validated_usage_from_prior_runs(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous = workflow.history(self.run / "api")[-1][1]
        prior_sources = []
        original = self.run, self.scope, self.initial, self.base, self.c, self.contract, self.counter
        original_source = self.source.read_text()
        for run_id, used in (("older-run", 1), ("other-run", 2)):
            self.new_budget_run(run_id)
            self.ready()
            self.implement()
            self.record_gate_fix()
            for number in range(used):
                self.move("reviewed", review_path=self.review())
                self.source.write_text(f"repair acceptance gap {number}")
                self.move("edited-unverified", action="plan-gap")
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            audited = workflow.validate_history(self.contract, "api")
            prior_sources.append({"run_id": run_id, "contract_path": self.contract,
                                  "contract_sha256": workflow.sha(self.contract), "state_path": audited["state_path"],
                                  "state_sha256": audited["state_sha256"], "used_passes": used, "effective_limit": 3})
        self.run, self.scope, self.initial, self.base, self.c, self.contract, self.counter = original
        self.source.write_text(original_source)
        grant_path = self.run / "budget-grants" / "carryover.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="Carry historical review usage forward",
            approved_by="user", user_authorization="Grant one additional pass",
            approval_question="Grant one pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=str(previous), previous_state_sha256=workflow.sha(previous),
            review_path=review_path, review_sha256=workflow.sha(review_path), review_round=1,
            finding_ids=["api-1"], criterion_ids=[], historical_used_passes=3,
            historical_budget_sources=prior_sources)))
        approved = self.move("needs-fix", budget_grant_path=str(grant_path))
        self.assertEqual((0, 1), (approved["review_fix_count"], approved["review_fix_limit"]))
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((1, 3, 1, True), (status["limit"], status["historical_used_passes"],
                                           status["remaining_passes"], status["source_matches_state"]))
        self.assertEqual(3, workflow.review_budget(
            workflow.history(self.run / "api"), self.contract, self.c, "api")[1][0]["historical_used_passes"])
        self.source.write_text("first authorized repair\n")
        proof_path = self.evidence("fix.ac-1", kind="static")
        proof_record = state.load(proof_path)
        proof_record["claims"] = [{"id": "api-1", "assertion": "finding repair checked"}]
        Path(proof_path).write_text(json.dumps(proof_record))
        applied_path = self.save("carryover-applied.json", self.artifact(
            round=1, applied=[{"id": "api-1", "verified": "source inspected",
            "verification_kind": "static", "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied_path)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        next_review = self.review([{**finding, "status": "recurring"}])
        self.move("needs-fix", review_path=next_review)
        next_previous = workflow.history(self.run / "api")[-1][1]
        next_grant = self.run / "budget-grants" / "carryover-second.json"
        next_grant.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="One more bounded repair after carryover is consumed",
            approved_by="user", user_authorization="Grant one further pass",
            approval_question="Grant one further pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=str(next_previous), previous_state_sha256=workflow.sha(next_previous),
            review_path=next_review, review_sha256=workflow.sha(next_review), review_round=2,
            finding_ids=["api-1"], criterion_ids=[], historical_used_passes=3,
            historical_budget_sources=prior_sources)))
        second = self.move("needs-fix", budget_grant_path=str(next_grant))
        second_status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(2, second_status["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual((1, 2), (second["review_fix_count"], second["review_fix_limit"]))
        self.assertEqual((2, 1, 4), (second_status["limit"], second_status["remaining_passes"],
                                   second_status["cumulative_used_passes"]))

    def test_historical_budget_source_rejects_changed_state_hash(self):
        hist = self.run / "historical" / "run-a"
        hist.mkdir(parents=True)
        contract_path = hist / "contract.json"
        contract_path.write_text(json.dumps({"workflow": "fix", "run_id": "run-a", "repos": ["api"]}))
        state_path = hist / "api" / "state-1.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text("{}")
        source = {"run_id": "run-a", "contract_path": str(contract_path),
                  "contract_sha256": workflow.sha(contract_path), "state_path": str(state_path),
                  "state_sha256": workflow.sha(state_path), "used_passes": 1, "effective_limit": 3}
        state_path.write_text("{\"changed\":true}")
        with patch.object(workflow, "validate_history", return_value={
                "run_id": "run-a", "state_path": str(state_path), "review_fix_count": 1,
                "review_fix_limit": 3}):
            with self.assertRaisesRegex(ValueError, "Historical budget state hash/path mismatch"):
                workflow.historical_budget_sources([source], "api", "fix", self.contract)

    def test_plan_gap_repair_uses_user_extended_repo_budget(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        for number in range(1, 4):
            self.source.write_text(f"plan-gap-{number}\n")
            event = self.move("edited-unverified", action="plan-gap")
            self.assertEqual(number, event["review_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            self.move("reviewed", review_path=self.review())
        self.move("capped", reason="standard review-fix budget exhausted")
        previous = workflow.history(self.run / "api")[-1][1]
        review_path = workflow.history(self.run / "api")[-1][2]["review_path"]
        grant_path = self.run / "budget-grants" / "plan-gap.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="plan-gap", reason="Close remaining acceptance gap", approved_by="user",
            user_authorization="Grant one additional pass", approval_question="Grant +1 or stop?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=4, finding_ids=[],
            criterion_ids=["fix.ac-1"])))
        approved = self.move("reviewed", budget_grant_path=str(grant_path))
        self.assertEqual(4, approved["review_fix_limit"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        original_grant = grant_path.read_bytes()
        grant_path.write_text(original_grant.decode() + " ")
        with self.assertRaisesRegex(ValueError, "grant seal mismatch"):
            workflow.review_budget(workflow.history(self.run / "api"), self.contract, self.c, "api")
        grant_path.write_bytes(original_grant)
        self.source.write_text("plan-gap-4\n")
        fourth = self.move("edited-unverified", action="plan-gap")
        self.assertEqual(4, fourth["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        previous = workflow.history(self.run / "api")[-1][1]
        review_path = workflow.history(self.run / "api")[-1][2]["review_path"]
        second_grant = self.run / "budget-grants" / "plan-gap-second.json"
        second_grant.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="plan-gap", reason="One more independently reviewed acceptance repair", approved_by="user",
            user_authorization="Grant one additional pass again", approval_question="Grant another +1?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=5, finding_ids=[],
            criterion_ids=["fix.ac-1"])))
        approved_again = self.move("reviewed", budget_grant_path=str(second_grant))
        self.assertEqual(5, approved_again["review_fix_limit"])
        with self.assertRaisesRegex(ValueError, "bound to another state"):
            self.move("reviewed", budget_grant_path=str(grant_path))
        self.source.write_text("plan-gap-5\n")
        fifth = self.move("edited-unverified", action="plan-gap")
        self.assertEqual(5, fifth["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        accepted_source = self.source.read_text()
        self.source.write_text("plan-gap-6\n")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="plan-gap")
        self.source.write_text(accepted_source)
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("grant-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "the acceptance assertion passed", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        budget = state.load(self.run / "completion.json")["repos"]["api"]["review_budget"]
        self.assertEqual((5, 5, 2, 2), (budget["effective_limit"], budget["used_passes"],
                                       budget["granted_additional_passes"], budget["extra_passes_used"]))
        self.assertEqual(["Close remaining acceptance gap",
                          "One more independently reviewed acceptance repair"],
                         [grant["reason"] for grant in budget["grants"]])

    def test_gate_fix_budget_never_resets_after_review(self):
        self.ready()
        self.implement()
        for number in (1, 2):
            self.move("reviewed", review_path=self.review())
            failed = self.evidence("gate.tests", status="failed")
            self.source.write_text(f"gate fix {number}")
            event = self.move("edited-unverified", action="gate-fix", gate_failure_path=failed, gate_fix_count=0)
            self.assertEqual(number, event["gate_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        failed = self.evidence("gate.tests", status="failed")
        self.source.write_text("third fix")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)

    def test_gate_fix_successor_accepts_absolute_alias_to_latest_source(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.new_budget_run("successor", predecessor=self.contract)
        item = self.c["budget_continuity"][0]
        alias = self.run / "predecessor-state.json"
        alias.symlink_to(item["source_state_path"])
        item["source_state_path"] = str(alias)
        self.save("contract.json", self.c)
        self.ready()
        self.assert_gate_budget(1, 0)

    def test_gate_fix_legacy_grant_covers_discovered_predecessor(self):
        self.ready()
        self.new_budget_run("prior", predecessor=self.contract)
        source = self.record_budget_source()
        plans = self.root / "plans" / ".fix-runs"
        self.new_budget_run("continued", run_group=plans)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.apply_historical_plan_gap_grant(source)
        # Discovery gains the predecessor after the grant has already sealed the reference.
        (plans / source["run_id"]).symlink_to(Path(source["contract_path"]).parent, target_is_directory=True)
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(3, status["historical_used_passes"])
        self.assertEqual(1, status["gate_fix_budget"]["historical_used_attempts"])
        self.source.write_text("the already-approved review repair")
        self.assertEqual(1, self.move("edited-unverified", action="plan-gap")["review_fix_count"])

    def test_gate_fix_successor_budget_spans_three_generations(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.new_budget_run("successor", predecessor=self.contract)
        with self.assertRaisesRegex(ValueError, "overrides certified lifecycle fields"):
            self.move("initialized", gate_fix_budget={"remaining_attempts": 2})
        self.ready()
        self.implement()
        self.assert_gate_budget(1, 0)
        self.assertEqual(1, self.record_gate_fix()["gate_fix_count"])
        self.assert_gate_budget(1, 1)
        self.assert_gate_fix_exhausted()
        self.new_budget_run("next-successor", predecessor=self.contract)
        self.ready()
        self.implement()
        self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()
        for command in ("validate-history", "review-budget", "digest"):
            with self.subTest(command=command):
                result = subprocess.run(
                    ["python3", "-I", "-B", str(SCRIPT), command, "--contract", self.contract, "--repo", "api"],
                    check=True, capture_output=True, text=True)
                payload = result.stdout.removesuffix(f"OK: {command}\n")
                self.assertEqual(2, json.loads(payload)["gate_fix_budget"]["historical_used_attempts"])

    def test_gate_fix_exhausted_legacy_predecessor_and_certificate(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.record_gate_fix()
        self.move("reviewed", review_path=self.review())
        self.verify_budget_run()
        predecessor = self.contract
        legacy = workflow.history(self.run / "api")
        state_paths = {str(path) for _, path, _ in legacy}
        for _, path, event in legacy:
            event.pop("gate_fix_budget")
            event.pop("gate_fix_sources_sha256")
            event["artifact_hashes"] = {k: v for k, v in event["artifact_hashes"].items() if k not in state_paths}
            path.write_text(json.dumps(event))
        legacy_head = str(legacy[-1][1])
        legacy_certificate = self.save("completion.json", {
            "schema_version": 2, "run_id": self.run.name, "workflow": "fix", "status": "completed",
            "repos": {"api": {"state_path": legacy_head, "review_budget": {"used_passes": 0}}},
            "artifact_hashes": workflow.seal_files([predecessor, legacy_head])})
        immutable_paths = [path for _, path, _ in legacy] + [Path(legacy_certificate), Path(predecessor)]
        immutable = {path: path.read_bytes() for path in immutable_paths}
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["telemetry_policy"] = {"repair_phase_required": False, "run_local_seals": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        expected = self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()
        self.verify_budget_run()
        previous_verified = workflow.validate_history(self.contract, "api")
        self.move("verified")
        certificate = self.run / "completion.json"
        old_path = legacy[1][1]
        old_path.write_bytes(immutable[old_path] + b" ")
        with self.assertRaisesRegex(ValueError, "history SHA-256 mismatch"):
            workflow.complete(self.contract, certificate)
        self.assertFalse(certificate.exists())
        old_path.unlink()
        with self.assertRaisesRegex(ValueError, "Broken lifecycle event sequence"):
            workflow.validate_history(self.contract, "api")
        old_path.write_bytes(immutable[old_path])
        workflow.complete(self.contract, certificate)
        record = state.load(certificate)
        self.assertEqual(expected, record["repos"]["api"]["gate_fix_budget"])
        audit = workflow.validate_history(self.contract, "api")
        self.assertEqual(audit["history_sha256"], record["repos"]["api"]["gate_fix_history_sha256"])
        self.assertEqual(immutable, {path: path.read_bytes() for path in immutable})
        stale = copy.deepcopy(record)
        stale["repos"]["api"].update(state_path=previous_verified["state_path"],
                                     gate_fix_history_sha256=previous_verified["history_sha256"])
        certificate.write_text(json.dumps(stale))
        with self.assertRaisesRegex(ValueError, "latest sealed repository state"):
            workflow.validate_history(self.contract, "api")
        record["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"] = 0
        certificate.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "certificate gate-fix budget/history mismatch"):
            workflow.validate_history(self.contract, "api")
        del record["repos"]["api"]
        certificate.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "missing a contract repository"):
            workflow.validate_history(self.contract, "api")

    def test_gate_fix_successor_requires_exact_latest_source(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        origin = self.contract
        self.new_budget_run("successor", predecessor=origin)
        item = self.c["budget_continuity"][0]
        original = copy.deepcopy(item)
        item.pop("source_history_sha256")
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "requires source history SHA-256"):
            self.move("initialized")
        item.update(original)
        item["source_contract_path"] = self.contract
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "cycle/current run"):
            self.move("initialized")
        item.update(original)
        path = workflow.history(Path(origin).parent / "api")[-2][1]
        item.update(source_state_path=str(path), source_state_sha256=workflow.sha(path))
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Continuity state seal mismatch"):
            self.move("initialized")
        item.update(original)
        item["source_history_sha256"] = "a" * 64
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "history SHA-256 mismatch"):
            self.move("initialized")
        item.update(original)
        self.c["budget_continuity"].append(copy.deepcopy(item))
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Duplicate budget continuity scope"):
            self.move("initialized")
        self.c["budget_continuity"].pop()
        successor = self.save("contract.json", self.c)
        self.new_budget_run("unrelated")
        self.c["budget_work_items"] = {"api": "other-work"}
        self.save("contract.json", self.c)
        self.ready()
        audit = workflow.validate_history(self.contract, "api")
        item.update(source_contract_path=self.contract, source_contract_sha256=workflow.sha(self.contract),
                    source_state_path=audit["state_path"], source_state_sha256=audit["state_sha256"],
                    source_history_sha256=audit["history_sha256"])
        draft = state.load(successor)
        draft["budget_continuity"] = [item]
        Path(successor).write_text(json.dumps(draft))
        with self.assertRaisesRegex(ValueError, "source work item mismatch"):
            workflow.contract(successor)

    def test_gate_fix_recovery_counts_independent_runs_and_passes_budget_forward(self):
        sources = []
        for name in ("run-1", "independent"):
            if name != self.run.name:
                self.new_budget_run(name)
            self.ready()
            self.implement()
            self.record_gate_fix()
            audited = workflow.validate_history(self.contract, "api")
            sources.append({"run_id": name, "contract_path": self.contract,
                            "contract_sha256": workflow.sha(self.contract), "state_path": audited["state_path"],
                            "state_sha256": audited["state_sha256"], "history_sha256": audited["history_sha256"],
                            "used_passes": 0})
        self.new_budget_run("recovery")
        decision = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                    "user_authorization": "Reconcile both histories and approve one additional review pass",
                    "approval_question": "Reconcile and approve a review pass?", "reason": "Reconcile histories",
                    "approved_at": "2026-01-01T00:00:00Z", "additional_passes": 1,
                    "used_passes": 0, "effective_limit": 4, "recovery_sources": sources}
        decision_path = self.save("recovery.json", decision)
        item = {**decision, "decision_path": decision_path, "decision_sha256": workflow.sha(decision_path)}
        self.c["budget_continuity"] = [item]
        self.c["successor_scopes"] = [{"repo": "api", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        sources[1]["history_sha256"] = "b" * 64
        self.save("recovery.json", decision)
        item["decision_sha256"] = workflow.sha(decision_path)
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "source history SHA-256 mismatch"):
            self.move("initialized")
        sources[1]["history_sha256"] = audited["history_sha256"]
        self.save("recovery.json", decision)
        item["decision_sha256"] = workflow.sha(decision_path)
        self.save("contract.json", self.c)
        self.ready()
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(4, status["limit"])
        self.assertEqual(2, status["gate_fix_budget"]["historical_used_attempts"])
        self.new_budget_run("after-recovery", predecessor=self.contract)
        self.ready()
        self.implement()
        self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()

    def test_gate_fix_over_budget_legacy_run_cannot_repair_after_upgrade(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        predecessor = self.contract
        self.new_budget_run("legacy-successor")
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.record_gate_fix()

        # Build the format produced before gate-fix continuity existed, including its old local count.
        legacy_events = workflow.history(self.run / "api")
        self.c["budget_continuity"] = []
        self.c["successor_scopes"] = [{"repo": "api", "work_item": "work-1"}]
        audit = workflow.validate_history(predecessor, "api")
        decision = self.save("decision.txt", {"approved": "Continue approved work"})
        self.c["budget_continuity"].append({
            "repo": "api", "work_item": "work-1", "approved_by": "user",
            "user_authorization": "Continue approved work", "reason": "Continue work",
            "approved_at": "2026-01-01T00:00:00Z", "decision_path": decision,
            "decision_sha256": workflow.sha(decision), "source_contract_path": predecessor,
            "source_contract_sha256": workflow.sha(predecessor), "source_state_path": audit["state_path"],
            "source_state_sha256": audit["state_sha256"], "used_passes": 0, "effective_limit": 3})
        self.save("contract.json", self.c)
        state_paths = {str(path) for _, path, _ in legacy_events}
        for _, path, event in legacy_events:
            event.pop("gate_fix_budget")
            event.pop("gate_fix_sources_sha256")
            event["artifact_hashes"] = {k: v for k, v in event["artifact_hashes"].items() if k not in state_paths}
            event["artifact_hashes"][self.contract] = workflow.sha(self.contract)
            path.write_text(json.dumps(event))
        immutable = {path: path.read_bytes() for _, path, _ in legacy_events}
        self.assert_gate_budget(1, 2)
        self.assert_gate_fix_exhausted()
        self.assertEqual(immutable, {path: path.read_bytes() for path in immutable})
        self.assert_gate_budget(1, 2)

    def test_plan_gap_budget_and_cap_cannot_reset(self):
        self.ready()
        self.implement()
        for number in (1, 2, 3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"gap {number}")
            event = self.move("edited-unverified", action="plan-gap", review_fix_count=0)
            self.assertEqual(number, event["review_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="plan-gap")
        self.move("capped", reason="repair budget exhausted")
        with self.assertRaises(ValueError):
            self.move("ready", review_fix_count=0)

    def test_large_store_snapshot_streams_and_preserves_legacy_local_copy(self):
        path = self.external_delivery()
        size = 64 * 1024 * 1024
        with path.open("wb") as handle:
            handle.truncate(size)
        small = self.root / "small.txt"
        small.write_text("local")
        self.c["deliverables"]["api"].append({"id": "small", "path": str(small), "criterion_ids": ["fix.ac-1"]})
        self.save("contract.json", self.c)
        out = self.run / "streamed"
        tracemalloc.start()
        try:
            manifest = workflow.snapshot_deliverables(self.contract, "api", str(out))
            value = workflow.contract(self.contract)
            workflow.validate_deliverables(value, "api", manifest)
            self.assertLess(tracemalloc.get_traced_memory()[1], 8 * 1024 * 1024)
        finally:
            tracemalloc.stop()
        external, local = state.load(manifest)["deliverables"]
        self.assertEqual((size, workflow.sha(path)), (external["size"], external["sha256"]))
        self.assertNotIn("snapshot", external)
        self.assertEqual(b"local", Path(local["snapshot"]).read_bytes())
        self.assertEqual({"manifest.json", "1.snapshot"}, {file.name for file in out.iterdir()})
        self.assertLess(Path(manifest).stat().st_size, 2048)

    def test_store_rejects_replacement_disappearance_and_root_change(self):
        path = self.external_delivery()
        path.write_bytes(b"same bytes")
        result = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        value = workflow.contract(self.contract)
        swap = path.with_suffix(".new")
        swap.write_bytes(path.read_bytes())
        swap.replace(path)
        with self.assertRaisesRegex(ValueError, "differs"):
            workflow.validate_deliverables(value, "api", result)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Cannot open STORE file"):
            workflow.validate_deliverables(value, "api", result)
        path.parent.rename(path.parent.with_name("old-store"))
        path.parent.mkdir()
        path.write_bytes(b"same bytes")
        with self.assertRaisesRegex(ValueError, "root identity changed"):
            workflow.validate_deliverables(value, "api", result)

    def test_phase_binding_recovery_records_fresh_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        before = self.capture("recovery-before.json")
        capsule = self.save("recovery-before-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=before))
        phase = self.repair_pair("arbitrary-repair", action="review-fix", end_changes={"agent_id": "fresh-author"})
        self.source.write_text("fixed by fresh author\n")
        self.move("blocked", reason="missing capsule telemetry binding")
        blocked_path, blocked = workflow.history(self.run / "api")[-1][1:]
        after = self.capture("recovery-after.json")
        result_capsule = self.save("recovery-after-capsule.json", self.artifact(written_by="fresh-author",
                                   source_fingerprint=blocked["source_fingerprint"], manifest_path=after))
        recovery = self.save("recovery.json", self.artifact(kind="ship-phase-binding-recovery-v1",
            reason="fresh-author handoff capsule_path was omitted from immutable phase events",
            user_authorization="User approved recovery", blocked_state_path=str(blocked_path),
            blocked_state_sha256=workflow.sha(blocked_path), preceding_state_path=str(previous_path),
            preceding_state_sha256=workflow.sha(previous_path), phase_id=phase, capsule_path=capsule,
            new_author_agent_id="fresh-author", result_capsule_path=result_capsule))
        for field, value, message in (("user_authorization", "", "Invalid phase-binding recovery"),
                                      ("phase_id", "../foreign", "recorded repair phase"),
                                      ("blocked_state_sha256", "bad", "state binding mismatch")):
            altered = dict(state.load(recovery), **{field: value})
            bad = self.save(f"recovery-bad-{field}.json", altered)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                workflow.phase_binding_recovery(self.contract, workflow.contract(self.contract), "api",
                                                {"phase_binding_recovery_path": bad},
                                                workflow.history(self.run / "api"), state.checked_manifest(after))
        proof_path = self.evidence("fix.ac-1")
        proof = state.load(proof_path)
        proof["claims"] = [{"id": "api-1", "assertion": "correct output"}]
        self.save(str(Path(proof_path).relative_to(self.run)), proof)
        applied = self.save("recovery-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        event = self.move("edited-unverified", action="review-fix", repair_phase_id=phase,
                          phase_binding_recovery_path=recovery, applied_path=applied,
                          capsule_handoff={"capsule_path": capsule, "new_agent_id": "fresh-author"})
        self.assertEqual("fresh-author", event["current_author_agent_id"])
        self.assertEqual(1, event["review_fix_count"])

    def test_policy_types_and_legacy_absence(self):
        self.assertNotIn("telemetry_policy", workflow.contract(self.contract))
        for policy in (None, [], {}, {"repair_phase_required": 1}, {"repair_phase_required": "true"}):
            self.c["telemetry_policy"] = policy
            self.save("contract.json", self.c)
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "telemetry_policy"):
                workflow.contract(self.contract)
        self.c["telemetry_policy"] = {"repair_phase_required": False}
        self.save("contract.json", self.c)
        workflow.contract(self.contract)

    def test_legacy_policy_absent_block_unblock_keeps_existing_behavior(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.source.write_text("legacy repair")
        self.move("blocked", reason="legacy interrupted edit")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))


if __name__ == "__main__":
    unittest.main()

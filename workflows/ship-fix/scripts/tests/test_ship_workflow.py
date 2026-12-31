"""Executable v2 lifecycle fixtures, without agents, Docker or product repositories."""

import copy
from datetime import datetime, timedelta, timezone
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

class WorkflowLifecycleTests(LifecycleFixture, unittest.TestCase):
    def test_usage_publication_can_finish_during_guarded_directory_listing(self):
        temporary = self.run / (".usage-" + "a" * 32 + ".tmp")
        temporary.write_text("pending")
        original_stat = os.stat
        def finish_publication(path, *args, **kwargs):
            if path == temporary.name and kwargs.get("dir_fd") is not None:
                temporary.unlink()
            return original_stat(path, *args, **kwargs)
        with patch.object(os, "stat", side_effect=finish_publication):
            names = workflow.guarded_names(self.run, None)
        self.assertNotIn(temporary.name, names)

    def test_historical_prerequisite_metadata_remains_evidence_backed(self):
        evidence = self.evidence("legacy.runtime", "static")
        self.c["prerequisites"] = [{"id": "legacy.runtime", "repo": "api", "kind": "static",
                                    "verification": "runtime configuration is safe",
                                    "evidence_paths": [evidence], "autonomous_check": True}]
        self.save("contract.json", self.c)
        value = workflow.contract(self.contract)
        prerequisite = value["prerequisites"][0]
        self.assertFalse(workflow.contract_rules.is_autonomous_prerequisite(prerequisite))
        declared_checks = workflow._load_internal("autonomous_static_checks").declared_checks
        self.assertNotIn("legacy.runtime", {item["id"] for item in declared_checks(value, "api", "preflight")})

    def test_completion_rejects_slice_directory_swapped_after_enumeration(self):
        self.ready()
        self.implement()
        self.verify()
        outside = self.root / "external-slice"
        outside.mkdir()
        (outside / "state-1.json").write_text('{}')
        directory = self.run / "api/slices/foreign"
        directory.mkdir(parents=True)
        guarded_history = workflow.guarded_history
        swapped = False

        def swap_before_read(path, value, *, pinned=False):
            nonlocal swapped
            if Path(path).name == "foreign":
                directory.rename(directory.with_name("moved"))
                directory.symlink_to(outside, target_is_directory=True)
                swapped = True
            return guarded_history(path, value, pinned=pinned)

        with patch.object(workflow, "guarded_history", side_effect=swap_before_read):
            with self.assertRaises((ValueError, OSError)):
                workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertTrue(swapped)
        self.assertFalse((self.run / "completion.json").exists())

    def test_requirement_amendment_rejects_excluded_file_swapped_after_validation(self):
        protected = self.run / "private"
        protected.mkdir()
        secret = protected / "amendment.json"
        secret.write_text('{}')
        amendment = self.run / "amendment.json"
        amendment.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        absolute_file = workflow.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == amendment:
                amendment.unlink()
                amendment.symlink_to(secret)
            return result

        with patch.object(workflow, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.requirement_amendment(value, self.contract, str(amendment), str(self.run / "state.json"))

    def test_failed_setup_can_be_replaced_without_rewriting_telemetry(self):
        plans = self.root / "plans/.fix-runs"
        old_run, new_run = plans / "bad", plans / "good"
        old_run.mkdir(parents=True)
        (new_run / "inputs").mkdir(parents=True)
        old = {**self.c, "run_id": "bad", "budget_work_items": {"api": "work-1"}, "criteria": [],
               "read_excludes": {"api": ["private"]}}
        new = {**self.c, "run_id": "good", "budget_work_items": {"api": "work-1"},
               "read_excludes": {"api": ["private"]}}
        for run in (old_run, new_run):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        old_contract = old_run / "contract.json"
        old_contract.write_text(json.dumps(old))
        with self.assertRaises(ValueError):
            state.validate_run(str(old_contract), "first", workflow)
        originals = {p: p.read_bytes() for p in old_run.rglob("*") if p.is_file()}
        draft = new_run / "inputs/replacement-contract.json"
        draft.write_text(json.dumps(new))
        with self.assertRaisesRegex(ValueError, "Bootstrap read policy omits"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct invalid criteria", bootstrap_policy=())
        workflow.replace_setup(str(old_contract), str(draft), "Correct invalid criteria",
                               bootstrap_policy=((str(self.repo), ("private",)),))
        state.validate_run(str(new_run / "contract.json"), "new", workflow)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

    def test_failed_setup_preserves_malformed_declared_slice_schedule(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        for run in (old, new):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        schedule = old / "slices-approved.json"
        schedule.write_text("{")
        base = {**self.c, "budget_work_items": {"api": "work-1"}}
        old_contract = old / "contract.json"
        old_contract.write_text(json.dumps({**base, "run_id": "old", "slice_schedules": {
            "api": {"path": str(schedule), "sha256": workflow.sha(schedule)}}}))
        with self.assertRaises(json.JSONDecodeError):
            state.validate_run(str(old_contract), "first", workflow)
        draft = new / "inputs/replacement-contract.json"
        draft.write_text(json.dumps({**base, "run_id": "new"}))
        workflow.replace_setup(str(old_contract), str(draft), "Correct slice schedule", bootstrap_policy=())
        self.assertEqual(b"{", schedule.read_bytes())
        workflow.contract(new / "contract.json")

    def test_replace_setup_after_failed_and_blocked_gate_repairs(self):
        self.replacement_after_gate_repairs()

    def test_replace_setup_refuses_second_unrecorded_successful_repair(self):
        self.replacement_after_gate_repairs(extra_success=True)

    def test_setup_validation_records_failure_then_pass_without_rewriting(self):
        self.save('run.json', {'schema_version': 2, 'run_id': 'run-1', 'workflow': 'fix', 'repos': ['api']})
        broken = copy.deepcopy(self.c)
        broken['criteria'] = []
        self.save('contract.json', broken)
        with self.assertRaisesRegex(ValueError, 'criteria cannot be empty'):
            state.validate_run(self.contract, 'one', workflow)
        start = self.run / 'telemetry/setup-one-start.json'
        end = self.run / 'telemetry/setup-one-end.json'
        first = start.read_bytes(), end.read_bytes()
        self.assertEqual('failed', state.load(end)['status'])
        self.assertEqual(workflow.sha(start), state.load(end)['start_sha256'])
        self.save('contract.json', self.c)
        with self.assertRaises((FileExistsError, ValueError)):
            state.validate_run(self.contract, 'one', workflow)
        self.assertEqual(first, (start.read_bytes(), end.read_bytes()))
        self.assertEqual('passed', state.validate_run(self.contract, 'two', workflow)['status'])

    def test_inherited_exclusions_project_from_alternate_repository_spelling(self):
        alias = self.repo.with_name(self.repo.name.upper())
        if not alias.is_dir():
            self.skipTest("filesystem distinguishes case")
        private = self.repo / "private"
        private.mkdir()
        protected_spellings = {private, private.resolve()}
        value = workflow.with_read_policy(self.c, ((str(alias), ("private",)),))
        listdir = os.listdir

        def guarded(directory):
            self.assertNotIn(Path(directory), protected_spellings, "listed excluded repository directory")
            return listdir(directory)

        with patch.object(os, "listdir", guarded):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.source_names(value, "api").files({"private/child": state.MISSING})

    def test_validate_contract_rejects_foreign_slice_schedule(self):
        schedule = self.save("foreign-schedule.json", {"schema_version": 2, "run_id": "another-run", "repo": "api"})
        self.c["slice_schedules"] = {"api": {"path": schedule, "sha256": workflow.sha(schedule)}}
        self.save("contract.json", self.c)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-contract", "--contract", self.contract],
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("not bound to this run/repo", result.stderr)

    def test_deferred_cross_repo_contract_rejects_wrong_owner_and_missing_local_criterion(self):
        other = self.root / "other"
        other.mkdir()
        self.c["repos"].append("web")
        self.c["repo_paths"]["web"] = str(other)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            self.c[group]["web"] = copy.deepcopy(self.c[group]["api"])
        self.c["required_passes"]["web"] = ["logic"]
        template = copy.deepcopy(self.c["criteria"][0])
        template.update(id="cross", repos=["api", "web"], assessment_repo="api")
        self.c["criteria"].append(template)
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "last participating repo"):
            workflow.contract(self.contract)
        template["assessment_repo"] = "web"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "local criterion for web"):
            workflow.contract(self.contract)
        local = copy.deepcopy(template)
        local.update(id="web.local", repos=["web"])
        del local["assessment_repo"]
        self.c["criteria"].append(local)
        self.save("contract.json", self.c)
        workflow.contract(self.contract)

    def test_final_owner_cannot_omit_deferred_criterion_from_assessment(self):
        self.c["repos"].append("web")
        local = copy.deepcopy(self.c["criteria"][0])
        local.update(id="web.local", repos=["web"])
        cross = copy.deepcopy(local)
        cross.update(id="cross", repos=["api", "web"], assessment_repo="web")
        self.c["criteria"].extend([local, cross])
        assessment = self.save("incomplete-assessment.json", self.artifact(
            repo="web", producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "web.local"}]))
        with self.assertRaisesRegex(ValueError, "Missing acceptance assessment"):
            workflow.assessment(self.c, "web", assessment, state.checked_manifest(self.initial))

    def test_transition_rejects_caller_supplied_fix_amendment_registration(self):
        self.ready()
        for field in ("fix_requirement_amendment_path", "fix_requirement_amendment_sha256",
                      "fix_requirement_amendment_applied"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "certified lifecycle fields"):
                self.move("implemented", **{field: "forged"})


    def test_fresh_projects_nested_repo_exclusions_before_git_lists_tracked_files(self):
        nested = self.repo / "nested"
        protected = nested / "private"
        protected.mkdir(parents=True)
        (protected / "tracked.txt").write_text("fixture")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        recorded = state.capture(self.repo, [], read_excludes=["nested/private"])
        source = self.save("nested-excluded-manifest.json", recorded)
        value = {**self.c, "repo_paths": {**self.c["repo_paths"], "nested": str(nested)},
                 "read_excludes": {"nested": ["private"]}}
        run = subprocess.run

        def observe(args, **kwargs):
            result = run(args, **kwargs)
            if "ls-files" in args:
                self.assertNotIn(b"nested/private/tracked.txt", result.stdout)
            return result

        with patch.object(subprocess, "run", side_effect=observe):
            self.assertEqual(recorded, workflow.fresh(value, "api", source, []))

    def test_fresh_applies_sibling_policy_to_git_pointers_and_scope_files(self):
        sibling = self.root / "sibling"
        private = sibling / "private"
        private.mkdir(parents=True)
        (private / "scope.json").write_text("[]")
        scope = self.run / "scope-alias.json"
        scope.symlink_to(private / "scope.json")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        original = self.save("sibling-manifest.json", state.capture(self.repo, []))
        value = {**self.c, "repo_paths": {**self.c["repo_paths"], "sibling": str(sibling)},
                 "read_excludes": {"sibling": ["private"]}}
        self.assertEqual(state.checked_manifest(original), workflow.fresh(value, "api", original, []))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.scope_input(scope, value)
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(private / "index")}), \
                patch.object(subprocess, "run", side_effect=AssertionError("Git ran with a forbidden index")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.fresh(value, "api", original, [])

    def test_full_lifecycle_and_cli_completion(self):
        self.ready()
        self.implement()
        self.verify()
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "complete", "--contract", self.contract,
                                 "--out", str(self.run / "completion.json")], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        certificate = state.load(self.run / "completion.json")
        self.assertEqual("completed", certificate["status"])
        self.assertEqual({"standard_limit": 3, "granted_additional_passes": 0, "effective_limit": 3,
                          "used_passes": 0, "extra_passes_used": 0, "grants": []},
                         certificate["repos"]["api"]["review_budget"])
        history_before = [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))]
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(history_before,
                         [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))])
        with self.assertRaises(FileExistsError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_preflight_blocker_prevents_implementation(self):
        self.move("initialized")
        pre = self.save("preflight.json", self.artifact(status="blocked", reason="isolated DB unavailable"))
        self.move("preflight-blocked", preflight_path=pre, reason="isolated DB unavailable")
        self.assertEqual("before\n", self.source.read_text())
        with self.assertRaises((ValueError, TypeError)):
            self.move("implemented", matrix_path="missing")
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_clean_review_does_not_prove_original_scenario(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        a = self.save("bad-assessment.json", self.artifact(producer="orchestrator", requirements_match=True, criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "met", "verification": "failed", "reason": "null still wrong",
            "evidence_paths": [self.evidence("fix.ac-1", status="failed")]}]))
        with self.assertRaisesRegex(ValueError, "not met and verified"):
            self.move("verified", assessment_path=a)

    def test_stale_review_and_post_checker_edit_block_completion(self):
        self.ready()
        self.implement()
        self.verify()
        self.source.write_text("later edit\n")
        with self.assertRaisesRegex(ValueError, "Stale"):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_unregistered_edit_detected(self):
        self.ready()
        # Explicit dependency recorded in initial manifest but not writable scope.
        extra = self.repo / "consumer.txt"
        extra.write_text("outside scope")
        self.save("scope.json", ["source.txt", "consumer.txt"])
        self.source.write_text("after")
        # Initial manifest does not include this dependency; union comparison still catches it.
        self.save("scope.json", ["source.txt"])
        # Non-git captures require explicit dependency scope, use direct fixture manifest.
        old = state.checked_manifest(self.initial)
        current = state.capture(self.repo, ["source.txt", "consumer.txt"])
        p = self.save("extra-source.json", current)
        request = self.save("extra-request.json", {"status": "implemented", "source_manifest": p, "scope_path": self.scope})
        with self.assertRaises(ValueError):
            workflow.transition(self.contract, "api", request, str(self.run / "api/state-3.json"))
        self.assertNotEqual(old, current)

    def test_review_requires_coverage_and_mandatory_passes(self):
        self.ready()
        self.implement()
        for coverage in ({"read": [], "skipped": [], "mandatory_passes": []},
                         {"read": ["source.txt"], "skipped": [], "mandatory_passes": []}):
            p = self.review()
            record = state.load(p)
            record["coverage"] = coverage
            self.save(Path(p).name, record)
            with self.assertRaises(ValueError):
                self.move("reviewed", review_path=p)

    def test_phase_append_only_and_negative_duration(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "implement-1", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        p = self.save("phase-start-request.json", start)
        out = self.run / "telemetry/implement-1-start.json"
        workflow.phase(self.contract, p, str(out))
        with self.assertRaises(FileExistsError):
            workflow.phase(self.contract, p, str(out))
        end = {**start, "event": "phase-end", "status": "passed", "at": "2026-10-11T23:59:59Z"}
        p = self.save("phase-end-request.json", end)
        with self.assertRaisesRegex(ValueError, "Negative"):
            workflow.phase(self.contract, p, str(self.run / "telemetry/implement-1-end.json"))

    def test_phase_end_reason_validated_and_required_by_policy(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "implement-2", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        workflow.phase(self.contract, self.save("s.json", start), str(self.run / "telemetry/implement-2-start.json"))
        end = {**start, "event": "phase-end", "status": "interrupted", "at": "2026-10-12T00:10:00Z"}
        out = str(self.run / "telemetry/implement-2-end.json")
        self.c["telemetry_policy"] = {"repair_phase_required": False, "end_reason_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "needs end_reason"):
            workflow.phase(self.contract, self.save("e.json", end), out)
        with self.assertRaisesRegex(ValueError, "Invalid phase end_reason"):
            workflow.phase(self.contract, self.save("e.json", {**end, "end_reason": "too-long"}), out)
        workflow.phase(self.contract, self.save("e.json", {**end, "end_reason": "unknown"}), out)
        self.assertEqual(state.load(out)["end_reason"], "unknown")

    def test_phase_session_id_autofill_from_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-autofill", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-autofill-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "session-abc", "CODEX_THREAD_ID": "thread-abc"}):
            workflow.phase(self.contract, self.save("sess-autofill.json", start), str(out))
        self.assertEqual("session-abc", state.load(out)["session_id"])

    def test_phase_session_id_falls_back_to_thread_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-fallback", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-fallback-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "", "CODEX_THREAD_ID": "thread-abc"}):
            workflow.phase(self.contract, self.save("sess-fallback.json", start), str(out))
        self.assertEqual("thread-abc", state.load(out)["session_id"])

    def test_phase_session_id_explicit_preserved(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-explicit", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z",
                 "session_id": "explicit-1"}
        out = self.run / "telemetry/sess-explicit-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "env-1", "CODEX_THREAD_ID": "env-1"}):
            workflow.phase(self.contract, self.save("sess-explicit.json", start), str(out))
        self.assertEqual("explicit-1", state.load(out)["session_id"])

    def test_phase_session_id_invalid_rejected(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-invalid", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z",
                 "session_id": "bad id!"}
        with self.assertRaisesRegex(ValueError, "Invalid phase session_id"):
            workflow.phase(self.contract, self.save("sess-invalid.json", start),
                           str(self.run / "telemetry/sess-invalid-start.json"))

    def test_phase_session_id_empty_without_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-none", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-none-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "", "CODEX_THREAD_ID": ""}):
            workflow.phase(self.contract, self.save("sess-none.json", start), str(out))
        self.assertEqual("", state.load(out)["session_id"])

    def test_phase_session_id_invalid_env_empty(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-badenv", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-badenv-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "not valid!", "CODEX_THREAD_ID": ""}):
            workflow.phase(self.contract, self.save("sess-badenv.json", start), str(out))
        self.assertEqual("", state.load(out)["session_id"])

    def test_phase_end_session_id_mismatch_rejected(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-mismatch", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "sess-a", "CODEX_THREAD_ID": "sess-a"}):
            workflow.phase(self.contract, self.save("sess-mismatch.json", start),
                           str(self.run / "telemetry/sess-mismatch-start.json"))
        end = {**start, "event": "phase-end", "status": "passed", "at": "2026-10-12T00:10:00Z",
               "session_id": "sess-b"}
        with self.assertRaisesRegex(ValueError, "mismatch"):
            workflow.phase(self.contract, self.save("sess-mismatch-end.json", end),
                           str(self.run / "telemetry/sess-mismatch-end.json"))

    def test_phase_from_flags_autofills_identity_and_time(self):
        out = self.run / "telemetry/flags-1-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "flags-session", "CODEX_THREAD_ID": ""}):
            workflow.phase_from_flags(self.contract, str(out), phase_id="flags-1",
                                      phase="implement", event="phase-start", repo="api")
        record = state.load(out)
        self.assertEqual("run-1", record["run_id"])
        self.assertEqual("fix", record["workflow"])
        self.assertEqual("flags-session", record["session_id"])
        self.assertEqual("api", record["repo"])
        self.assertEqual("phase-start", record["event"])
        self.assertTrue(record["at"].endswith("+00:00"))
        self.assertEqual(2, record["schema_version"])

    def test_phase_cli_accepts_flags(self):
        out = self.run / "telemetry/cli-phase-start.json"
        env = {**os.environ, "CODEX_SESSION_ID": "cli-session", "CODEX_THREAD_ID": ""}
        result = subprocess.run(
            ["python3", "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
             "--repo", "api", "--phase-id", "cli-phase", "--phase", "review",
             "--event", "phase-start", "--tool-use-id", "call-123", "--out", str(out)],
            capture_output=True, text=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("cli-session", state.load(out)["session_id"])
        self.assertEqual("call-123", state.load(out)["tool_use_id"])

    def test_phase_from_flags_end_without_start_rejected(self):
        out = self.run / "telemetry/no-start-end.json"
        with self.assertRaises((ValueError, FileNotFoundError)):
            workflow.phase_from_flags(self.contract, str(out), phase_id="no-start",
                                      phase="implement", event="phase-end", repo="api",
                                      status="passed", end_reason="done")
        self.assertFalse(out.exists())

    def test_phase_from_flags_invalid_out_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid telemetry output path"):
            workflow.phase_from_flags(self.contract, str(self.run / "wrong.json"),
                                      phase_id="wrong-out", phase="review", event="phase-start",
                                      repo="api")

    def test_phase_from_flags_end_binds_start_sha256(self):
        start = self.run / "telemetry/bound-start.json"
        end = self.run / "telemetry/bound-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="bound", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        workflow.phase_from_flags(self.contract, str(end), phase_id="bound", phase="review",
                                  event="phase-end", repo="api", status="passed", end_reason="done",
                                  at="2026-10-12T00:10:00Z")
        self.assertEqual(workflow.sha(str(start)), state.load(end)["start_sha256"])

    def test_phase_boundary_rechecks_caller_evidence_before_publication(self):
        start = self.run / "telemetry/guarded-end-start.json"
        end = self.run / "telemetry/guarded-end-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="guarded-end", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        evidence = self.root / "caller-observation"
        evidence.write_text("changed")
        request = {"phase_id": "guarded-end", "phase": "review", "event": "phase-end", "repo": "api",
                   "status": "passed", "end_reason": "done", "at": "2026-10-12T00:10:00Z"}
        def verify():
            if evidence.read_text() != "confirmed":
                raise ValueError("Observation changed")
        with self.assertRaisesRegex(ValueError, "Observation changed"):
            workflow.phase_from_record(self.contract, dict(request), str(end), before_link=verify)
        self.assertFalse(end.exists())
        evidence.write_text("confirmed")
        workflow.phase_from_record(self.contract, dict(request), str(end), before_link=verify)
        self.assertEqual(workflow.sha(str(start)), state.load(end)["start_sha256"])

    def test_phase_boundary_does_not_publish_after_lock_deadline(self):
        start = self.run / "telemetry/deadline-bound-start.json"
        end = self.run / "telemetry/deadline-bound-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="deadline-bound", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        request = {"phase_id": "deadline-bound", "phase": "review", "event": "phase-end", "repo": "api",
                   "status": "passed", "end_reason": "done", "at": "2026-10-12T00:10:00Z"}
        with self.assertRaisesRegex(TimeoutError, "deadline expired"):
            workflow.phase_from_record(self.contract, request, str(end),
                                       lock_deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertFalse(end.exists())

    def test_phase_deadline_is_checked_after_caller_verification(self):
        start = self.run / "telemetry/deadline-after-check-start.json"
        end = self.run / "telemetry/deadline-after-check-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="deadline-after-check", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        request = {"phase_id": "deadline-after-check", "phase": "review", "event": "phase-end", "repo": "api",
                   "status": "passed", "end_reason": "done", "at": "2026-10-12T00:10:00Z"}
        deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        called = []

        class ExpiredClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return deadline + timedelta(seconds=1)

        def verify():
            called.append(True)
            clock = patch.object(workflow.phase_events, "datetime", ExpiredClock)
            clock.start()
            self.addCleanup(clock.stop)

        with self.assertRaisesRegex(TimeoutError, "publication deadline expired"):
            workflow.phase_from_record(self.contract, request, str(end), before_link=verify,
                                       lock_deadline=deadline)
        self.assertEqual([True], called)
        self.assertFalse(end.exists())

    def test_recovered_review_deadline_is_checked_after_caller_verification(self):
        start = self.run / "telemetry/recovery-deadline-start.json"
        end = self.run / "telemetry/recovery-deadline-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="recovery-deadline", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        request = {"phase_id": "recovery-deadline", "phase": "review", "event": "phase-end", "repo": "api",
                   "status": "passed", "end_reason": "done", "at": "2026-10-12T00:10:00Z"}
        deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        original = workflow.phase_events.PhaseRecorder._phase_from_record
        called = []

        class ExpiredClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return deadline + timedelta(seconds=1)

        def verify():
            called.append(True)
            clock = patch.object(workflow.phase_events, "datetime", ExpiredClock)
            clock.start()
            self.addCleanup(clock.stop)

        def with_recovery_deadline(recorder, contract, record, out, **kwargs):
            return original(recorder, contract, record, out, recovery_deadline=deadline, **kwargs)

        with patch.object(workflow.phase_events.PhaseRecorder, "_phase_from_record", with_recovery_deadline):
            with self.assertRaisesRegex(ValueError, "Autonomous deadline expired"):
                workflow.phase_from_record(self.contract, request, str(end), before_link=verify)
        self.assertEqual([True], called)
        self.assertFalse(end.exists())

    def test_digest_empty_run_reports_uninitialized(self):
        result = workflow.digest(self.contract, "api")
        self.assertEqual("ok", result["status"])
        self.assertEqual("uninitialized", result["current_status"])
        self.assertEqual(["initialized"], result["next_transitions"])
        self.assertEqual([], result["remaining_findings"])
        self.assertEqual({"contract": "passed", "history": "passed", "budget": "passed",
                          "findings": "empty", "evidence": "empty"}, result["checks"])
        self.assertIsNone(result["artifacts"]["state"])
        self.assertEqual(0, result["artifacts"]["sealed_count"])

    def test_digest_all_repos_reports_every_repo(self):
        self.add_second_repo()
        result = workflow.digest_all_repos(self.contract)
        self.assertEqual("ok", result["status"])
        self.assertEqual("run-1", result["run_id"])
        self.assertEqual({"api", "web"}, set(result["repos"]))
        self.assertEqual("uninitialized", result["repos"]["api"]["current_status"])
        self.assertEqual({"contract", "history", "budget", "findings", "evidence"},
                         set(result["repos"]["api"]["checks"]))
        self.assertEqual(2, result["summary"]["total_repos"])
        self.assertEqual(2, result["checks"]["repos_ok"])

    def test_digest_reports_latest_state_hash(self):
        self.ready()
        result = workflow.digest(self.contract, "api")
        reference = result["artifacts"]
        self.assertEqual(workflow.sha(reference["state"]), reference["state_sha256"])
        batch = workflow.digest_all_repos(self.contract)
        self.assertEqual(reference["state_sha256"], batch["repos"]["api"]["artifacts"]["state_sha256"])

    def test_digest_refuses_state_changed_before_hash(self):
        self.ready()
        guarded_bytes = workflow.guarded_bytes

        def changed(path, value):
            if Path(path).name.startswith("state-"):
                return b"{}"
            return guarded_bytes(path, value)

        with patch.object(workflow, "guarded_bytes", side_effect=changed):
            result = workflow.digest(self.contract, "api")
        self.assertEqual("failed", result["status"])
        self.assertIn("Latest state changed", result["errors"]["state"])
        self.assertNotIn("state_sha256", result["artifacts"])

    def test_digest_all_repos_still_prints_failed_repo(self):
        self.add_second_repo()
        (self.run / "web").mkdir(exist_ok=True)
        (self.run / "web" / "state-1.json").write_text('{"foo": "bar"}')
        result = workflow.digest_all_repos(self.contract)
        self.assertEqual("failed", result["status"])
        self.assertEqual("ok", result["repos"]["api"]["status"])
        self.assertEqual("failed", result["repos"]["web"]["status"])
        self.assertIn("history", result["repos"]["web"]["errors"])
        self.assertEqual(1, result["summary"]["failed_repos"])

    def test_digest_cli_rejects_repo_and_all_repos(self):
        command = ["python3", "-I", "-B", str(SCRIPT), "digest", "--contract", self.contract,
                   "--repo", "api", "--all-repos"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(2, result.returncode)

    def test_digest_cli_single_repo_still_works(self):
        command = ["python3", "-I", "-B", str(SCRIPT), "digest", "--contract", self.contract,
                   "--repo", "api"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ok", json.loads(result.stdout)["status"])

    def test_digest_does_not_enumerate_excluded_telemetry(self):
        telemetry = self.run / "telemetry"
        telemetry.mkdir()
        (telemetry / "private.json").write_text('{}')
        self.c["inherited_read_policy"] = {"repo_paths": {"prior": str(self.run)},
                                            "read_excludes": {"prior": ["telemetry"]}}
        self.save("contract.json", self.c)
        result = workflow.digest(self.contract, "api", verbose=True)
        self.assertEqual("failed", result["status"])
        self.assertEqual("failed", result["checks"]["telemetry"])
        self.assertIn("read_excludes", result["errors"]["telemetry"])

    def test_slices_group_by_dependencies_and_never_parallelize_overlaps(self):
        items = [self.slice_item("a", ["app/A"]), self.slice_item("b", ["app/B"]),
                 self.slice_item("c", ["app/**"]), self.slice_item("d", ["app/D"], depends_on=["a"])]
        path = self.schedule(items, cross=["fix.ac-1"], max_parallel=3)
        result = workflow.slice_schedule(self.contract, "api", path)
        self.assertEqual(result["groups"], [["a", "b"], ["c"], ["d"]])
        # default concurrency is serial even when every slice allows parallelism
        path = self.schedule(items, cross=["fix.ac-1"])
        self.assertTrue(all(len(g) == 1 for g in workflow.slice_schedule(self.contract, "api", path)["groups"]))

    def test_slice_phase_is_bound_to_approved_schedule(self):
        self.schedule([self.slice_item("a", ["app/A"])])
        self.enable_policy()
        start = self.run / "telemetry/slice-repair-start.json"
        end = self.run / "telemetry/slice-repair-end.json"
        fields = dict(phase_id="slice-repair", phase="review-fix", repo="api", slice_id="a")
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        with self.assertRaisesRegex(ValueError, "Unknown telemetry slice"):
            workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed",
                                      **{**fields, "slice_id": "unknown"})
        workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed", **fields)

    def test_slice_schedule_rejects_unsafe_proposals(self):
        one = [self.slice_item("a", ["app/A"])]
        cases = {
            "cycle": ([self.slice_item("a", ["x"], depends_on=["b"]), self.slice_item("b", ["y"], depends_on=["a"])],
                      ["fix.ac-1"], "cycle"),
            "unknown dep": ([self.slice_item("a", ["x"], depends_on=["zzz"])], [], "invalid depends_on"),
            "self dep": ([self.slice_item("a", ["x"], depends_on=["a"])], [], "invalid depends_on"),
            "cross mismatch": ([self.slice_item("a", ["x"]), self.slice_item("b", ["y"])], [], "cross_slice_criteria"),
            "bad criterion": ([self.slice_item("a", ["x"], contributions=[{"criterion_id": "nope", "part": "p"}])],
                              [], "unknown criterion"),
            "absolute scope": ([self.slice_item("a", ["/etc"])], [], ""),
        }
        for name, (items, cross, message) in cases.items():
            with self.subTest(name):
                path = self.schedule(items, cross=cross)
                with self.assertRaisesRegex(ValueError, message):
                    workflow.slice_schedule(self.contract, "api", path)
        path = self.schedule(one)
        self.assertEqual(workflow.slice_schedule(self.contract, "api", path)["groups"], [["a"]])

    def test_slice_schedule_needs_approval_hash_and_full_criterion_coverage(self):
        path = self.schedule([self.slice_item("a", ["app/A"])])
        schedule = state.load(path)
        schedule["approved"] = False
        Path(path).write_text(json.dumps(schedule))
        with self.assertRaisesRegex(ValueError, "not explicitly approved"):
            workflow.slice_schedule(self.contract, "api", path)
        path = self.schedule([self.slice_item("a", ["app/A"])])
        Path(path).write_text(Path(path).read_text() + " ")  # altered after approval
        with self.assertRaisesRegex(ValueError, "declared in the contract with its hash"):
            workflow.slice_schedule(self.contract, "api", path)
        self.c["criteria"].append({**self.c["criteria"][0], "id": "fix.ac-2"})
        path = self.schedule([self.slice_item("a", ["app/A"])])
        with self.assertRaisesRegex(ValueError, "without any slice contribution: fix.ac-2"):
            workflow.slice_schedule(self.contract, "api", path)

    def test_argv_check_is_quoted_once_and_matches_real_exit_status(self):
        argv = ["sh", "-c", "find . -name '*.php' | grep -q nomatch; test $? -ne 0"]
        self.c["pre_review_checks"]["api"][0] = {"id": "early.tests", "kind": "empirical", "argv": argv,
                                                 "verification": "no match"}
        self.save("contract.json", self.c)
        entry = workflow.spec(workflow.contract(self.contract), "api", "early.tests")
        self.assertEqual(workflow.check_command(entry), __import__("shlex").join(argv))
        # The expanded $? must be evaluated by the inner shell, not by an outer wrapper.
        done = subprocess.run(entry["argv"], cwd=self.repo)
        self.assertEqual(done.returncode, 0)
        self.c["pre_review_checks"]["api"][0]["command"] = "x"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "exactly one of command or argv"):
            workflow.contract(self.contract)

    def test_reproduced_bug_requires_initial_failure_and_same_after_scenario(self):
        before = self.evidence("fix.ac-1", status="failed", source=self.initial)
        self.c["acceptance"].update(mode="reproduced-bug", before_evidence={"api": before})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_code_only_cannot_become_verified(self):
        self.move("initialized")
        pre = self.save("preflight.json", self.artifact(status="blocked", reason="DB unavailable"))
        self.move("preflight-blocked", preflight_path=pre, reason="DB unavailable")
        auth = self.save("authorization.json", self.artifact(user_authorization="User explicitly permits code-only scope"))
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "original scenario",
            "status": "unverified", "reason": "DB unavailable", "evidence_paths": []}]))
        self.source.write_text("code-only")
        self.move("implemented", matrix_path=matrix, code_only_authorization=auth)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaisesRegex(ValueError, "Code-only"):
            self.move("verified", assessment_path="missing")

    def test_review_deferral_decision_binding_and_eligibility(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Suggestion",
                   "status": "new", "category": "Logic", "description": "additional log",
                   "recommendation": "add log", "failure_scenario": "diagnosis takes longer",
                   "verification_expectation": "inspect log", "criterion_ids": [],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        events = workflow.history(self.run / "api")
        previous_path, previous = events[-1][1:]
        decision = self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer api-1?", user_authorization="Defer api-1", reason="Later task",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"])
        final = workflow.manifest(self.c, "api", previous["source_manifest"])
        path = self.save("deferral.json", decision)
        self.assertEqual("api-1", workflow.validate_review_deferral(
            self.contract, self.c, "api", events, path, final)[1]["finding_id"])
        for index, changes in enumerate(({"approved_by": "reviewer"}, {"finding_id": "api-2"},
                                         {"review_sha256": "wrong"}, {"source_fingerprint": "wrong"})):
            invalid = self.save(f"deferral-invalid-{index}.json", {**decision, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                workflow.validate_review_deferral(self.contract, self.c, "api", events, invalid, final)
        result = self.move("reviewed-with-findings", review_deferral_path=path)
        self.assertEqual(["api-1"], result["deferred_finding_ids"])
        self.assertEqual(0, result["review_fix_count"])
        self.assertEqual(1, result["latest_review_round"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaises(ValueError):
            self.move("gates-passed", gate_evidence_paths=[])
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path=self.save("missing-proof.json", self.artifact(
                producer="orchestrator", requirements_match=True, criteria=[])))
        assessment = self.save("deferral-assessment.json", self.artifact(producer="orchestrator",
            requirements_match=True, criteria=[{"criterion_id": "fix.ac-1", "implementation": "met",
            "verification": "verified", "reason": "scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        completion = state.load(self.run / "completion.json")["repos"]["api"]
        self.assertEqual("Later task", completion["open_findings"][0]["deferral"]["reason"])
        self.assertTrue(completion["review_deferrals"][0]["active"])

    def test_deferral_rejects_suggestion_linked_to_mandatory_criterion(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Suggestion",
                   "status": "new", "category": "Logic", "description": "missing behavior",
                   "recommendation": "complete behavior", "failure_scenario": "original scenario fails",
                   "verification_expectation": "test scenario", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        path = self.save("mandatory-deferral.json", self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer?", user_authorization="Defer", reason="Later",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"]))
        with self.assertRaisesRegex(ValueError, "mandatory"):
            self.move("reviewed-with-findings", review_deferral_path=path)

    def test_review_fix_next_decisions_are_read_only(self):
        self.enable_policy()
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous = workflow.history(self.run / "api")[-1][2]
        manifest = self.capture("repair-capsule-manifest.json")
        capsule = self.save("repair-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        def snapshot():
            return {str(path): path.read_bytes() if path.is_file() else None
                    for root in (self.run, self.repo) for path in root.rglob("*")}

        before = snapshot()
        ready = workflow.review_fix_next(self.contract, "api", capsule)
        self.assertEqual(("ready", "spawn", "implementer"), (ready["status"], ready["action"], ready["role"]), ready)
        command = ["python3", "-I", "-B", str(SCRIPT), "review-fix-next", "--contract", self.contract,
                   "--repo", "api"]
        cli = subprocess.run([*command, "--capsule-path", capsule], capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        self.assertEqual(ready, json.loads(cli.stdout))
        blocked = workflow.review_fix_next(self.contract, "api")
        self.assertEqual("capsule-required", blocked["blocker"]["code"])
        cli = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, cli.returncode, cli.stderr)
        self.assertEqual(blocked, json.loads(cli.stdout))
        self.assertEqual(ready, workflow.review_fix_next(self.contract, "api", capsule))
        self.assertEqual(before, snapshot())
        bad = self.save("bad-capsule.json", self.artifact(written_by="other",
                        source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        self.assertIn("current author", workflow.review_fix_next(self.contract, "api", bad)["blocker"]["message"])
        stale = self.save("stale-capsule.json", self.artifact(written_by="original-1",
                          source_fingerprint="stale", manifest_path=manifest))
        self.assertIn("stale", workflow.review_fix_next(self.contract, "api", stale)["blocker"]["message"])
        missing = self.save("missing-manifest-capsule.json", self.artifact(
            written_by="original-1", source_fingerprint=previous["source_fingerprint"],
            manifest_path=str(self.run / "missing-manifest.json")))
        self.assertIn("missing-manifest.json", workflow.review_fix_next(self.contract, "api", missing)["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["different.txt"]))
        self.assertIn("Stale scope_path", workflow.review_fix_next(self.contract, "api", capsule)["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["source.txt"]))
        self.source.write_text("drift")
        self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", capsule)["status"])

    def test_review_fix_next_resumes_current_author(self):
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        result = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("ready", "resume", "original-1"),
                         (result["status"], result["action"], result["inputs"]["current_author_agent_id"]))
        self.repair_pair("pending-review", action="review-fix", close=False)
        blocked = workflow.review_fix_next(self.contract, "api")
        self.assertIsNone(blocked["action"])
        self.assertIn("phase is still open", blocked["blocker"]["message"])

    def test_repo_partial_review_fix_resume(self):
        self.exercise_repo_partial_review_fix()

    def test_interrupted_review_fix_ignores_prepared_unchanged_path(self):
        candidate = self.repo / "candidate.txt"
        candidate.write_text("unchanged\n")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "Initial"], check=True)
        self.initial = self.capture("initial-git.json")
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        prior_path, prior = workflow.history(self.run / "api")[-1][1:]
        phase = dict(phase_id="partial", phase="review-fix", repo="api", agent_id="original-1",
                     round=prior["latest_review_round"], action="review-fix", previous_state_path=str(prior_path),
                     previous_state_sha256=workflow.sha(prior_path))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-start.json"),
                                  event="phase-start", **phase)
        script = str(SCRIPT.with_name("ship_artifacts.py"))
        task = self.run / "tasks/repair.json"
        subprocess.run([sys.executable, "-I", "-B", script, "init-task", "--contract", self.contract,
                        "--repo", "api", "--touched", self.scope, "--scope-file", self.scope,
                        "--baseline", str(self.base), "--evidence-dir", str(self.run / "api/evidence"),
                        "--out", str(task)], check=True, capture_output=True)
        command = [sys.executable, "-I", "-B", script, "--task", str(task)]
        subprocess.run([*command, "begin-edit", "source.txt", "candidate.txt"], check=True, capture_output=True)
        self.source.write_text("partial\n")
        candidate.write_text("unconfirmed edit\n")
        with self.assertRaisesRegex(ValueError, "without scope-check"):
            self.move("blocked", reason="interrupted")
        candidate.write_text("unchanged\n")
        subprocess.run([*command, "scope-check"], check=True, capture_output=True)
        Path(self.scope).write_text("[]")
        with self.assertRaisesRegex(ValueError, "Touched scope differs from confirmed changes"):
            self.move("blocked", reason="interrupted")
        subprocess.run([*command, "scope-check"], check=True, capture_output=True)
        checkpoint = self.save("partial-applied.json", self.artifact(round=1, applied=[],
                               failed=[{"id": "api-1", "reason": "interrupted"}], skipped=[]))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-end.json"),
                                  event="phase-end", status="interrupted", end_reason="unknown",
                                  checkpoint_path=checkpoint, **phase)
        blocked = self.move("blocked", reason="interrupted")
        self.assertEqual(prior["scope"], blocked["scope"])
        result = workflow.review_fix_next(self.contract, "api", blocked_phase_id="partial", retry_phase_id="retry")
        self.assertEqual("ready", result["status"], result)

    def test_transition_rejects_baseline_recorded_after_edit(self):
        late = self.repo / "late.txt"
        late.write_text("before\n")
        self.scope = self.save("scope.json", ["late.txt", "source.txt"])
        self.capture = lambda name: self.save(name, state.capture(self.repo, ["late.txt", "source.txt"]))
        self.initial = self.capture("initial-late.json")
        self.ready()
        late.write_text("after\n")
        state.baseline(self.repo, self.base, "late.txt")
        with self.assertRaisesRegex(ValueError, "First-touch baseline differs from run start"):
            self.move("blocked", reason="interrupted")

    def test_transition_checks_separate_touched_and_scope_files(self):
        self.ready()
        script = str(SCRIPT.with_name("ship_artifacts.py"))
        task = self.run / "tasks/separate.json"
        touched = self.run / "api/touched.json"
        subprocess.run([sys.executable, "-I", "-B", script, "init-task", "--contract", self.contract,
                        "--repo", "api", "--touched", str(touched), "--scope-file", self.scope,
                        "--baseline", str(self.base), "--evidence-dir", str(self.run / "api/evidence"),
                        "--out", str(task)], check=True, capture_output=True)
        command = [sys.executable, "-I", "-B", script, "--task", str(task)]
        subprocess.run([*command, "begin-edit", "source.txt"], check=True, capture_output=True)
        self.source.write_text("partial\n")
        with self.assertRaisesRegex(ValueError, "without scope-check"):
            self.move("blocked", reason="interrupted")
        subprocess.run([*command, "scope-check"], check=True, capture_output=True)
        self.assertEqual("blocked", self.move("blocked", reason="interrupted")["status"])

    def test_replacing_scope_file_cannot_drop_confirmed_change(self):
        candidate = self.repo / "candidate.txt"
        candidate.write_text("before\n")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "Initial"], check=True)
        self.initial = self.capture("initial-candidate.json")
        self.ready()
        script = str(SCRIPT.with_name("ship_artifacts.py"))
        task = self.run / "tasks/separate.json"
        touched = self.run / "api/touched.json"
        subprocess.run([sys.executable, "-I", "-B", script, "init-task", "--contract", self.contract,
                        "--repo", "api", "--touched", str(touched), "--scope-file", self.scope,
                        "--baseline", str(self.base), "--evidence-dir", str(self.run / "api/evidence"),
                        "--out", str(task)], check=True, capture_output=True)
        command = [sys.executable, "-I", "-B", script, "--task", str(task)]
        subprocess.run([*command, "begin-edit", "candidate.txt"], check=True, capture_output=True)
        candidate.write_text("changed\n")
        subprocess.run([*command, "scope-check"], check=True, capture_output=True)
        candidate.write_text("before\n")
        replacement = self.save("replacement-scope.json", ["source.txt"])
        with self.assertRaisesRegex(ValueError, "Cannot remove or replace first-touch baseline"):
            self.move("blocked", reason="interrupted", scope_path=replacement, baseline_dir=None)
        with self.assertRaisesRegex(ValueError, "omits confirmed or pending changes"):
            self.move("blocked", reason="interrupted", scope_path=replacement)

    def test_repo_partial_review_fix_capsule_handoff(self):
        self.exercise_repo_partial_review_fix(rotation=True)

    def test_repo_partial_review_fix_retains_failed_retry_reservation(self):
        self.exercise_repo_partial_review_fix(failed_retry=True)

    def test_repo_partial_review_fix_inspects_repeated_retry(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, repeated_retry=True)

    def test_repo_partial_review_fix_failed_retry_capsule_author(self):
        self.exercise_repo_partial_review_fix(rotation=True, failed_retry=True)

    def test_repo_partial_review_fix_competing_continuations(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, race_retry=True)

    def test_repo_partial_review_fix_allows_verification_without_more_edits(self):
        self.exercise_repo_partial_review_fix(evidence_only=True)

    def test_extra_review_pass_then_accept_remaining_findings(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review = self.review([finding])
        self.move("needs-fix", review_path=review)
        self.move("capped", reason="budget exhausted")
        previous = workflow.history(self.run / "api")[-1]
        grant = self.save("budget-grants/extra.json", self.artifact(
            workflow=self.c["workflow"], contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="One more attempt", approved_by="user",
            user_authorization="Grant one pass", approval_question="Grant one pass?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=4, finding_ids=["api-1"], criterion_ids=[]))
        granted = self.move("needs-fix", budget_grant_path=grant)
        self.assertEqual((3, 4), (granted["review_fix_count"], granted["review_fix_limit"]))
        applied = self.save("extra-applied.json", self.artifact(round=4, applied=[],
            failed=[{"id": "api-1", "reason": "Repair did not resolve the finding"}], skipped=[]))
        self.source.write_text("attempted review repair\n")
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        new_finding = {**finding, "id": "api-2", "severity": "Critical", "status": "new",
                       "description": "second issue", "failure_scenario": "another input fails"}
        review = self.review([{**finding, "status": "recurring"}, new_finding])
        self.move("needs-fix", review_path=review)
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((4, 4, True), (budget["used_passes"], budget["limit"], budget["exhausted"]))
        self.assertEqual({"Critical": 1, "Warning": 1, "Suggestion": 0}, budget["findings_by_severity"])
        self.move("capped", reason="additional pass exhausted")
        previous = workflow.history(self.run / "api")[-1]
        decision = self.save("extra-acceptance.json", self.artifact(
            workflow=self.c["workflow"], approved_by="user", approval_question="Accept remaining finding?",
            user_authorization="Accept", approved_at=datetime.now(timezone.utc).isoformat(),
            contract_sha256=workflow.sha(self.contract), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=5, finding_ids=["api-1", "api-2"],
            source_fingerprint=previous[2]["source_fingerprint"]))
        accepted = self.move("reviewed-with-findings", review_acceptance_path=decision)
        self.assertEqual((4, 4, 5), (accepted["review_fix_count"], accepted["review_fix_limit"],
                                     accepted["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("extra-assessment.json", self.artifact(producer="checker", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        repo = state.load(self.run / "completion.json")["repos"]["api"]
        self.assertEqual((1, 4, 4), (repo["review_budget"]["granted_additional_passes"],
                                    repo["review_budget"]["used_passes"], repo["review_budget"]["effective_limit"]))
        self.assertEqual([("api-1", decision), ("api-2", decision)], [
            (item["id"], item["review_acceptance_path"]) for item in repo["open_findings"]])

    def test_ship_extra_review_pass_then_accept_remaining_findings(self):
        plan = self.root / "plan.md"
        plan.write_text("approved requirement")
        snapshot = self.run / "approved-plan.md"
        snapshot.write_bytes(plan.read_bytes())
        self.c.update(workflow="ship", plan_path=str(plan), approved_snapshot=str(snapshot),
                      plan_sha256=workflow.sha(plan))
        self.save("contract.json", self.c)
        self.test_extra_review_pass_then_accept_remaining_findings()

    def test_execution_binding_rejects_wrong_producer(self):
        log = self.run / "execution.log"
        log.write_text("ok")
        execution = self.save("execution.json", {"producer": "implementer", "command": "check", "exit_code": 0,
                                                   "log": str(log)})
        record = {"execution_record": execution, "artifact_paths": [execution, str(log)],
                  "producer": "orchestrator", "command": "check", "exit_code": 0}
        with self.assertRaisesRegex(ValueError, "producer"):
            workflow.execution_binding(record)

    def test_from_review_requires_pre_review_and_author_handoff(self):
        self.c["from_review"] = True
        self.save("contract.json", self.c)
        self.ready()
        with self.assertRaisesRegex(ValueError, "Illegal transition"):
            self.move("reviewed", review_path=self.review())
        m = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "original scenario",
            "status": "unverified", "reason": "author submitted code", "evidence_paths": []}]))
        self.move("pre-review-passed", matrix_path=m, pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "author handoff"):
            self.move("edited-unverified", action="plan-gap")
        self.move("handoff", reason="author must repair")
        # Handoff preserves review/counters and cannot fabricate completed verification.
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_repair_phase_rejects_bad_binding_before_dispatch(self):
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        out = self.run / "telemetry/early-repair-start.json"
        fields = dict(phase_id="early-repair", phase="review-fix", event="phase-start", repo="api",
                      action="plan-gap", agent_id="original-1", round=previous["latest_review_round"],
                      previous_state_path=str(previous_path), previous_state_sha256=workflow.sha(previous_path))
        with self.assertRaisesRegex(ValueError, "previous state mismatch"):
            workflow.phase_from_flags(self.contract, str(out), **{**fields, "previous_state_sha256": "wrong"})
        self.assertFalse(out.exists())
        workflow.phase_from_flags(self.contract, str(out), **fields)
        end = self.run / "telemetry/early-repair-end.json"
        with self.assertRaisesRegex(ValueError, "end/start binding mismatch"):
            workflow.phase_from_flags(self.contract, str(end), **{**fields, "event": "phase-end", "status": "passed", "round": 999})
        self.assertFalse(end.exists())
        workflow.phase_from_flags(self.contract, str(end), **{**fields, "event": "phase-end", "status": "passed"})

    def test_fresh_repair_requires_bound_capsule_and_new_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        manifest = self.capture("fresh-capsule-manifest.json")
        capsule = self.save("fresh-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        fields = dict(phase_id="fresh-repair", phase="review-fix", repo="api", action="plan-gap",
                      agent_id="original-1", round=previous["latest_review_round"],
                      previous_state_path=str(previous_path), previous_state_sha256=workflow.sha(previous_path))
        start = self.run / "telemetry/fresh-repair-start.json"
        with self.assertRaisesRegex(ValueError, "absolute path"):
            workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        outside = self.root / "outside-capsule-manifest.json"
        outside.write_text("{}")
        outside_capsule = self.save("outside-capsule.json", self.artifact(
            written_by="original-1", source_fingerprint=previous["source_fingerprint"], manifest_path=str(outside)))
        original_load = workflow.guarded_load

        def refuse_outside(path, value):
            if Path(path) == outside:
                raise AssertionError("external manifest was read")
            return original_load(path, value)

        with patch.object(workflow, "guarded_load", side_effect=refuse_outside):
            with self.assertRaisesRegex(ValueError, "manifest must be run-local"):
                workflow.phase_from_flags(self.contract, str(start), event="phase-start",
                                          capsule_path=outside_capsule, **fields)
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", capsule_path=capsule, **fields)
        end = self.run / "telemetry/fresh-repair-end.json"
        with self.assertRaisesRegex(ValueError, "new author"):
            workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed",
                                      capsule_path=capsule, **fields)
        workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed", capsule_path=capsule,
                                  **{**fields, "agent_id": "fresh-author"})

    def test_policy_current_request_missing_open_and_foreign_pair(self):
        self.policy_reviewed()
        self.source.write_text("repair")
        with self.assertRaisesRegex(ValueError, "current request repair_phase_id"):
            self.move("edited-unverified", action="plan-gap")
        with self.assertRaisesRegex(ValueError, "Missing absolute file"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="missing")
        self.repair_pair("open", close=False)
        with self.assertRaisesRegex(ValueError, "Missing absolute file"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="open")
        for index, changes in enumerate(({"agent_id": "foreign"}, {"action": "review-fix"},
                {"previous_state_sha256": "wrong"}, {"previous_state_path": self.initial},
                {"round": 99}, {"repo": None}, {"phase": "gate-fix"},
                {"at": "2020-01-01T00:00:00Z"})):
            identifier = self.repair_pair(f"foreign-{index}", start_changes=changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "binding mismatch|timestamp"):
                self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_block_unblock_requires_repair_then_can_complete(self):
        self.policy_reviewed()
        self.move("blocked", reason="safe runtime temporarily unavailable")
        self.source.write_text("repair while blocked")
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        identifier = self.repair_pair(status="blocked")
        self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_unchanged_block_unblock_remains_legal(self):
        self.policy_reviewed()
        self.move("blocked", reason="runtime temporarily unavailable, no source edits")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_from_review_handoff_edits_need_explicit_repair_record(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        self.source.write_text("author repair")
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("blocked", reason="author repair awaiting recording")
        self.move("edited-unverified", action="plan-gap", author_handoff="original author repair result")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_unused_pair_cannot_bind_an_older_state(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_start_hash_and_end_timestamp_checked(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        path = self.run / f"telemetry/{identifier}-end.json"
        record = state.load(path)
        original = dict(record)
        for changes, message in (({"start_sha256": "bad"}, "start hash"),
                                 ({"at": "2099-01-01T00:00:00Z"}, "timestamp"),
                                 ({"at": "2020-01-01T00:00:00Z"}, "timestamp"),
                                 ({"run_id": "other"}, "binding mismatch"),
                                 ({"workflow": "ship"}, "binding mismatch"),
                                 ({"status": "unknown"}, "not closed")):
            self.save(str(path.relative_to(self.run)), {**original, **changes})
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_repair_end_cannot_bind_missing_or_forged_checkpoint(self):
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        fields = {"phase_id": "checkpoint", "phase": "review-fix", "repo": "api", "action": "plan-gap",
                  "agent_id": "original-1", "round": previous["latest_review_round"],
                  "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path)}
        start = self.run / "telemetry/checkpoint-start.json"
        end = self.run / "telemetry/checkpoint-end.json"
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        missing = str(self.run / "missing-checkpoint.json")
        with self.assertRaisesRegex(ValueError, "generated by phase"):
            workflow.phase_from_record(self.contract, {**fields, "event": "phase-end", "status": "interrupted",
                "checkpoint_path": missing, "checkpoint_sha256": "a" * 64,
                "at": datetime.now(timezone.utc).isoformat()}, str(end))
        result = workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="interrupted",
                                           checkpoint_path=missing, **fields)
        self.assertNotIn("checkpoint_sha256", result)

    def test_policy_failed_blocked_interrupted_closures_are_unverified(self):
        self.policy_reviewed()
        for index, status in enumerate(("failed", "blocked", "interrupted")):
            identifier = self.repair_pair(f"repair-{index}", status=status)
            self.source.write_text(f"repair {index}")
            event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
            self.assertEqual("edited-unverified", event["status"])
            with self.assertRaisesRegex(ValueError, "Repo not verified"):
                workflow.complete(self.contract, str(self.run / "completion.json"))
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            self.move("reviewed", review_path=self.review())

    def test_policy_gate_fix_and_author_handoff_compatibility(self):
        self.policy_reviewed()
        false_failure = self.evidence("gate.tests", status="passed")
        identifier = self.repair_pair("false-gate", action="gate-fix")
        with self.assertRaisesRegex(ValueError, "Required evidence did not pass"):
            self.move("edited-unverified", action="gate-fix", repair_phase_id=identifier,
                      gate_failure_path=false_failure)
        failure = self.evidence("gate.tests", status="failed")
        identifier = self.repair_pair(action="gate-fix", status="failed")
        self.source.write_text("gate repair")
        event = self.move("edited-unverified", action="gate-fix", repair_phase_id=identifier,
                          gate_failure_path=failure)
        self.assertEqual(1, event["gate_fix_count"])
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path="missing")

    def test_policy_capsule_handoff_moves_repair_to_fresh_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.policy_reviewed()
        manifest = self.save("capsule-manifest.json", state.capture(self.repo, ["source.txt"]))
        fingerprint = state.capture(self.repo, ["source.txt"])["fingerprint"]
        capsule = self.save("capsule-1.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "other-agent",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        self.source.write_text("repair")
        # Each attempt needs its own phase: a refused attempt leaves its phase files behind.
        wrong = self.save("capsule-2.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "other-agent",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        identifier = self.repair_pair("r-wrong", action="plan-gap",
                                      start_changes={"capsule_path": wrong},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": wrong})
        with self.assertRaisesRegex(ValueError, "written by the current author"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": wrong, "new_agent_id": "fresh-1"})
        stale = self.save("capsule-3.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "original-1",
            "source_fingerprint": "0" * 64, "manifest_path": manifest})
        identifier = self.repair_pair("r-stale", action="plan-gap",
                                      start_changes={"capsule_path": stale},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": stale})
        with self.assertRaisesRegex(ValueError, "stale"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": stale, "new_agent_id": "fresh-1"})
        good = self.save("capsule-4.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "original-1",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        # The start must name the predecessor and the capsule; naming the new author there is refused.
        identifier = self.repair_pair("r-badstart", action="plan-gap",
                                      start_changes={"agent_id": "fresh-1", "capsule_path": good},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": good})
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": good, "new_agent_id": "fresh-1"})
        identifier = self.repair_pair("r-good", action="plan-gap",
                                      start_changes={"capsule_path": good},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": good})
        event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                          capsule_handoff={"capsule_path": good, "new_agent_id": "fresh-1"})
        self.assertEqual("fresh-1", event["current_author_agent_id"])
        self.assertEqual("original-1", event["original_agent_id"])

    def test_review_fix_next_uses_latest_author_after_handoff(self):
        self.test_policy_capsule_handoff_moves_repair_to_fresh_author()
        consumed = self.run / "capsule-4.json"
        old_capsule = state.load(consumed)
        events = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "already consumed"):
            workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api", str(consumed),
                                          events, "original-1", old_capsule["source_fingerprint"])
        alias = self.run / "capsule-alias.json"
        alias.symlink_to(consumed)
        with self.assertRaisesRegex(ValueError, "already consumed"):
            workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api", str(alias),
                                          events, "original-1", old_capsule["source_fingerprint"],
                                          require_local_manifest=True)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous = workflow.history(self.run / "api")[-1][2]
        manifest = self.capture("latest-author-manifest.json")
        capsule = self.save("latest-author-capsule.json", self.artifact(
            written_by="fresh-1", source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        decision = workflow.review_fix_next(self.contract, "api", capsule)
        self.assertEqual(("ready", "spawn", "fresh-1"),
                         (decision["status"], decision["action"], decision["inputs"]["current_author_agent_id"]),
                         decision)

    def test_policy_from_review_has_no_fictitious_implementer(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        # Resume the same author-owned submitted source without a repair phase.
        self.move("reviewed", review_path=self.review())
        event = self.move("edited-unverified", action="plan-gap", author_handoff="author session result")
        self.assertEqual("edited-unverified", event["status"])
        self.assertNotIn("original_agent_id", event)

    def test_policy_implementation_requires_original_identity(self):
        self.enable_policy()
        self.ready()
        with self.assertRaisesRegex(ValueError, "original implementer"):
            self.move("implemented", matrix_path="missing")

    def test_protected_certification_fields_cannot_be_overridden(self):
        self.ready()
        with self.assertRaisesRegex(ValueError, "certified lifecycle"):
            self.move("implemented", review_fingerprint="fake", matrix_path="missing")

    def test_policy_cannot_reset_source_anchor_by_restarting_implementation(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        preflight = self.save("later-blocked-preflight.json", self.artifact(
            status="blocked", reason="runtime unavailable after review"))
        self.move("preflight-blocked", preflight_path=preflight, reason="runtime unavailable after review")
        with self.assertRaisesRegex(ValueError, "cannot restart implementation"):
            self.move("implemented", matrix_path="missing")


if __name__ == "__main__":
    unittest.main()

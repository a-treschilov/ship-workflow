"""Scenario-specific lifecycle test helpers."""

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from lifecycle_context import SCRIPT, state, workflow


class PartialRepairFixture:
    def exercise_repo_partial_review_fix(self, rotation=False, exhausted=False, failed_retry=False,
                                         evidence_only=False, unbound_evidence=False, repeated_retry=False,
                                         static_retry=False, race_retry=False):
        if rotation:
            subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
            subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
            subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Initial"], check=True)
            self.initial = self.capture("initial-git.json")
        if not repeated_retry:
            other = self.root / "other-repo"
            other.mkdir()
            self.c["repos"].append("web")
            self.c["repo_paths"]["web"] = str(other)
            self.c["criteria"].append({**self.c["criteria"][0], "id": "web.ac-1", "repos": ["web"]})
            for group in ("required_gates", "pre_review_checks", "preflight_checks", "required_passes"):
                self.c[group]["web"] = copy.deepcopy(self.c[group]["api"])
        self.enable_policy()
        if rotation:
            self.c["author_rotation"] = "capsule"
            self.save("contract.json", self.c)
        self.ready()
        self.implement()
        if exhausted:
            for number in range(3):
                self.move("reviewed", review_path=self.review())
                self.source.write_text(f"plan-gap-{number}\n")
                phase = self.repair_pair(f"prior-gap-{number}", action="plan-gap")
                self.move("edited-unverified", action="plan-gap", repair_phase_id=phase)
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static" if static_retry else "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        prior_path, prior = workflow.history(self.run / "api")[-1][1:]
        args = dict(phase_id="partial", phase="review-fix", repo="api", agent_id="original-1",
                    round=prior["latest_review_round"], action="review-fix", previous_state_path=str(prior_path),
                    previous_state_sha256=workflow.sha(prior_path))
        if rotation:
            before = self.capture("partial-capsule-source.json")
            args["capsule_path"] = self.save("partial-capsule.json", self.artifact(
                written_by="original-1", source_fingerprint=prior["source_fingerprint"], manifest_path=before))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-start.json"),
                                  event="phase-start", **args)
        self.source.write_text("partial\n")
        checkpoint = self.save("partial-applied.json", self.artifact(round=prior["latest_review_round"], applied=[],
                               failed=[{"id": "api-1", "reason": "check unavailable"}], skipped=[]))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-end.json"),
                                  event="phase-end", status="blocked", end_reason="unknown",
                                  checkpoint_path=checkpoint,
                                  **{**args, "agent_id": "partial-author" if rotation else "original-1"})
        self.move("blocked", reason="check unavailable")
        if exhausted:
            result = workflow.review_fix_next(self.contract, "api", blocked_phase_id="partial", retry_phase_id="retry")
            self.assertIn("budget exhausted", result["blocker"]["message"])
            self.assertFalse((self.run / "telemetry/retry-start.json").exists())
            return
        next_capsule = None
        if rotation:
            source = self.capture("retry-capsule-source.json")
            fingerprint = state.checked_manifest(source)["fingerprint"]
            next_capsule = self.save("retry-capsule.json", self.artifact(
                written_by="partial-author", source_fingerprint=fingerprint, manifest_path=source))
            foreign = self.save("foreign-capsule.json", self.artifact(
                written_by="foreign", source_fingerprint=fingerprint, manifest_path=source))
            self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", foreign,
                             blocked_phase_id="partial", retry_phase_id="retry")["status"])
        result = workflow.review_fix_next(self.contract, "api", next_capsule,
                                          blocked_phase_id="partial", retry_phase_id="retry")
        self.assertEqual("ready", result["status"], result)
        interrupted_end = self.run / "telemetry/partial-end.json"
        saved_end = interrupted_end.read_bytes()
        saved_checkpoint = Path(checkpoint).read_bytes()
        wrong_checkpoint = json.loads(saved_checkpoint)
        wrong_checkpoint["failed"][0]["id"] = "foreign"
        Path(checkpoint).write_text(json.dumps(wrong_checkpoint))
        altered_end = json.loads(saved_end)
        altered_end["checkpoint_sha256"] = workflow.sha(checkpoint)
        interrupted_end.write_text(json.dumps(altered_end))
        wrong_findings = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                  blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("Each finding", wrong_findings["blocker"]["message"])
        Path(checkpoint).write_bytes(saved_checkpoint)
        interrupted_end.write_bytes(saved_end)
        altered_end = json.loads(saved_end)
        altered_end["agent_id"] = "foreign"
        interrupted_end.write_text(json.dumps(altered_end))
        wrong_author = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                blocked_phase_id="partial", retry_phase_id="retry")
        self.assertEqual("blocked", wrong_author["status"])
        interrupted_end.write_bytes(saved_end)
        with patch.object(workflow, "check_input_status", return_value=[{"check_id": "input", "status": "stale"}]):
            stale = workflow.review_fix_next(self.contract, "api", next_capsule,
                                              blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("Stale check inputs", stale["blocker"]["message"])
        captured = state.capture(self.repo, ["source.txt"])
        with patch.object(state, "capture", return_value={**captured, "fingerprint": "different"}):
            mismatch = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("source capture differs", mismatch["blocker"]["message"])
        command = ["python3", "-I", "-B", str(SCRIPT), "review-fix-next", "--contract", self.contract,
                   "--repo", "api", "--blocked-phase-id", "partial", "--retry-phase-id", "retry"]
        if next_capsule:
            command.extend(["--capsule-path", next_capsule])
        cli = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        self.assertEqual(result["recovery"], json.loads(cli.stdout)["recovery"])
        with patch.object(workflow, "review_budget_status", return_value={"exhausted": True}):
            exhausted = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                  blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("budget exhausted", exhausted["blocker"]["message"])
        self.source.write_text("unrecorded edit\n")
        drift = workflow.review_fix_next(self.contract, "api", next_capsule,
                                         blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("differs", drift["blocker"]["message"])
        self.source.write_text("partial\n")
        extra_start = Path(self.save("telemetry/unregistered-start.json", {
            "phase": "review-fix", "event": "phase-start", "phase_id": "unregistered", "repo": "api",
            "at": datetime.now(timezone.utc).isoformat()}))
        extra_end = Path(self.save("telemetry/unregistered-end.json", {
            "phase": "review-fix", "event": "phase-end", "phase_id": "unregistered", "repo": "api",
            "at": datetime.now(timezone.utc).isoformat()}))
        overlap = workflow.review_fix_next(self.contract, "api", next_capsule,
                                           blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("writer overlaps", overlap["blocker"]["message"])
        extra_start.unlink()
        extra_end.unlink()
        recovery = self.save("repo-recovery.json", result["recovery"])
        blocked_path, blocked = workflow.history(self.run / "api")[-1][1:]
        retry = dict(phase_id="retry", phase="review-fix", repo="api",
                     agent_id="partial-author" if rotation else "original-1", round=1,
                     action="review-fix", previous_state_path=str(blocked_path),
                     previous_state_sha256=workflow.sha(blocked_path))
        if rotation:
            retry["capsule_path"] = next_capsule
        artifact_paths = [self.run / "telemetry/partial-start.json", self.run / "telemetry/partial-end.json",
                          Path(checkpoint), Path(prior["review_path"]), Path(blocked["source_manifest"])]
        if rotation:
            artifact_paths.extend((Path(args["capsule_path"]), Path(next_capsule), Path(source)))
        for artifact in artifact_paths:
            original = artifact.read_bytes()
            for content in (original + b" ", None):
                if content is None:
                    artifact.unlink()
                else:
                    artifact.write_bytes(content)
                with self.subTest(artifact=artifact.name, missing=content is None), self.assertRaises((ValueError, OSError)):
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-start.json"),
                                              event="phase-start", repair_recovery_path=recovery, **retry)
                artifact.write_bytes(original)
        original_recovery = Path(recovery).read_text()
        for field, invalid in (("finding_ids", ["foreign"]), ("author_agent_id", "foreign"),
                               ("before_fingerprint", "foreign"), ("retry_phase_id", "foreign")):
            altered = json.loads(original_recovery)
            altered[field] = invalid
            Path(recovery).write_text(json.dumps(altered))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "declaration mismatch"):
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-start.json"),
                                          event="phase-start", repair_recovery_path=recovery, **retry)
        Path(recovery).write_text(original_recovery)
        original_checkpoint = Path(checkpoint).read_bytes()
        Path(checkpoint).write_text("{}")
        self.assertIn("checkpoint", workflow.review_fix_next(
            self.contract, "api", next_capsule, blocked_phase_id="partial", retry_phase_id="retry")["blocker"]["message"].lower())
        Path(checkpoint).write_bytes(original_checkpoint)
        Path(checkpoint).unlink()
        self.assertEqual("blocked", workflow.review_fix_next(
            self.contract, "api", next_capsule, blocked_phase_id="partial", retry_phase_id="retry")["status"])
        Path(checkpoint).write_bytes(original_checkpoint)
        phase_command = ["python3", "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                         "--repo", "api", "--phase-id", "retry", "--phase", "review-fix", "--event",
                         "phase-start", "--agent-id", retry["agent_id"], "--action", "review-fix", "--round", "1",
                         "--previous-state-path", str(blocked_path), "--previous-state-sha256", workflow.sha(blocked_path),
                         "--repair-recovery-path", recovery, "--out", str(self.run / "telemetry/retry-start.json")]
        if next_capsule:
            phase_command.extend(["--capsule-path", next_capsule])
        attempts = [subprocess.Popen(phase_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    for _ in range(2)]
        results = []
        for process in attempts:
            output, error = process.communicate()
            results.append((process.returncode, output, error))
        self.assertEqual([0, 1], sorted(result[0] for result in results), results)
        self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
        self.assertEqual("open", workflow.review_budget_status(self.contract, "api")["reserved_phase_status"])
        self.assertEqual(workflow.review_budget_status(self.contract, "api")["remaining_passes"],
                         workflow.digest(self.contract, "api")["review_budget"]["remaining"])
        with self.assertRaisesRegex(ValueError, "pending repo partial repair reserves"):
            workflow.slice_transition(self.contract, "api", "slice-a", str(self.run / "schedule.json"),
                                      str(self.run / "slice-request.json"), str(self.run / "slice-state.json"))
        successor = {**self.c, "run_id": "successor"}
        with self.assertRaisesRegex(ValueError, "unsettled partial repair"):
            workflow.GateFixLineage(successor, "api").audit(self.contract, set())
        with self.assertRaisesRegex(ValueError, "reserves"):
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/other-start.json"),
                                      event="phase-start", **{**retry, "phase_id": "other"})
        with self.assertRaisesRegex(ValueError, "reserves"):
            self.move("blocked", reason="cannot bypass reservation")
        if failed_retry:
            missing_result = workflow.review_fix_next(self.contract, "api", retry_phase_id="retry-2",
                                                      failed_retry_phase_id="retry")
            self.assertEqual("blocked", missing_result["status"])
            self.assertFalse((self.run / "telemetry/retry-2-start.json").exists())
            retry_checkpoint = self.save("retry-failed-applied.json", self.artifact(
                round=1, applied=[], failed=[{"id": "api-1", "reason": "check unavailable"}], skipped=[]))
            retry_author = "retry-author" if rotation else "original-1"
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-end.json"),
                                      event="phase-end", status="blocked", end_reason="unknown",
                                      checkpoint_path=retry_checkpoint, **{**retry, "agent_id": retry_author})
            inspected = workflow.inspect_failed_repo_retry(
                self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                self.run / "telemetry/retry-start.json")
            self.assertEqual(retry_author, inspected["author_agent_id"])
            self.assertEqual(["api-1"], inspected["finding_ids"])
            continuation_capsule = None
            if rotation:
                capsule_source = self.capture("failed-retry-capsule-source.json")
                continuation_capsule = self.save("failed-retry-capsule.json", self.artifact(
                    written_by=retry_author, source_fingerprint=state.checked_manifest(capsule_source)["fingerprint"],
                    manifest_path=capsule_source))
            continuation = workflow.prepare_repo_retry_continuation(
                self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                "retry", "retry-2", continuation_capsule)
            self.assertEqual("retry", continuation["failed_phase_id"])
            self.assertEqual("retry-2", continuation["retry_phase_id"])
            self.assertEqual(["api-1"], continuation["finding_ids"])
            budget = workflow.review_budget_status(self.contract, "api")
            with patch.object(workflow, "review_budget_status",
                              return_value={**budget, "used_passes": budget["limit"]}):
                with self.assertRaisesRegex(ValueError, "exceeds budget"):
                    workflow.prepare_repo_retry_continuation(
                        self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                        "retry", "retry-2", continuation_capsule)
            with self.assertRaisesRegex(ValueError, "already used"):
                workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry", "partial", continuation_capsule)
            self.source.write_text("unobserved drift\n")
            with self.assertRaisesRegex(ValueError, "differs from blocked state"):
                workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry", "retry-2", continuation_capsule)
            self.source.write_text("partial\n")
            retry_end = self.run / "telemetry/retry-end.json"
            original_end = retry_end.read_bytes()
            for failed_status in ("failed", "interrupted"):
                altered_end = json.loads(original_end)
                altered_end["status"] = failed_status
                retry_end.write_text(json.dumps(altered_end))
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            retry_end.write_bytes(original_end)
            for field, altered in (("agent_id", retry["agent_id"] if rotation else "foreign"), ("status", "passed"),
                                   ("previous_state_sha256", "0" * 64)):
                invalid = json.loads(original_end)
                invalid[field] = altered
                retry_end.write_text(json.dumps(invalid))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    workflow.inspect_failed_repo_retry(
                        self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                        self.run / "telemetry/retry-start.json")
            invalid = json.loads(original_end)
            invalid["repair_source"]["manifest"]["fingerprint"] = "0" * 64
            retry_end.write_text(json.dumps(invalid))
            with self.assertRaisesRegex(ValueError, "source observation mismatch"):
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            retry_end.write_bytes(original_end)
            saved_retry_checkpoint = Path(retry_checkpoint).read_bytes()
            Path(retry_checkpoint).write_text("{}")
            with self.assertRaisesRegex(ValueError, "checkpoint seal mismatch"):
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            Path(retry_checkpoint).write_bytes(saved_retry_checkpoint)
            self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
            self.assertEqual("blocked", workflow.review_budget_status(self.contract, "api")["reserved_phase_status"])
            self.assertEqual("blocked", workflow.digest(self.contract, "api")["review_budget"]["reserved_phase_status"])
            retry_end = self.run / "telemetry/retry-end.json"
            saved_retry_end = retry_end.read_bytes()
            invalid_retry_end = json.loads(saved_retry_end)
            invalid_retry_end["start_sha256"] = "0" * 64
            retry_end.write_text(json.dumps(invalid_retry_end))
            with self.assertRaisesRegex(ValueError, "Invalid reserved retry phase end"):
                workflow.review_budget_status(self.contract, "api")
            self.assertEqual("failed", workflow.digest(self.contract, "api")["checks"]["budget"])
            retry_end.write_bytes(saved_retry_end)
            blocked_retry = workflow.review_fix_next(self.contract, "api", next_capsule,
                blocked_phase_id="partial", retry_phase_id="another-retry")
            self.assertEqual("blocked", blocked_retry["status"])
            retry_start = self.run / "telemetry/retry-start.json"
            saved_start = retry_start.read_bytes()
            retry_start.unlink()
            with self.assertRaisesRegex(ValueError, "Retry phase start is missing"):
                workflow.review_budget_status(self.contract, "api")
            retry_start.write_bytes(saved_start)
            if race_retry:
                commands = []
                for identifier in ("race-1", "race-2"):
                    decision = workflow.review_fix_next(self.contract, "api", retry_phase_id=identifier,
                                                        failed_retry_phase_id="retry")
                    self.assertEqual("ready", decision["status"], decision)
                    declaration_path = self.save(f"{identifier}-recovery.json", decision["recovery"])
                    command = [sys.executable, "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                               "--repo", "api", "--phase-id", identifier, "--phase", "review-fix",
                               "--event", "phase-start", "--agent-id", retry_author, "--action", "review-fix",
                               "--round", "1", "--previous-state-path", str(blocked_path),
                               "--previous-state-sha256", workflow.sha(blocked_path),
                               "--repair-recovery-path", declaration_path,
                               "--out", str(self.run / f"telemetry/{identifier}-start.json")]
                    commands.append(command)
                processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                             for command in commands]
                outcomes = []
                for process in processes:
                    output, error = process.communicate()
                    outcomes.append((process.returncode, output, error))
                self.assertEqual([0, 1], sorted(item[0] for item in outcomes), outcomes)
                return
            if rotation:
                prepared = workflow.review_fix_next(self.contract, "api", continuation_capsule,
                                                    retry_phase_id="retry-2", failed_retry_phase_id="retry")
                self.assertEqual("ready", prepared["status"], prepared)
                continuation_path = self.save("rotated-retry-recovery.json", prepared["recovery"])
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-start.json"), event="phase-start",
                    repair_recovery_path=continuation_path, **{**retry, "phase_id": "retry-2",
                    "agent_id": retry_author, "capsule_path": continuation_capsule})
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-end.json"), event="phase-end",
                    status="blocked", end_reason="unknown", checkpoint_path=retry_checkpoint,
                    **{**retry, "phase_id": "retry-2", "agent_id": "next-author",
                       "capsule_path": continuation_capsule})
                later_source = self.capture("later-capsule-source.json")
                later_capsule = self.save("later-capsule.json", self.artifact(
                    written_by="next-author", source_fingerprint=state.checked_manifest(later_source)["fingerprint"],
                    manifest_path=later_source))
                later = workflow.review_fix_next(self.contract, "api", later_capsule,
                                                 retry_phase_id="retry-3", failed_retry_phase_id="retry-2")
                self.assertEqual("ready", later["status"], later)
                self.assertEqual("next-author", later["recovery"]["author_agent_id"])
            if repeated_retry:
                prepared = workflow.review_fix_next(self.contract, "api", retry_phase_id="retry-2",
                                                    failed_retry_phase_id="retry")
                self.assertEqual("ready", prepared["status"], prepared)
                self.assertEqual(continuation, prepared["recovery"])
                declaration_path = self.save("retry-2-recovery.json", continuation)
                second_start = workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-start.json"), event="phase-start",
                    repair_recovery_path=declaration_path, **{**retry, "phase_id": "retry-2"})
                context = workflow.repo_retry_evidence_context(
                    self.contract, workflow.contract(self.contract), "api", "retry-2", "api-1")
                self.assertEqual(workflow.sha(self.run / "telemetry/retry-2-start.json"),
                                 context["retry_start_sha256"])
                self.assertEqual("static" if static_retry else "empirical", context["verification_kind"])
                evidence_phase = "checker" if static_retry else "requirement-check"
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-start.json"),
                    phase_id="proof", phase=evidence_phase, event="phase-start", repo="api",
                    recovery_phase_id="retry-2", finding_id="api-1")
                with self.assertRaisesRegex(ValueError, "not part"):
                    workflow.repo_retry_evidence_context(
                        self.contract, workflow.contract(self.contract), "api", "retry-2", "foreign")
                self.source.write_text("changed during proof\n")
                with self.assertRaisesRegex(ValueError, "source differs"):
                    workflow.repo_retry_evidence_context(
                        self.contract, workflow.contract(self.contract), "api", "retry-2", "api-1")
                with self.assertRaisesRegex(ValueError, "source differs"):
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-end.json"),
                        phase_id="proof", phase=evidence_phase, event="phase-end", repo="api",
                        status="passed", checkpoint_path=retry_checkpoint,
                        recovery_phase_id="retry-2", finding_id="api-1")
                self.source.write_text("partial\n")
                observation = state.load(self.evidence("api-1", kind="static" if static_retry else "empirical",
                                                        producer="checker" if static_retry else "orchestrator"))
                Path(observation["artifact_paths"][0]).write_text("new observation for retry-2\n")
                observation["recovery_observation_phase_id"] = "proof"
                if static_retry:
                    observation["sites"] = ["source.txt:1"]
                observation_path = self.save("proof-observation.json", observation)
                proof_end = workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-end.json"),
                    phase_id="proof", phase=evidence_phase, event="phase-end", repo="api",
                    status="passed", checkpoint_path=observation_path,
                    agent_id="checker-1" if static_retry else None,
                    recovery_phase_id="retry-2", finding_id="api-1")
                self.assertEqual(workflow.sha(observation_path), proof_end["checkpoint_sha256"])
                observed_paths = workflow.repo_retry_observation_paths(
                    workflow.contract(self.contract), "api", observation, "api-1",
                    self.run / "telemetry/retry-2-start.json")
                self.assertIn(str(Path(observation_path).resolve()), observed_paths)
                field = "assertion" if static_retry else "command"
                wrong_observation = {**observation, field: "different"}
                with self.assertRaisesRegex(ValueError, f"differs: {field}"):
                    workflow.repo_retry_observation_paths(
                        workflow.contract(self.contract), "api", wrong_observation, "api-1",
                        self.run / "telemetry/retry-2-start.json")
                argv_path = self.save("recovery-check-argv.json", [sys.executable, "-c", "print('verified')"])
                check_dir = self.run / "recovery-check"
                if not static_retry:
                    forged_check = subprocess.run(
                        [sys.executable, "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                         "--repo", "api", "--phase-id", "forged", "--phase", "requirement-check",
                         "--event", "phase-start", "--recovery-phase-id", "retry-2", "--finding-id", "api-1",
                         "--out", str(self.run / "telemetry/forged-start.json")], capture_output=True, text=True)
                    self.assertNotEqual(0, forged_check.returncode)
                    self.assertIn("must run through the runner", forged_check.stderr)
                    run_check = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                     "recovery-evidence", "--contract", self.contract, "--repo", "api",
                     "--recovery-phase-id", "retry-2", "--finding-id", "api-1",
                     "--phase-id", "recovery-check", "--argv-json", argv_path,
                     "--out-dir", str(check_dir), "--assertion", "output verified",
                     "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, run_check.returncode, run_check.stderr)
                    evidence_input = state.load(check_dir / "evidence-input.json")
                    prepared = workflow.record_evidence_record(self.contract, "api", evidence_input,
                                                                str(self.run / "recovery-check-evidence.json"))
                    self.assertEqual(workflow.sha(self.run / "telemetry/retry-2-start.json"),
                                     prepared["repo_repair_start_sha256"])
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-2-end.json"),
                    event="phase-end", status="failed", end_reason="unknown", checkpoint_path=retry_checkpoint,
                    **{**retry, "phase_id": "retry-2"})
                status = workflow.review_budget_status(self.contract, "api")
                self.assertEqual("retry-2", status["reserved_phase_id"])
                self.assertEqual("failed", status["reserved_phase_status"])
                competing = {**continuation, "retry_phase_id": "retry-fork"}
                competing_path = self.save("retry-fork-recovery.json", competing)
                competing_start = copy.deepcopy(second_start)
                competing_start["phase_id"] = "retry-fork"
                competing_start["repair_recovery_path"] = competing_path
                competing_start["repair_recovery_sha256"] = workflow.sha(competing_path)
                competing_start_path = Path(self.save("telemetry/retry-fork-start.json", competing_start))
                with self.assertRaisesRegex(ValueError, "Competing reserved retry continuations"):
                    workflow.review_budget_status(self.contract, "api")
                competing_start_path.unlink()
                next_retry = workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry-2", "retry-3")
                self.assertEqual("retry-2", next_retry["failed_phase_id"])
                self.assertIn(str(retry_end.resolve()), next_retry["artifact_hashes"])
                third_recovery = self.save("retry-3-recovery.json", next_retry)
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-3-start.json"), event="phase-start",
                    repair_recovery_path=third_recovery, **{**retry, "phase_id": "retry-3"})
                third_check = self.run / "recovery-check-3"
                if static_retry:
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/recovery-check-3-start.json"),
                        phase_id="recovery-check-3", phase="checker", event="phase-start", repo="api",
                        recovery_phase_id="retry-3", finding_id="api-1")
                    third_observation = state.load(self.evidence("api-1", kind="static", producer="checker"))
                    Path(third_observation["artifact_paths"][0]).write_text("new observation for retry-3\n")
                    third_observation.update(recovery_observation_phase_id="recovery-check-3", sites=["source.txt:1"])
                    third_observation_path = self.save("third-inspection.json", third_observation)
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/recovery-check-3-end.json"),
                        phase_id="recovery-check-3", phase="checker", event="phase-end", repo="api",
                        status="passed", agent_id="checker-2", checkpoint_path=third_observation_path,
                        recovery_phase_id="retry-3", finding_id="api-1")
                    checker_end_path = self.run / "telemetry/recovery-check-3-end.json"
                    saved_checker_end = checker_end_path.read_bytes()
                    invalid_checker_end = json.loads(saved_checker_end)
                    invalid_checker_end["agent_id"] = "original-1"
                    checker_end_path.write_text(json.dumps(invalid_checker_end))
                    with self.assertRaisesRegex(ValueError, "independent"):
                        workflow.record_evidence_record(self.contract, "api", third_observation,
                                                        str(self.run / "wrong-checker-proof.json"))
                    checker_end_path.write_bytes(saved_checker_end)
                    evidence_input = third_observation
                else:
                    stale_dir = self.run / "recovery-check-stale"
                    stale_check = subprocess.run(
                        [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                         "recovery-evidence", "--contract", self.contract, "--repo", "api",
                         "--recovery-phase-id", "retry-3", "--finding-id", "api-1",
                         "--phase-id", "recovery-check-stale", "--argv-json", argv_path,
                         "--out-dir", str(stale_dir), "--assertion", "old output",
                         "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, stale_check.returncode, stale_check.stderr)
                    identical_output = state.load(stale_dir / "evidence-input.json")
                    workflow.record_evidence_record(self.contract, "api", identical_output,
                                                    str(self.run / "identical-output-evidence.json"))
                    copied_input = {**identical_output, "artifact_paths": [str(check_dir / "execution.log")]}
                    with self.assertRaisesRegex(ValueError, "differs: artifact_paths"):
                        workflow.record_evidence_record(self.contract, "api", copied_input,
                                                        str(self.run / "stale-evidence.json"))
                    argv_path = self.save("recovery-check-3-argv.json", [sys.executable, "-c", "print('verified 3')"])
                    run_check = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                     "recovery-evidence", "--contract", self.contract, "--repo", "api",
                     "--recovery-phase-id", "retry-3", "--finding-id", "api-1",
                     "--phase-id", "recovery-check-3", "--argv-json", argv_path,
                     "--out-dir", str(third_check), "--assertion", "output verified",
                     "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, run_check.returncode, run_check.stderr)
                    evidence_input = state.load(third_check / "evidence-input.json")
                third_proof = str(self.run / "retry-3-proof.json")
                workflow.record_evidence_record(self.contract, "api", evidence_input, third_proof)
                result_file = self.save("retry-3-applied.json", self.artifact(
                    round=1, applied=[{"id": "api-1", "verified": "checked",
                    "verification_kind": "static" if static_retry else "empirical",
                    "evidence_paths": [third_proof]}], failed=[], skipped=[]))
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-3-end.json"),
                    event="phase-end", status="passed", checkpoint_path=result_file,
                    **{**retry, "phase_id": "retry-3"})
                value = workflow.contract(self.contract)
                events = workflow.history(self.run / "api")
                paths, author, record = workflow.validate_repo_partial_retry(
                    self.contract, value, "api", events, third_recovery, "retry-3",
                    workflow.event_manifest(value, "api", events[-1][2]), result_file)
                self.assertEqual("original-1", author)
                self.assertEqual("retry-2", record["failed_phase_id"])
                self.assertIn(str(retry_end.resolve()), paths)
                original = retry_end.read_bytes()
                retry_end.write_bytes(original + b" ")
                with self.assertRaises((ValueError, OSError)):
                    workflow.validate_repo_partial_retry(
                        self.contract, value, "api", events, third_recovery, "retry-3",
                        workflow.event_manifest(value, "api", events[-1][2]), result_file)
                retry_end.write_bytes(original)
                settled = self.move("edited-unverified", action="review-fix", repair_phase_id="retry-3",
                                    repo_repair_recovery_path=third_recovery, applied_path=result_file)
                self.assertEqual(1, settled["review_fix_count"])
                self.assertEqual(1, workflow.validate_history(self.contract, "api")["review_fix_count"])
                self.assertNotIn("reserved_passes", workflow.review_budget_status(self.contract, "api"))
                workflow.GateFixLineage(successor, "api").audit(Path(self.contract), set())
                audit = workflow.validate_history(self.contract, "api")
                successor["budget_continuity"] = [{
                    "repo": "api", "work_item": "work-1", "source_contract_path": self.contract,
                    "source_contract_sha256": workflow.sha(self.contract), "source_state_path": audit["state_path"],
                    "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"]}]
                workflow.reserve_predecessors(successor, self.root / "successor/contract.json", "f" * 64,
                                              successor, audit_only=True, direct_only=True)
                with self.assertRaises((ValueError, OSError)):
                    workflow.complete(self.contract, str(self.run / "completion.json"))
                with self.assertRaisesRegex(ValueError, "fresh repo pre-review"):
                    self.move("pre-review-passed", pre_review_evidence_paths=blocked["pre_review_evidence_paths"])
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
                dispositions = [{"id": "api-1", "status": "resolved", "reason": "checked",
                                 "evidence_paths": [third_proof]}]
                self.move("reviewed", review_path=self.review(dispositions=dispositions))
                self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
                assessment = self.save("repeated-retry-assessment.json", self.artifact(
                    producer="orchestrator", requirements_match=True, criteria=[{
                        "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                        "reason": "scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
                self.move("verified", assessment_path=assessment)
                self.assertEqual("verified", workflow.validate_history(self.contract, "api")["latest_status"])
                workflow.complete(self.contract, str(self.run / "completion.json"))
                certificate = state.load(self.run / "completion.json")
                self.assertEqual(1, certificate["repos"]["api"]["review_budget"]["used_passes"])
            return
        if not evidence_only:
            self.source.write_text("fixed\n")
        handoff = ({"capsule_handoff": {"capsule_path": next_capsule, "new_agent_id": "retry-author"}}
                   if rotation else {})
        unbound_proof = self.evidence("fix.ac-1")
        proof = state.load(unbound_proof)
        proof["claims"] = [{"id": "api-1", "assertion": "correct output"}]
        self.save(str(Path(unbound_proof).relative_to(self.run)), proof)
        unbound_applied = self.save("retry-unbound-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [unbound_proof]}], failed=[], skipped=[]))
        with self.assertRaisesRegex(ValueError, "not bound to the retry"):
            workflow.validate_repo_finding_freshness(workflow.contract(self.contract), state.load(unbound_applied),
                self.run / "telemetry/retry-start.json", datetime.now(timezone.utc).isoformat())
        proof_path = str(self.run / "retry-finding-proof.json")
        workflow.record_evidence_record(self.contract, "api", proof, proof_path)
        applied = self.save("retry-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [unbound_proof if unbound_evidence else proof_path]}], failed=[], skipped=[]))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-end.json"),
                                  event="phase-end", status="passed", checkpoint_path=applied,
                                  **{**retry, "agent_id": "retry-author" if rotation else "original-1"})
        incomplete = self.save("retry-incomplete.json", self.artifact(round=1, applied=[],
                               failed=[{"id": "api-1", "reason": "not verified"}], skipped=[]))
        with self.assertRaisesRegex(ValueError, "checkpoint does not bind"):
            self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                      repo_repair_recovery_path=recovery, applied_path=incomplete, **handoff)
        with self.assertRaisesRegex(ValueError, "checkpoint does not bind"):
            self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                      repo_repair_recovery_path=recovery, applied_path=unbound_applied, **handoff)
        if unbound_evidence:
            with self.assertRaisesRegex(ValueError, "not bound to the retry"):
                self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                          repo_repair_recovery_path=recovery, applied_path=applied, **handoff)
            with self.assertRaisesRegex(ValueError, "reserves"):
                self.move("verified", assessment_path=str(self.run / "absent.json"))
            return
        request = self.save("retry-transition.json", {"status": "edited-unverified", "action": "review-fix",
            "repair_phase_id": "retry", "repo_repair_recovery_path": recovery, "applied_path": applied,
            "source_manifest": self.capture("retry-final-source.json"), "scope_path": self.scope,
            "baseline_dir": str(self.base), **handoff})
        output = self.run / "api" / f"state-{len(workflow.history(self.run / 'api')) + 1}.json"
        cli = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                              "--repo", "api", "--file", request, "--out", str(output)],
                             capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        event = state.load(output)
        self.assertEqual(1, event["review_fix_count"])
        if rotation:
            with self.assertRaisesRegex(ValueError, "already consumed"):
                workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api",
                    args["capsule_path"], workflow.history(self.run / "api"), "original-1",
                    prior["source_fingerprint"], require_local_manifest=True)
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["review_fix_count"])
        self.assertNotIn("reserved_passes", workflow.review_budget_status(self.contract, "api"))
        for path in (Path(applied), self.run / "telemetry/retry-start.json", self.run / "telemetry/retry-end.json"):
            original = path.read_bytes()
            for content in (original + b" ", None):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                with self.subTest(path=path.name, missing=content is None), self.assertRaises((ValueError, OSError)):
                    workflow.validate_history(self.contract, "api")
                path.write_bytes(original)
        self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", next_capsule,
                         blocked_phase_id="partial", retry_phase_id="retry")["status"])
        original_recovery = Path(recovery).read_bytes()
        Path(recovery).write_text("{}")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")
        Path(recovery).write_bytes(original_recovery)
        with self.assertRaisesRegex(ValueError, "fresh repo pre-review"):
            self.move("pre-review-passed", pre_review_evidence_paths=blocked["pre_review_evidence_paths"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        dispositions = [{"id": "api-1", "status": "resolved", "reason": "checked",
                         "evidence_paths": [proof_path]}]
        self.move("reviewed", review_path=self.review(dispositions=dispositions))
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("retry-assessment.json", self.artifact(producer="orchestrator",
            requirements_match=True, criteria=[{"criterion_id": "fix.ac-1", "implementation": "met",
            "verification": "verified", "reason": "scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        audit = workflow.validate_history(self.contract, "api")
        self.assertEqual("verified", audit["latest_status"])
        successor = {**self.c, "run_id": "successor", "budget_continuity": [{
            "repo": "api", "work_item": "work-1", "source_contract_path": self.contract,
            "source_contract_sha256": workflow.sha(self.contract), "source_state_path": audit["state_path"],
            "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"]}]}
        workflow.reserve_predecessors(successor, self.root / "successor/contract.json", "f" * 64,
                                      successor, audit_only=True, direct_only=True)

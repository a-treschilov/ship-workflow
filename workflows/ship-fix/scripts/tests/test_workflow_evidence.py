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

class WorkflowEvidenceTests(LifecycleFixture, unittest.TestCase):
    def test_extend_seals_enforces_read_exclusions(self):
        private = self.repo / "private"
        private.write_text("secret")
        value = {**self.c, "read_excludes": {"api": ["private"]}}
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.extend_seals(value, {}, [str(private)], None)

    def test_evidence_proof_rejects_manifest_swapped_into_excluded_path(self):
        protected = self.run / "private"
        protected.mkdir()
        evidence = self.evidence("fix.ac-1")
        record = state.load(evidence)
        manifest = Path(record["after_manifest"])
        secret = protected / "manifest.json"
        secret.write_bytes(manifest.read_bytes())
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        guard_path = workflow._artifact_access.guard_path
        swapped = False

        def swap_after_guard(path, policy, **kwargs):
            nonlocal swapped
            result = guard_path(path, policy, **kwargs)
            if Path(path) == manifest and not swapped:
                manifest.unlink()
                manifest.symlink_to(secret)
                swapped = True
            return result

        with patch.object(workflow._artifact_access, "guard_path", side_effect=swap_after_guard):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.proof(value, "api", evidence, state.load(self.initial), "fix.ac-1")
        self.assertTrue(swapped)

    def test_evidence_proof_rejects_excluded_file_swapped_after_validation(self):
        protected = self.run / "private"
        protected.mkdir()
        secret = protected / "evidence.json"
        secret.write_text('{}')
        evidence = self.run / "evidence.json"
        evidence.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        absolute_file = workflow._artifact_access.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == evidence:
                evidence.unlink()
                evidence.symlink_to(secret)
            return result

        with patch.object(workflow._artifact_access, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.proof(value, "api", str(evidence), state.load(self.initial), "fix.ac-1")

    def test_slice_matrix_does_not_read_excluded_evidence(self):
        protected = self.repo / "private"
        protected.mkdir()
        evidence = protected / "evidence.json"
        evidence.write_text('{"status":"passed"}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        matrix = self.save("excluded-matrix.json", self.artifact(rows=[{
            "criterion_id": "fix.ac-1", "part": "part", "status": "unverified", "assertion": "checked",
            "reason": "pending review", "evidence_paths": [str(evidence)]
        }]))
        value = workflow.contract(self.contract)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.slice_matrix(value, "api", self.slice_item("a", ["source.txt"]), matrix,
                                  state.load(self.initial))

    def test_ship_contract_with_exclusions_and_deliverables_keeps_contract_path(self):
        plan = self.root / 'plan.md'
        plan.write_text('approved requirement')
        snapshot = self.run / 'approved-plan.md'
        snapshot.write_bytes(plan.read_bytes())
        self.c.update(workflow='ship', plan_path=str(plan), approved_snapshot=str(snapshot),
                      plan_sha256=workflow.sha(plan), read_excludes={'api': ['private']},
                      deliverables={'api': [{'id': 'document', 'path': str(self.root / 'output.md'),
                                             'criterion_ids': ['fix.ac-1']}]})
        self.save('contract.json', self.c)
        self.assertEqual('ship', workflow.contract(self.contract)['workflow'])

    def test_slice_history_checks_repeated_seals_once_and_rechecks_freshness(self):
        prior = self.root / "prior-slice"
        directory = prior / "api/slices/s1"
        directory.mkdir(parents=True)
        source = prior / "contract.json"
        source.write_text(json.dumps({"schema_version": 2, "workflow": "fix", "run_id": prior.name,
                                      "repos": ["api"], "repo_paths": {"api": str(self.repo)}}))
        proof = prior / "proof.txt"
        proof.write_text("proof")
        base = {"schema_version": 2, "run_id": prior.name, "repo": "api", "slice_id": "s1",
                "review_fix_count": 0, "artifact_hashes": {str(source): workflow.sha(source),
                                                            str(proof): workflow.sha(proof)}}
        statuses = ["implemented", "pre-review-passed", "reviewed", "accepted"]
        statuses += ["edited-unverified", "pre-review-passed", "reviewed", "accepted"] * 9
        for index, status in enumerate(statuses, 1):
            (directory / f"state-{index}.json").write_text(json.dumps({**base, "status": status}))
        original_sha = workflow.guarded_sha
        proof_reads = []
        def count_sha(path, value):
            if Path(path) == proof:
                proof_reads.append(path)
            return original_sha(path, value)
        with patch.object(workflow, "guarded_sha", side_effect=count_sha):
            workflow.audit_slice_history(source, "api", "s1")
        self.assertEqual(2, len(proof_reads))
        conflicting = directory / "state-2.json"
        saved = conflicting.read_text()
        event = json.loads(saved)
        event["artifact_hashes"][str(proof)] = "0" * 64
        conflicting.write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "Conflicting immutable artifact seals"):
            workflow.audit_slice_history(source, "api", "s1")
        conflicting.write_text(saved)
        proof_reads.clear()
        def change_after_first_observation(path, value):
            digest = count_sha(path, value)
            if Path(path) == proof and len(proof_reads) == 1:
                proof.write_text("changed")
            return digest
        with patch.object(workflow, "guarded_sha", side_effect=change_after_first_observation):
            with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
                workflow.audit_slice_history(source, "api", "s1")

    def test_repo_history_rechecks_cached_seals_before_returning(self):
        self.ready()
        self.implement()
        event = workflow.history(self.run / "api")[-1][2]
        proof = next(Path(path) for path in event["artifact_hashes"] if path.endswith(".log"))
        original = workflow.guarded_sha
        observations = []
        def change_after_first_read(path, value):
            digest = original(path, value)
            if Path(path) == proof:
                observations.append(path)
                if len(observations) == 1:
                    proof.write_text("changed during audit")
            return digest
        with patch.object(workflow, "guarded_sha", side_effect=change_after_first_read):
            with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
                workflow.validate_history(self.contract, "api")

    def test_cross_repo_proof_honors_dependency_exclusions(self):
        web = self.root / "web"
        web.mkdir()
        subprocess.run(["git", "init", "-q", str(web)], check=True)
        (web / "source.txt").write_text("tracked")
        subprocess.run(["git", "-C", str(web), "add", "source.txt"], check=True)
        (web / "generated").mkdir()
        (web / "generated/output.txt").write_text("ignored output")
        dependency = self.save("web-manifest.json", state.capture(web, ["source.txt"], ["generated"]))
        self.save("web/state-1.json", {"status": "initialized", "source_scope": ["source.txt"],
                                       "excludes": ["generated"]})
        value = copy.deepcopy(self.c)
        value["repos"].append("web")
        value["repo_paths"]["web"] = str(web)
        value["criteria"][0]["repos"].append("web")
        value["_contract_path"] = self.contract
        record_path = self.evidence("fix.ac-1")
        record = state.load(record_path)
        record["dependency_manifests"] = {"web": dependency}
        self.save(str(Path(record_path).relative_to(self.run)), record)
        workflow.proof(value, "api", record_path, state.checked_manifest(record["after_manifest"]), "fix.ac-1")
        del value["_contract_path"]
        with self.assertRaisesRegex(ValueError, "source states differ"):
            workflow.proof(value, "api", record_path, state.checked_manifest(record["after_manifest"]), "fix.ac-1")

    def test_gate_evidence_correction_preserves_history(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        original = self.evidence("gate.tests")
        self.move("gates-passed", gate_evidence_paths=[original])
        replacement = self.evidence("gate.tests")
        with self.assertRaisesRegex(ValueError, "gate correction reason"):
            self.move("gates-passed", gate_evidence_paths=[replacement])
        with self.assertRaisesRegex(ValueError, "replacement evidence"):
            self.move("gates-passed", gate_evidence_paths=[original], gate_correction_reason="wrong metadata")
        corrected = self.move("gates-passed", gate_evidence_paths=[replacement],
                              gate_correction_reason="correct metadata")
        self.assertEqual([replacement], corrected["gate_evidence_paths"])
        self.assertIn(original, corrected["artifact_hashes"])
        self.assertIn(replacement, corrected["artifact_hashes"])
        self.assertEqual(0, corrected["review_fix_count"])

    def test_wrong_evidence_kind_producer_repo_and_hash(self):
        initial = state.checked_manifest(self.initial)
        for changes, message in [({"kind": "static"}, "kind"), ({"producer": "implementer"}, "independently"),
                                 ({"repo": "other"}, "run/repo"), ({"run_id": "other"}, "run/repo"),
                                 ({"artifact_hashes": {}}, "hashes")]:
            p = self.evidence("gate.tests", source=self.initial)
            record = state.load(p)
            record.update(changes)
            self.save(Path(p).name, record)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                workflow.proof(self.c, "api", p, initial, "gate.tests", "orchestrator")

    def test_missing_gate_and_matrix_cannot_pass(self):
        self.ready()
        bad = self.save("bad-matrix.json", self.artifact(criteria=[]))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.move("implemented", matrix_path=bad)
        self.implement()
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "Missing check"):
            self.move("gates-passed", gate_evidence_paths=[])

    def test_all_required_gate_evidence_is_needed_for_completion(self):
        argv = [sys.executable, "-I", "-B", "-c", "print('verified')"]
        self.c["required_gates"]["api"] = [
            {"id": "gate.tests", "kind": "empirical", "argv": argv, "verification": "exit zero"},
            {"id": "gate.legacy", "kind": "empirical", "command": shlex.join(argv), "verification": "exit zero"},
        ]
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        output = self.run / "gate-output"
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
            "gates", "--contract", self.contract, "--repo", "api", "--scope", self.scope,
            "--out-dir", str(output), "--phase-id", "mixed"], capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("gate.legacy: unsupported", result.stdout)
        first = str(output / "gate.tests-record.json")
        request = self.save("incomplete-gates.json", {"status": "gates-passed",
            "source_manifest": self.capture("gate-source.json"), "scope_path": self.scope,
            "baseline_dir": str(self.base), "gate_evidence_paths": [first]})
        next_state = self.run / "api" / f"state-{len(workflow.history(self.run / 'api')) + 1}.json"
        transition = [sys.executable, "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                      "--repo", "api", "--file", request, "--out", str(next_state)]
        result = subprocess.run(transition, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Missing check: gate.legacy", result.stderr)
        certificate = self.run / "completion.json"
        complete = [sys.executable, "-I", "-B", str(SCRIPT), "complete", "--contract", self.contract,
                    "--out", str(certificate)]
        result = subprocess.run(complete, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Repo not verified", result.stderr)
        self.assertFalse(certificate.exists())
        before = self.capture("legacy-before.json")
        executed = subprocess.run(argv, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(0, executed.returncode)
        log = self.run / "legacy.log"
        log.write_text(executed.stdout + executed.stderr)
        after = self.capture("legacy-after.json")
        evidence_input = self.save("legacy-input.json", {"kind": "empirical", "status": "passed",
            "producer": "orchestrator", "command": shlex.join(argv), "exit_code": executed.returncode,
            "environment": "fixture", "data_scope": "fixture", "before_manifest": before,
            "after_manifest": after, "artifact_paths": [str(log)],
            "claims": [{"id": "gate.legacy", "assertion": "command exited zero"}]})
        second = str(self.run / "legacy-record.json")
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "record-evidence", "--contract",
            self.contract, "--repo", "api", "--file", evidence_input, "--out", second], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        complete_request = state.load(request)
        complete_request["gate_evidence_paths"].append(second)
        complete_request_path = self.save("complete-gates.json", complete_request)
        transition[transition.index("--file") + 1] = complete_request_path
        result = subprocess.run(transition, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        result = subprocess.run(complete, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("completed", state.load(certificate)["status"])

    def test_review_fix_rounds_proof_and_counters(self):
        self.ready()
        self.implement()

        def finding(identifier):
            return {"id": identifier, "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                    "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                    "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                    "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}

        def source_proof(identifier, name):
            proof_path = self.evidence("fix.ac-1")
            proof = state.load(proof_path)
            proof["claims"] = [{"id": identifier, "assertion": "observable fix verified"}]
            proof["artifact_paths"].append(str(self.source))
            proof["artifact_hashes"] = workflow.seal_files(
                [proof["before_manifest"], proof["after_manifest"], *proof["artifact_paths"]]
            )
            return self.save(name, proof)

        first_finding = finding("api-1")
        self.move("needs-fix", review_path=self.review([first_finding]))
        self.source.write_text("fixed round one\n")
        first_proof = source_proof("api-1", "round-1-source-proof.json")
        first_applied = self.save("round-1-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [first_proof]}], failed=[], skipped=[]))
        phase = ({"repair_phase_id": self.repair_pair(action="review-fix")}
                 if self.c.get("telemetry_policy") else {})
        event = self.move("edited-unverified", action="review-fix", applied_path=first_applied, **phase)
        self.assertEqual(1, event["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

        second_finding = finding("api-2")
        round_two_review = self.review(
            [second_finding],
            [{"id": "api-1", "status": "resolved", "reason": "round-one fix checked",
              "evidence_paths": [first_proof]}]
        )
        self.move("needs-fix", review_path=round_two_review)
        self.source.write_text("fixed round two\n")
        second_proof = source_proof("api-2", "round-2-source-proof.json")
        second_applied = self.save("round-2-applied.json", self.artifact(round=2, applied=[{
            "id": "api-2", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [second_proof]}], failed=[], skipped=[]))
        phase = ({"repair_phase_id": self.repair_pair("repair-round-2", action="review-fix")}
                 if self.c.get("telemetry_policy") else {})
        event = self.move("edited-unverified", action="review-fix", applied_path=second_applied, **phase)
        self.assertEqual(2, event["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        with self.assertRaisesRegex(ValueError, "Stale review fingerprint"):
            self.move("reviewed", review_path=round_two_review)

        r = self.review(dispositions=[{"id": "api-2", "status": "resolved", "reason": "round-two fix checked",
                                      "evidence_paths": [second_proof]}])
        event = self.move("reviewed", review_path=r)
        self.assertEqual(3, event["latest_review_round"])
        self.assertEqual(2, event["review_fix_count"])
        self.assertTrue(Path(first_proof).is_file())
        self.assertTrue(Path(second_proof).is_file())

    def test_digest_full_run_revalidates_evidence(self):
        self.ready()
        self.implement()
        self.verify()
        result = workflow.digest(self.contract, "api")
        self.assertEqual("ok", result["status"], result.get("errors"))
        self.assertEqual("verified", result["current_status"])
        self.assertIn("edited-unverified", result["next_transitions"])
        self.assertEqual([], result["remaining_findings"])
        self.assertEqual("passed", result["checks"]["evidence"])
        self.assertEqual("empty", result["checks"]["findings"])
        self.assertTrue(result["artifacts"]["state"])
        self.assertGreater(result["artifacts"]["sealed_count"], 0)

    def test_record_evidence_from_flags_matches_file_mode(self):
        self.ready()
        source = self.capture("flags-source.json")
        log = self.run / "flags.log"
        log.write_text("assert expected output\n")
        out = self.run / "flags-evidence.json"
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence",
                   "--contract", self.contract, "--repo", "api",
                   "--claim-id", "env.runtime", "--claim-assertion", "mount inspected",
                   "--kind", "static", "--producer", "orchestrator", "--status", "passed",
                   "--assertion", "runtime mount inspected",
                   "--environment", "fixture", "--data-scope", "null",
                   "--before-manifest", source, "--after-manifest", source,
                   "--artifact", str(log), "--out", str(out)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        record = state.load(out)
        self.assertEqual("env.runtime", record["criterion_id"])
        self.assertEqual([{"id": "env.runtime", "assertion": "mount inspected"}], record["claims"])
        self.assertIn(str(log), record["artifact_hashes"])

    def test_record_evidence_batch_writes_all_records(self):
        records = [self.batch_entry("a", "fix.ac-1"), self.batch_entry("b", "gate.tests"),
                   self.batch_entry("c", "early.tests")]
        results, ok = workflow.record_evidence_batch(self.contract, records)
        self.assertTrue(ok)
        self.assertEqual(["ok", "ok", "ok"], [r["status"] for r in results])
        for entry in records:
            self.assertTrue(Path(entry["out"]).is_file())
            self.assertEqual(entry["claim_id"], state.load(entry["out"])["criterion_id"])

    def test_record_evidence_batch_reports_invalid_without_losing_valid(self):
        good_a = self.batch_entry("a", "fix.ac-1")
        bad = {"repo": "unknown", "out": str(self.run / "batch-bad-record.json"),
               "claim_id": "bad", "claim_assertion": "x", "kind": "static", "producer": "orchestrator",
               "status": "passed", "assertion": "x", "environment": "fixture", "data_scope": "null"}
        good_c = self.batch_entry("c", "early.tests")
        results, ok = workflow.record_evidence_batch(self.contract, [good_a, bad, good_c])
        self.assertFalse(ok)
        failed = [r for r in results if r["status"] == "failed"]
        self.assertEqual(1, len(failed))
        self.assertIn("Unknown evidence repo", failed[0]["error"])
        self.assertEqual(bad["out"], failed[0]["path"])
        self.assertTrue(Path(good_a["out"]).is_file())
        self.assertTrue(Path(good_c["out"]).is_file())
        self.assertFalse(Path(bad["out"]).is_file())

    def test_record_evidence_batch_cli_writes_and_returns_error(self):
        good = self.batch_entry("a", "fix.ac-1")
        bad = {"repo": "unknown", "out": str(self.run / "batch-bad-record.json"),
               "claim_id": "bad", "claim_assertion": "x", "kind": "static", "producer": "orchestrator",
               "status": "passed", "assertion": "x", "environment": "fixture", "data_scope": "null"}
        batch = self.run / "batch.json"
        batch.write_text(json.dumps([good, bad]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed"], [r["status"] for r in json.loads(result.stdout)])
        self.assertTrue(Path(good["out"]).is_file())
        self.assertFalse(Path(bad["out"]).is_file())

    def test_record_evidence_batch_cli_reports_non_object_input_file(self):
        invalid = self.run / "invalid-evidence.json"
        good = self.batch_entry("after-invalid", "fix.ac-1")
        batch = self.run / "invalid-evidence-batch.json"
        invalid.write_text("null")
        batch.write_text(json.dumps([
            {"repo": "api", "out": str(self.run / "invalid-record.json"), "file": str(invalid)}, good
        ]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        results = json.loads(result.stdout)
        self.assertEqual(["failed", "ok"], [row["status"] for row in results])
        self.assertIn("Evidence input must be an object", results[0]["error"])
        self.assertTrue(Path(good["out"]).is_file())

    def test_record_evidence_batch_does_not_read_excluded_input_file(self):
        protected = self.repo / "private"
        protected.mkdir()
        source = protected / "evidence.json"
        source.write_text('{}')
        self.c["inherited_read_policy"] = {"repo_paths": {"prior": str(self.repo)},
                                            "read_excludes": {"prior": ["private"]}}
        self.save("contract.json", self.c)
        entry = {"repo": "api", "out": str(self.run / "excluded-record.json"), "file": str(source)}
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(source, Path(path), "Excluded evidence input was read")
            return load(path, *args, **kwargs)

        with patch.object(state, "load", side_effect=guarded_load):
            results, ok = workflow.record_evidence_batch(self.contract, [entry])
        self.assertFalse(ok)
        self.assertIn("read_excludes", results[0]["error"])
        self.assertFalse(Path(entry["out"]).exists())

    def test_record_evidence_batch_cli_reads_allowed_files_with_exclusions(self):
        (self.repo / "private").mkdir()
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        source = self.evidence("fix.ac-1")
        output = self.run / "allowed-record.json"
        batch = self.run / "allowed-batch.json"
        batch.write_text(json.dumps([{"repo": "api", "out": str(output), "file": source}]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("fix.ac-1", state.load(output)["criterion_id"])

    def test_record_evidence_batch_cli_rejects_excluded_batch_file(self):
        protected = self.repo / "private"
        protected.mkdir()
        batch = protected / "batch.json"
        batch.write_text("not JSON")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("read_excludes", result.stderr)
        self.assertEqual("", result.stdout)

    def test_record_evidence_batch_duplicate_output_reports_failure(self):
        first = self.batch_entry("duplicate-a", "fix.ac-1")
        duplicate = {**self.batch_entry("duplicate-b", "gate.tests"), "out": first["out"]}
        last = self.batch_entry("duplicate-c", "early.tests")
        batch = self.run / "duplicate-batch.json"
        batch.write_text(json.dumps([first, duplicate, last]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed", "ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("fix.ac-1", state.load(first["out"])["criterion_id"])
        self.assertTrue(Path(last["out"]).is_file())

    def test_record_evidence_batch_publication_failure_stops_when_requested(self):
        records = [self.batch_entry("race-a", "fix.ac-1"), self.batch_entry("race-b", "gate.tests")]
        with patch.object(state, "write_once", side_effect=FileExistsError("output appeared")):
            results, ok = workflow.record_evidence_batch(self.contract, records, stop_on_fail=True)
        self.assertFalse(ok)
        self.assertEqual(["failed"], [row["status"] for row in results])
        self.assertFalse(Path(records[1]["out"]).exists())

    def test_record_evidence_batch_duplicate_stops_before_later_records(self):
        first = self.batch_entry("stop-a", "fix.ac-1")
        duplicate = {**self.batch_entry("stop-b", "gate.tests"), "out": first["out"]}
        last = self.batch_entry("stop-c", "early.tests")
        batch = self.run / "stop-batch.json"
        batch.write_text(json.dumps([first, duplicate, last]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch), "--stop-on-fail"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed"], [row["status"] for row in json.loads(result.stdout)])
        self.assertTrue(Path(first["out"]).is_file())
        self.assertFalse(Path(last["out"]).exists())

    def test_record_evidence_batch_continues_after_publication_conflict(self):
        first = self.batch_entry("conflict-a", "fix.ac-1")
        second = self.batch_entry("conflict-b", "gate.tests")
        batch = self.run / "conflict-batch.json"
        batch.write_text(json.dumps([first, second]))
        runner = """
import os, runpy, sys
target = sys.argv.pop(1)
real_link = os.link
def conflicting_link(source, destination, **kwargs):
    if destination == target:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=kwargs['dst_dir_fd'])
        with os.fdopen(fd, 'w') as handle:
            handle.write('existing')
    return real_link(source, destination, **kwargs)
os.link = conflicting_link
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        command = ["python3", "-I", "-B", "-c", runner, Path(first["out"]).name, str(SCRIPT),
                   "record-evidence", "--contract", self.contract, "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(["failed", "ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("existing", Path(first["out"]).read_text())
        self.assertEqual("gate.tests", state.load(second["out"])["criterion_id"])

    def test_run_local_seals_reject_mutable_documents_outside_run_dir(self):
        value = workflow.contract(self.contract)
        outside = self.root / "stage-status.md"
        outside.write_text("status: implemented\n")
        inside = self.run / "handoff.md"
        inside.write_text("sealed\n")
        workflow.require_run_local(value, self.run, [str(inside), str(self.source)])
        with self.assertRaisesRegex(ValueError, "outside the run directory"):
            workflow.require_run_local(value, self.run, [str(outside)])
        self.c["telemetry_policy"] = {"repair_phase_required": False, "run_local_seals": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_repo_partial_review_fix_repeated_retry_static_proof(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, repeated_retry=True, static_retry=True)

    def test_repo_partial_review_fix_rejects_unbound_finding_proof(self):
        self.exercise_repo_partial_review_fix(evidence_only=True, unbound_evidence=True)

    def test_gate_fix_audits_aliased_failure_proof_paths(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        proof_path = Path(self.evidence("gate.tests", status="failed"))
        failure_path = f"{proof_path.parent}/./{proof_path.name}"
        proof = state.load(proof_path)
        log_path = Path(proof["artifact_paths"][0])
        aliased_log = f"{log_path.parent}/./{log_path.name}"
        proof["artifact_paths"] = [aliased_log]
        proof["artifact_hashes"][aliased_log] = proof["artifact_hashes"].pop(str(log_path))
        proof_path.write_text(json.dumps(proof))
        self.source.write_text("gate repair with an aliased proof path")
        result = self.move("edited-unverified", action="gate-fix", gate_failure_path=failure_path)
        self.assertEqual(1, result["gate_fix_count"])
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["gate_fix_budget"]["current_used_attempts"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

    def test_cross_repo_evidence_invalidated_by_producer_change(self):
        producer = self.root / "producer"
        producer.mkdir()
        source = producer / "producer.txt"
        source.write_text("api-v1")
        manifest = self.save("producer-source.json", state.capture(producer, ["producer.txt"]))
        self.c["repos"].append("sdk")
        self.c["repos"] = ["sdk", "api"]
        self.c["repo_paths"]["sdk"] = str(producer)
        self.c["criteria"][0]["repos"].append("sdk")
        self.c["criteria"][0]["assessment_repo"] = "api"
        p = self.evidence("fix.ac-1", source=self.initial)
        record = state.load(p)
        with self.assertRaisesRegex(ValueError, "Missing cross-repo source binding"):
            workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")
        record["dependency_manifests"] = {"sdk": manifest}
        self.save(Path(p).name, record)
        workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")
        source.write_text("api-v2")
        with self.assertRaisesRegex(ValueError, "Stale"):
            workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")

    def test_claimed_verified_matrix_requires_current_proof(self):
        self.ready()
        self.source.write_text("after")
        p = self.evidence("fix.ac-1", source=self.initial)
        m = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "null result",
            "status": "verified", "reason": "claimed proof", "evidence_paths": [p]}]))
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.move("implemented", matrix_path=m)

    def test_unverified_matrix_still_checks_supplied_evidence(self):
        evidence = self.evidence("fix.ac-1")
        record = state.load(evidence)
        record["data_scope"] = "wrong scope"
        self.save(Path(evidence).name, record)
        matrix_path = self.save("unverified-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "result",
            "status": "unverified", "reason": "pending", "evidence_paths": [evidence]}]))
        with self.assertRaisesRegex(ValueError, "Wrong evidence data_scope"):
            workflow.matrix(self.c, "api", matrix_path, state.checked_manifest(self.initial))
        record["data_scope"] = "null"
        self.save(Path(evidence).name, record)
        workflow.matrix(self.c, "api", matrix_path, state.checked_manifest(self.initial))

    def test_deliverable_snapshot_detects_unpublished_or_changed_file(self):
        published = self.root / "report.txt"
        published.write_text("first")
        self.c["deliverables"] = {"api": [{"id": "report", "path": str(published),
                                              "criterion_ids": ["fix.ac-1"]}]}
        self.save("contract.json", self.c)
        manifest = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshots/1"))
        value = workflow.contract(self.contract)
        workflow.validate_deliverables(value, "api", manifest)
        published.write_text("second")
        with self.assertRaisesRegex(ValueError, "differs"):
            workflow.validate_deliverables(value, "api", manifest)
        second = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshots/2"))
        workflow.validate_deliverables(value, "api", second)
        self.assertTrue(Path(manifest).is_file())

    def test_check_input_snapshots_detect_change(self):
        input_file = self.root / "input.txt"
        input_file.write_text("original")
        paths = workflow.snapshot_inputs([str(input_file)], self.run / "input-snapshot", self.repo, [])
        workflow.check_inputs_unchanged(paths)
        input_file.write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed during execution"):
            workflow.check_inputs_unchanged(paths)

    def test_store_rejects_traversal_links_exclusions_and_mid_read_swap(self):
        path = self.external_delivery()
        outside = self.root / "outside.txt"
        outside.write_bytes(b"outside")
        entry = self.c["deliverables"]["api"][0]
        entry["path"] = str(path.parent) + "/../outside.txt"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "traversal"):
            workflow.contract(self.contract)
        entry["path"] = str(path)
        self.save("contract.json", self.c)
        path.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "regular"):
            workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        path.unlink()
        os.link(outside, path)
        with self.assertRaisesRegex(ValueError, "one link"):
            workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        path.unlink()
        path.write_bytes(b"initial bytes")
        value = workflow.with_read_policy(workflow.contract(self.contract), [(str(path.parent), [path.name])])
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.store_file(value, str(path), "data")
        read = os.read
        replacement = path.with_suffix(".new")
        replacement.write_bytes(path.read_bytes())

        def replace_during_read(fd, size):
            if replacement.exists():
                replacement.replace(path)
            return read(fd, size)

        with patch.object(workflow.store.os, "read", side_effect=replace_during_read):
            with self.assertRaisesRegex(ValueError, "changed while reading"):
                workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        self.assertFalse((self.run / "snapshot").exists())

    def test_submission_collects_multiple_bad_evidence_paths(self):
        matrix_path = self.save("bad-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "result",
            "status": "unverified", "reason": "pending", "evidence_paths": ["relative", "also-relative"]}]))
        errors = workflow.submission_evidence_errors(self.c, "api", matrix_path,
                                                       state.checked_manifest(self.initial), "criteria")
        self.assertEqual(len(errors), 2)

    def test_packet_and_record_evidence_cli(self):
        self.ready()
        self.source.write_text("after")
        self.save("scope.json", ["source.txt"])
        packet = self.run / "api/packet-1"
        command = ["python3", "-I", "-B", str(SCRIPT), "packet", "--contract", self.contract,
                   "--repo", "api", "--scope", self.scope, "--baseline", str(self.base), "--out", str(packet)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("source.txt", state.load(packet / "index.json")["changed_since_review"])
        self.assertTrue(state.load(packet / "delta.json")["changes"])
        evidence = self.evidence("fix.ac-1")
        output = self.run / "recorded-proof.json"
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--repo", "api", "--file", evidence, "--out", str(output)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        record = state.load(output)
        self.assertEqual(2, record["schema_version"])
        self.assertTrue(record["artifact_hashes"])

    def test_policy_seals_reuse_and_identity_override(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        self.source.write_text("repair")
        event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        for suffix in ("start", "end"):
            self.assertIn(str(self.run / f"telemetry/{identifier}-{suffix}.json"), event["artifact_hashes"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "already used"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        with self.assertRaisesRegex(ValueError, "current request repair_phase_id"):
            self.move("edited-unverified", action="plan-gap")
        with self.assertRaisesRegex(ValueError, "original implementer"):
            self.move("edited-unverified", action="plan-gap", original_agent_id="other")
        path = self.run / f"telemetry/{identifier}-end.json"
        path.write_text(path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="new")

    def test_policy_original_identity_is_sealed_and_checked_against_origin(self):
        self.policy_reviewed()
        events = workflow.history(self.run / "api")
        original_path = next(path for _, path, event in events if event["status"] == "implemented")
        self.assertIn(str(original_path), events[-1][2]["artifact_hashes"])
        previous_path = events[-1][1]
        record = state.load(previous_path)
        record["original_agent_id"] = "other-agent"
        self.save(str(previous_path.relative_to(self.run)), record)
        identifier = self.repair_pair(start_changes={"agent_id": "other-agent"})
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        original_path.write_text(original_path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_review_fix_preserves_authoritative_finding_proof(self):
        self.enable_policy()
        self.test_review_fix_rounds_proof_and_counters()


if __name__ == "__main__":
    unittest.main()

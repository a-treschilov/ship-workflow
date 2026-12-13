"""Validate untrusted setup proposals against caller-owned authorization and scope."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[2] / "lib" / "autonomous_proposal.py"
spec = importlib.util.spec_from_file_location("test_autonomous_proposal", MODULE)
proposal_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proposal_module)
PUBLICATION = MODULE.with_name("autonomous_publication.py")
publication_spec = importlib.util.spec_from_file_location("test_autonomous_publication", PUBLICATION)
publication = importlib.util.module_from_spec(publication_spec)
publication_spec.loader.exec_module(publication)
SETUP = MODULE.with_name("autonomous_setup.py")
setup_spec = importlib.util.spec_from_file_location("test_proposal_setup", SETUP)
setup = importlib.util.module_from_spec(setup_spec)
setup_spec.loader.exec_module(setup)
PREPARE = MODULE.with_name("autonomous_prepare.py")
prepare_spec = importlib.util.spec_from_file_location("test_autonomous_prepare", PREPARE)
prepare = importlib.util.module_from_spec(prepare_spec)
prepare_spec.loader.exec_module(prepare)
CONTEXT = MODULE.with_name("autonomous_context.py")
context_spec = importlib.util.spec_from_file_location("test_autonomous_context", CONTEXT)
context_module = importlib.util.module_from_spec(context_spec)
context_spec.loader.exec_module(context_module)
STATE = MODULE.parent.parent / "scripts/ship_state.py"


class AutonomousProposalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "app"
        self.repo.mkdir()
        (self.repo / "source.py").write_text("source\n")
        self.plan = b"# Approved plan\nImplement the scoped behavior.\n"
        self.plan_path = self.root / "plans/approved.md"
        self.plan_path.parent.mkdir()
        self.plan_path.write_bytes(self.plan)
        self.run = self.root / "plans/.ship-runs/run-1"
        self.repos = [{"id": "app", "path": str(self.repo)}]
        self.rubrics = {"app": ["logic", "security"]}
        self.proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(self.plan).hexdigest(),
            "contract": {"criteria": [{"id": "ac-1", "mandatory": True, "repos": ["app"], "kind": "static",
                "requirement": "Implement behavior", "source": "approved plan", "verification": "inspect source",
                "environment": "fixture", "data_scope": "synthetic"}],
                "required_gates": {"app": [{"id": "gate.static", "kind": "static", "verification": "inspect"}]},
                "pre_review_checks": {"app": [{"id": "early.static", "kind": "static", "verification": "inspect"}]},
                "preflight_checks": {"app": [{"id": "env.static", "kind": "static", "verification": "inspect"}]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"app": "stable-item"}},
            "scopes": {"app": {"scope": [], "source_scope": ["source.py"], "excludes": []}}}

    def compile(self, proposal=None, **kwargs):
        args = dict(project_root=str(self.root), run_dir=str(self.run), workflow="ship", original_request="Implement approved plan",
                    authorization="Run the approved plan autonomously", approved_at="2026-01-01T00:00:00Z",
                    repositories=self.repos, rubrics=self.rubrics,
                    read_policy={"read_excludes": {}, "inherited_read_policy": None}, proposal=proposal or self.proposal,
                    plan_path=str(self.plan_path), approved_plan=self.plan)
        args.update(kwargs)
        return proposal_module.compile_candidate(**args)

    def test_candidate_uses_caller_identity_policy_and_exact_plan(self):
        candidate = self.compile()
        contract = candidate["contract"]
        self.assertEqual(self.repos[0]["path"], contract["repo_paths"]["app"])
        self.assertEqual(self.rubrics, contract["required_passes"])
        self.assertEqual((8, 5, 3, 3, 86400), tuple(contract["autonomy"][key] for key in
            ("review_fix_limit", "slice_review_fix_limit", "gate_fix_limit", "technical_retries", "deadline_seconds")))
        self.assertEqual(2, contract["autonomy"]["preflight_recovery_retries"])
        self.assertTrue(all(contract["telemetry_policy"].values()))
        self.assertEqual(hashlib.sha256(candidate["contract_bytes"]).hexdigest(), candidate["contract_sha256"])
        self.assertEqual(contract, json.loads(candidate["contract_bytes"]))
        self.assertEqual(candidate["contract_sha256"], candidate["scope_descriptors"]["app"]["contract_sha256"])
        self.assertEqual(str(self.run / "approved-plan.md"), contract["approved_snapshot"])
        self.assertFalse(self.run.exists())

    def test_candidate_binds_caller_deadline_and_rejects_proposal_override(self):
        from datetime import datetime, timedelta, timezone
        deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        candidate = self.compile(deadline_at=deadline)
        self.assertEqual(deadline, candidate["contract"]["autonomy_deadline_at"])
        altered = copy.deepcopy(self.proposal)
        altered["contract"]["autonomy_deadline_at"] = deadline
        with self.assertRaisesRegex(ValueError, "caller-owned"):
            self.compile(proposal=altered, deadline_at=deadline)
        with self.assertRaisesRegex(ValueError, "next 24 hours"):
            self.compile(deadline_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat())

    def test_related_handoff_run_cannot_drop_new_proof_policies(self):
        current = {"repo_handoffs": [{"producer": "a", "consumer": "b"}],
                   "telemetry_policy": {"agent_handoff_binding_required": True,
                                        "local_input_binding_required": True,
                                        "agent_deliverable_binding_required": True}}
        old = copy.deepcopy(current)
        old["telemetry_policy"] = {}
        self.assertNotEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))
        current.pop("repo_handoffs")
        old.pop("repo_handoffs")
        self.assertEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))

    def test_related_run_ignores_cross_checker_policy_only_without_cross_criteria(self):
        current = {"criteria": [{"id": "local", "repos": ["a"]}],
                   "telemetry_policy": {"cross_repo_checker_binding_required": True}}
        old = copy.deepcopy(current)
        old["telemetry_policy"] = {}
        self.assertEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))
        current["criteria"].append({"id": "shared", "repos": ["a", "b"], "assessment_repo": "b"})
        old["criteria"] = copy.deepcopy(current["criteria"])
        self.assertNotEqual(prepare.existing.semantic_contract(current), prepare.existing.semantic_contract(old))

    def test_proposal_cannot_replace_user_authorization_or_runtime_policy(self):
        for field in ("autonomy", "repo_paths", "workflow", "telemetry_policy", "plan_sha256", "required_passes", "read_excludes"):
            with self.subTest(field=field):
                candidate = copy.deepcopy(self.proposal)
                candidate["contract"][field] = {}
                with self.assertRaisesRegex(ValueError, "caller-owned"):
                    self.compile(candidate)
        with self.assertRaisesRegex(ValueError, "future"):
            self.compile(approved_at="9999-01-01T00:00:00Z")

    def test_changed_plan_missing_repository_and_unsafe_scope_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "approved input bytes"):
            self.compile(approved_plan=self.plan + b"changed")
        candidate = copy.deepcopy(self.proposal)
        candidate["contract"]["criteria"][0]["repos"] = []
        with self.assertRaisesRegex(ValueError, "mandatory criterion"):
            self.compile(candidate)
        candidate = copy.deepcopy(self.proposal)
        candidate["scopes"]["app"]["source_scope"] = ["../outside"]
        with self.assertRaises(ValueError):
            self.compile(candidate)

    def test_explicit_read_exclusions_apply_to_plan_and_scope(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.py").write_text("private")
        candidate = copy.deepcopy(self.proposal)
        policy = {"read_excludes": {"app": ["private"]}, "inherited_read_policy": None}
        candidate["scopes"]["app"]["source_scope"] = ["private/secret.py"]
        with self.assertRaises(ValueError):
            self.compile(candidate, read_policy=policy)
        candidate["scopes"]["app"]["source_scope"] = ["source.py"]
        with self.assertRaises(ValueError):
            self.compile(candidate, plan_path=str(private / "secret.py"), read_policy=policy)

    def test_fix_binds_exact_original_request(self):
        candidate = copy.deepcopy(self.proposal)
        text = "Fix the original behavior"
        candidate["source_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        result = self.compile(candidate, workflow="fix", run_dir=str(self.root / "plans/.fix-runs/run-2"),
                              original_request=text, plan_path=None, approved_plan=None)
        self.assertEqual("fix", result["contract"]["workflow"])
        self.assertEqual(text, result["description"])
        self.assertNotIn("plan_path", result["contract"])

    def test_new_fix_cannot_silently_drop_declared_scenario_probes(self):
        candidate = copy.deepcopy(self.proposal)
        text = "Fix the original behavior"
        candidate["source_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        candidate["contract"]["acceptance"] = {"mode": "improvement", "scenario_probes": {}}
        with self.assertRaisesRegex(ValueError, "Scenario probes require scenario-probe mode"):
            self.compile(candidate, workflow="fix", run_dir=str(self.root / "plans/.fix-runs/run-2"),
                         original_request=text, plan_path=None, approved_plan=None)

    def test_multiple_authorized_repositories_cannot_be_silently_dropped(self):
        other = self.root / "other"
        other.mkdir()
        repos = [*self.repos, {"id": "other", "path": str(other)}]
        rubrics = {**self.rubrics, "other": ["logic"]}
        with self.assertRaises(ValueError):
            self.compile(repositories=repos, rubrics=rubrics)
        candidate = copy.deepcopy(self.proposal)
        candidate["scopes"]["other"] = {"scope": [], "source_scope": ["other.py"], "excludes": []}
        candidate["contract"]["criteria"].append({"id": "other-ac", "mandatory": True, "repos": ["other"]})
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            candidate["contract"][group]["other"] = []
        candidate["contract"]["budget_work_items"]["other"] = "other-work-item"
        result = self.compile(candidate, repositories=repos, rubrics=rubrics)
        self.assertEqual(["app", "other"], result["contract"]["repos"])
        self.assertEqual({"app", "other"}, set(result["scope_descriptors"]))

    def test_aliases_cannot_create_two_repository_identities(self):
        alias = self.root / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        repos = [*self.repos, {"id": "other", "path": str(alias)}]
        rubrics = {**self.rubrics, "other": ["logic"]}
        candidate = copy.deepcopy(self.proposal)
        candidate["scopes"]["other"] = {"scope": [], "source_scope": ["source.py"], "excludes": []}
        candidate["contract"]["criteria"].append({"id": "other-ac", "mandatory": True, "repos": ["other"]})
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            candidate["contract"][group]["other"] = []
        candidate["contract"]["budget_work_items"]["other"] = "other-work-item"
        with self.assertRaisesRegex(ValueError, "distinct existing directories"):
            self.compile(candidate, repositories=repos, rubrics=rubrics)

    def init(self, candidate, *, marker=True):
        args = [sys.executable, "-I", "-B", str(STATE), "init-run", "--run-dir", str(self.run), "--workflow", "ship",
                "--repo", "app", "--description", candidate["description"], "--plan-path", str(self.plan_path), "--session-id", ""]
        if marker:
            args += ["--autonomy-bootstrap-sha256", candidate["bootstrap_sha256"]]
        result = subprocess.run(args, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_candidate_publication_is_idempotent_and_preserves_exact_plan(self):
        candidate = self.compile()
        self.init(candidate)
        result = publication.publish_candidate(self.root, self.run, candidate)
        self.assertEqual("prepared", result["status"])
        self.assertEqual(self.plan, (self.run / "approved-plan.md").read_bytes())
        self.assertEqual(candidate["contract_bytes"], (self.run / "contract.json").read_bytes())
        self.assertEqual(result, publication.publish_candidate(self.root, self.run, candidate))
        self.plan_path.write_bytes(self.plan + b"changed")
        with self.assertRaisesRegex(ValueError, "Approved plan changed"):
            publication.publish_candidate(self.root, self.run, candidate)
        self.assertEqual(self.plan, (self.run / "approved-plan.md").read_bytes())

    def test_publication_rejects_an_unrelated_run_and_changed_candidate(self):
        candidate = self.compile()
        self.init(candidate, marker=False)
        with self.assertRaisesRegex(ValueError, "metadata does not bind"):
            publication.publish_candidate(self.root, self.run, candidate)
        self.assertFalse((self.run / "contract.json").exists())
        changed = dict(candidate)
        changed["contract_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "changed after compilation"):
            publication.publish_candidate(self.root, self.run, changed)

    def test_interrupted_candidate_publication_reuses_existing_artifacts(self):
        candidate = self.compile()
        self.init(candidate)
        real = publication.publish_once
        def interrupt_contract(path, payload, policies):
            if Path(path).name == "contract.json":
                raise OSError("interrupted before contract")
            return real(path, payload, policies)
        with patch.object(publication, "publish_once", side_effect=interrupt_contract):
            with self.assertRaisesRegex(OSError, "before contract"):
                publication.publish_candidate(self.root, self.run, candidate)
        snapshot = (self.run / "approved-plan.md").read_bytes()
        self.assertEqual("prepared", publication.publish_candidate(self.root, self.run, candidate)["status"])
        self.assertEqual(snapshot, (self.run / "approved-plan.md").read_bytes())

    def test_plan_changed_during_publication_does_not_freeze_contract(self):
        candidate = self.compile()
        self.init(candidate)
        real = publication.publish_once
        def mutate_after_snapshot(path, payload, policies):
            real(path, payload, policies)
            if Path(path).name == "approved-plan.md":
                self.plan_path.write_bytes(self.plan + b"changed")
        with patch.object(publication, "publish_once", side_effect=mutate_after_snapshot):
            with self.assertRaisesRegex(ValueError, "Approved plan changed"):
                publication.publish_candidate(self.root, self.run, candidate)
        self.assertFalse((self.run / "contract.json").exists())
        self.assertEqual(self.plan, (self.run / "approved-plan.md").read_bytes())

    def test_missing_descriptor_is_not_recreated_after_work_started(self):
        candidate = self.compile()
        self.init(candidate)
        publication.publish_candidate(self.root, self.run, candidate)
        descriptor = self.run / "inputs" / ("autonomy-scope-" + publication.state.digest("app") + ".json")
        descriptor.unlink()
        (self.run / "activity-started.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "after work started"):
            publication.publish_candidate(self.root, self.run, candidate)
        self.assertFalse(descriptor.exists())

    def test_existing_candidate_is_only_checked_after_work_started(self):
        candidate = self.compile()
        self.init(candidate)
        publication.publish_candidate(self.root, self.run, candidate)
        (self.run / "activity-started.json").write_text("{}")
        with patch.object(publication, "publish_once", side_effect=AssertionError("unexpected write")):
            self.assertEqual("prepared", publication.publish_candidate(self.root, self.run, candidate)["status"])

    def test_published_candidate_initializes_with_audited_bootstrap_binding(self):
        candidate = self.compile()
        self.init(candidate)
        publication.publish_candidate(self.root, self.run, candidate)
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        result = setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable, verify_models=False)
        self.assertEqual("initialized", result["status"])
        history = setup.workflow.history(self.run / "app")
        event = history[-1][2]
        self.assertEqual(candidate["bootstrap_sha256"], event["autonomy_bootstrap_sha256"])
        self.assertEqual("valid", setup.workflow.validate_history(str(self.run / "contract.json"), "app")["status"])
        binding = self.run / "inputs/autonomy-bootstrap.json"
        binding.write_bytes(binding.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            setup.workflow.validate_history(str(self.run / "contract.json"), "app")

    def test_changed_bootstrap_binding_cannot_initialize(self):
        candidate = self.compile()
        self.init(candidate)
        publication.publish_candidate(self.root, self.run, candidate)
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        binding = self.run / "inputs/autonomy-bootstrap.json"
        altered = json.loads(binding.read_text())
        altered["description"] = "Different request"
        binding.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "binding differs"):
            setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable, verify_models=False)
        self.assertFalse((self.run / "app/state-1.json").exists())

    def test_changed_published_scope_cannot_initialize(self):
        candidate = self.compile()
        self.init(candidate)
        publication.publish_candidate(self.root, self.run, candidate)
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        descriptor = self.run / "inputs" / ("autonomy-scope-" + publication.state.digest("app") + ".json")
        changed = json.loads(descriptor.read_text())
        changed["source_scope"].append("unexpected.py")
        descriptor.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "scope differs"):
            setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable, verify_models=False)
        self.assertFalse((self.run / "app/state-1.json").exists())

    def test_fix_publication_binds_original_user_request_without_plan_snapshot(self):
        proposal = copy.deepcopy(self.proposal)
        original = "Fix the original observable behavior"
        proposal["source_sha256"] = hashlib.sha256(original.encode()).hexdigest()
        proposal["contract"]["acceptance"] = {"original_scenario": "null input", "expected_behavior": "correct output",
            "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["ac-1"]}
        run = self.root / "plans/.fix-runs/fix-1"
        candidate = self.compile(proposal, workflow="fix", run_dir=str(run), original_request=original,
                                 plan_path=None, approved_plan=None)
        args = [sys.executable, "-I", "-B", str(STATE), "init-run", "--run-dir", str(run), "--workflow", "fix",
                "--repo", "app", "--description", original, "--session-id", "",
                "--autonomy-bootstrap-sha256", candidate["bootstrap_sha256"]]
        initialized = subprocess.run(args, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        result = publication.publish_candidate(self.root, run, candidate)
        self.assertEqual("prepared", result["status"])
        self.assertFalse((run / "approved-plan.md").exists())
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        self.assertEqual("initialized", setup.advance(self.root, run / "contract.json", "app", "codex", sys.executable,
                                                      verify_models=False)["status"])
        self.assertEqual("valid", setup.workflow.validate_history(str(run / "contract.json"), "app")["status"])

    def test_prepare_creates_bound_run_and_is_idempotent(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        args = (self.root, self.run, "ship", "Implement approved plan", "Run the approved plan autonomously",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        result = prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertEqual("prepared", result["status"])
        again = prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertEqual("existing-run", again["status"])
        self.assertEqual(result["contract_path"], again["contract_path"])
        contract = json.loads((self.run / "contract.json").read_text())
        self.assertEqual(["logic", "security", "coverage"], contract["required_passes"]["app"])
        self.assertEqual("initialized", setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable,
                                                      verify_models=False)["status"])
        self.assertEqual("valid", setup.workflow.validate_history(str(self.run / "contract.json"), "app")["status"])

    def test_prepare_does_not_read_proposal_inside_excluded_directory(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        private = self.repo / "private"
        private.mkdir()
        source = private / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {"app": ["private"]}, "inherited_read_policy": None}
        with self.assertRaises(ValueError):
            prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                            "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertFalse(self.run.exists())

    def test_prepare_preserves_explicit_read_exclusions(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("private")
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {"app": ["private"]}, "inherited_read_policy": None}
        result = prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                                 "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("prepared", result["status"])
        self.assertEqual({"app": ["private"]}, json.loads((self.run / "contract.json").read_text())["read_excludes"])
        self.assertEqual("initialized", setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable,
                                                      verify_models=False)["status"])
        event = setup.workflow.history(self.run / "app")[-1][2]
        source_manifest = json.loads(Path(event["source_manifest"]).read_text())
        self.assertNotIn("private/secret.txt", source_manifest["files"])

    def test_prepare_requires_authorization_before_reading_any_input(self):
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        with patch.object(prepare.state, "capture_bytes", side_effect=AssertionError("unexpected read")):
            with self.assertRaisesRegex(ValueError, "explicit autonomy authorization"):
                prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "", "2026-01-01T00:00:00Z",
                                self.repos, policy, self.root / "proposal.json", plan_path=str(self.plan_path))
        self.assertFalse(self.run.exists())

    def test_prepare_cannot_replace_the_proposal_of_an_existing_run(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path))["status"])
        original = (self.run / "contract.json").read_bytes()
        changed = copy.deepcopy(self.proposal)
        changed["contract"]["criteria"][0]["requirement"] = "Different behavior"
        source.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "Related run differs"):
            prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertEqual(original, (self.run / "contract.json").read_bytes())

    def test_prepare_rejects_invalid_contract_before_creating_run_and_allows_correction(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        invalid = copy.deepcopy(self.proposal)
        invalid["contract"]["criteria"][0].pop("environment")
        source.write_text(json.dumps(invalid))
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        with self.assertRaisesRegex(ValueError, "environment"):
            prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertFalse(self.run.exists())
        source.write_text(json.dumps(self.proposal))
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path))["status"])

    def test_auto_prepare_accepts_declared_static_checks(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path),
                                                     require_automatable_checks=True)["status"])

    def test_auto_prepare_accepts_static_preflight_with_empirical_later_checks(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        proposal = copy.deepcopy(self.proposal)
        declared_input = self.root / "static-input.txt"
        declared_input.write_text("configured input\n")
        proposal["contract"]["preflight_checks"]["app"][0]["input_paths"] = [str(declared_input)]
        store = self.root / "static-store"
        store.mkdir()
        store_input = store / "config.txt"
        store_input.write_text("stored input\n")
        info = store.stat()
        proposal["contract"]["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        proposal["contract"]["preflight_checks"]["app"][0]["input_paths"].append(str(store_input))
        proposal["contract"]["preflight_checks"]["app"][0]["external_input_stores"] = {str(store_input): "data"}
        proposal["contract"]["prerequisites"] = [{"id": "prereq.static", "repo": "app", "kind": "static",
            "verification": "Inspect the declared input", "autonomous_check": True,
            "input_paths": [str(store_input)], "external_input_stores": {str(store_input): "data"}}]
        for group in ("required_gates",):
            for check in proposal["contract"][group]["app"]:
                check["kind"] = "empirical"
                check["argv"] = [sys.executable, "-I", "-B", "-c", "print('checked')"]
        source = self.root / "proposal.json"
        source.write_text(json.dumps(proposal))
        result = prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
            "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source,
            plan_path=str(self.plan_path), require_automatable_checks=True)
        self.assertEqual("prepared", result["status"])
        recorded = json.loads((self.run / "contract.json").read_text())
        self.assertEqual("static", recorded["preflight_checks"]["app"][0]["kind"])
        self.assertEqual("static", recorded["pre_review_checks"]["app"][0]["kind"])
        self.assertEqual([str(declared_input), str(store_input)], recorded["preflight_checks"]["app"][0]["input_paths"])
        self.assertTrue(recorded["prerequisites"][0]["autonomous_check"])

    def test_precreation_validation_binds_real_plan_bytes(self):
        candidate = self.compile()
        path = str(self.run / "contract.json")
        workflow = prepare.existing.workflow
        workflow.contract(path, draft=candidate["contract"], bootstrap_source=self.plan)
        with self.assertRaisesRegex(ValueError, "bootstrap source hash mismatch"):
            workflow.contract(path, draft=candidate["contract"], bootstrap_source=b"different plan")
        self.plan_path.write_bytes(b"changed after capture")
        with self.assertRaisesRegex(ValueError, "Approved plan changed"):
            workflow.contract(path, draft=candidate["contract"], bootstrap_source=self.plan)
        self.assertFalse(self.run.exists())

    def test_archived_context_override_cannot_replace_a_live_plan(self):
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = (self.root, "ship", "Implement approved plan", self.repos, policy)
        with self.assertRaisesRegex(ValueError, "missing live plan"):
            context_module.build(*args, plan_path=str(self.plan_path), archived_source=self.plan)
        self.plan_path.unlink()
        context = context_module.build(*args, plan_path=str(self.plan_path), archived_source=self.plan)
        self.assertEqual(str(self.plan_path), context["source_path"])
        self.assertEqual(hashlib.sha256(self.plan).hexdigest(), context["source_sha256"])

    def test_missing_live_plan_without_archive_evidence_still_fails(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                        "2026-01-01T00:00:00Z", self.repos,
                        {"read_excludes": {}, "inherited_read_policy": None}, source, plan_path=str(self.plan_path))
        self.plan_path.unlink()
        with self.assertRaises((ValueError, OSError)):
            prepare.existing.workflow.contract(str(self.run / "contract.json"))

    def test_independent_repositories_require_disjoint_scope_and_no_cross_repo_contracts(self):
        second = self.root / "service"
        second.mkdir()
        (second / "service.py").write_text("source\n")
        repos = [*self.repos, {"id": "service", "path": str(second)}]
        proposal = copy.deepcopy(self.proposal)
        proposal["contract"]["independent_repos"] = True
        criterion = copy.deepcopy(proposal["contract"]["criteria"][0])
        criterion.update(id="ac-2", repos=["service"])
        proposal["contract"]["criteria"].append(criterion)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            proposal["contract"][group]["service"] = copy.deepcopy(proposal["contract"][group]["app"])
        proposal["contract"]["budget_work_items"]["service"] = "service-item"
        proposal["scopes"]["service"] = {"scope": [], "source_scope": ["service.py"], "excludes": []}
        rubrics = {"app": self.rubrics["app"], "service": ["logic"]}
        candidate = self.compile(proposal=proposal, repositories=repos, rubrics=rubrics)
        self.assertTrue(candidate["contract"]["initialize_all_repos"])
        path = str(self.run / "contract.json")
        prepare.existing.workflow.contract(path, draft=candidate["contract"], bootstrap_source=self.plan)
        crossed = copy.deepcopy(candidate["contract"])
        crossed["cross_repo_contracts"] = [{"criterion_id": "ac-1"}]
        with self.assertRaisesRegex(ValueError, "cross-repo contracts"):
            prepare.existing.workflow.contract(path, draft=crossed, bootstrap_source=self.plan)
        crossed = copy.deepcopy(candidate["contract"])
        crossed["criteria"][0]["repos"] = ["app", "service"]
        with self.assertRaisesRegex(ValueError, "cross-repo criteria"):
            prepare.existing.workflow.contract(path, draft=crossed, bootstrap_source=self.plan)
        nested = self.repo / "nested"
        nested.mkdir()
        crossed = copy.deepcopy(candidate["contract"])
        crossed["repo_paths"]["service"] = str(nested)
        with self.assertRaisesRegex(ValueError, "roots cannot overlap"):
            prepare.existing.workflow.contract(path, draft=crossed, bootstrap_source=self.plan)
        overridden = copy.deepcopy(proposal)
        overridden["contract"]["initialize_all_repos"] = False
        with self.assertRaisesRegex(ValueError, "caller-owned"):
            self.compile(proposal=overridden, repositories=repos, rubrics=rubrics)
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            for name in ("app", "service"):
                for check in proposal["contract"][group][name]:
                    check.update(kind="empirical", argv=[sys.executable, "-I", "-B", "-c", "print('checked')"])
        source = self.root / "proposal.json"
        coupled = copy.deepcopy(proposal)
        del coupled["contract"]["independent_repos"]
        source.write_text(json.dumps(coupled))
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously", "2026-01-01T00:00:00Z",
                repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        with self.assertRaisesRegex(prepare.InvalidProposal, "cross-repository build and sync"):
            prepare.prepare(*args, plan_path=str(self.plan_path), require_automatable_checks=True)
        self.assertFalse(self.run.exists())
        source.write_text(json.dumps(proposal))
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path),
                                                     require_automatable_checks=True)["status"])

    def test_handoff_requires_verified_producer_and_bound_consumer_inputs(self):
        consumer = self.root / "consumer"
        consumer.mkdir()
        repos = [*self.repos, {"id": "consumer", "path": str(consumer)}]
        producer_output = self.repo / "build.bin"
        consumer_output = consumer / "synced.bin"
        proposal = copy.deepcopy(self.proposal)
        consumer_criterion = copy.deepcopy(proposal["contract"]["criteria"][0])
        consumer_criterion.update(id="ac-consumer", repos=["consumer"], kind="empirical")
        proposal["contract"]["criteria"].append(consumer_criterion)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            proposal["contract"][group]["consumer"] = copy.deepcopy(proposal["contract"][group]["app"])
        producer_gate = {"id": "gate.build", "kind": "empirical", "verification": "build checked",
                         "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        consumer_gate = {"id": "gate.sync", "kind": "empirical", "verification": "sync checked",
                         "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"],
                         "input_paths": [str(producer_output), str(consumer_output)]}
        proposal["contract"]["required_gates"] = {"app": [producer_gate], "consumer": [consumer_gate]}
        proposal["contract"]["deliverables"] = {"app": [{"id": "package", "path": str(producer_output),
            "criterion_ids": ["ac-1"], "required_at": {"scope": "repo"}}]}
        proposal["contract"]["repo_handoffs"] = [{"producer": "app", "consumer": "consumer",
            "deliverable_id": "package", "producer_gate_id": "gate.build", "consumer_gate_id": "gate.sync",
            "consumer_criterion_id": "ac-consumer", "consumer_paths": ["synced.bin"]}]
        proposal["contract"]["budget_work_items"]["consumer"] = "consumer-item"
        proposal["scopes"]["consumer"] = {"scope": [], "source_scope": ["synced.bin"], "excludes": []}
        rubrics = {"app": self.rubrics["app"], "consumer": ["logic"]}
        candidate = self.compile(proposal=proposal, repositories=repos, rubrics=rubrics)
        path = str(self.run / "contract.json")
        prepare.existing.workflow.contract(path, draft=candidate["contract"], bootstrap_source=self.plan)
        altered = copy.deepcopy(candidate["contract"])
        altered["required_gates"]["consumer"][0]["input_paths"].pop()
        with self.assertRaisesRegex(ValueError, "every synchronized consumer path"):
            prepare.existing.workflow.contract(path, draft=altered, bootstrap_source=self.plan)
        altered = copy.deepcopy(candidate["contract"])
        altered["repo_handoffs"][0]["producer"] = "consumer"
        with self.assertRaisesRegex(ValueError, "producer must precede"):
            prepare.existing.workflow.contract(path, draft=altered, bootstrap_source=self.plan)
        altered = copy.deepcopy(proposal)
        altered["scopes"]["consumer"]["source_scope"] = ["other.bin"]
        with self.assertRaisesRegex(ValueError, "initial source scope"):
            self.compile(proposal=altered, repositories=repos, rubrics=rubrics)

    def test_prepare_same_run_with_new_timestamp_reuses_original_authorization(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        first = prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                                "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        original = (self.run / "contract.json").read_bytes()
        again = prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                                "2026-01-02T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("existing-run", again["status"])
        self.assertEqual(first["contract_path"], again["contract_path"])
        self.assertEqual(original, (self.run / "contract.json").read_bytes())

    def test_prepare_reuses_existing_deadline_instead_of_extending_it(self):
        from datetime import datetime, timedelta, timezone
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, policy, source)
        first_deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        later_deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        first = prepare.prepare(*args, plan_path=str(self.plan_path), deadline_at=first_deadline)
        again = prepare.prepare(*args, plan_path=str(self.plan_path), deadline_at=later_deadline)
        self.assertEqual("existing-run", again["status"])
        self.assertEqual(first["contract_path"], again["contract_path"])
        self.assertEqual(first_deadline, json.loads((self.run / "contract.json").read_text())["autonomy_deadline_at"])

    def test_prepare_recovers_after_init_before_any_candidate_publication(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        with patch.object(prepare.publication, "publish_candidate", side_effect=OSError("interrupted after init")):
            with self.assertRaisesRegex(OSError, "after init"):
                prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Original authorization",
                                "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        metadata = json.loads((self.run / "run.json").read_text())
        self.assertEqual("Original authorization", metadata["autonomy_bootstrap_authorization"])
        self.assertFalse((self.run / "contract.json").exists())
        result = prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Later authorization",
                                 "2026-01-02T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("prepared", result["status"])
        contract = json.loads((self.run / "contract.json").read_text())
        self.assertEqual(("Original authorization", "2026-01-01T00:00:00Z"),
                         (contract["autonomy"]["user_authorization"], contract["autonomy"]["approved_at"]))

    def test_prepare_recovers_if_scope_publication_was_interrupted_after_contract(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        args = (self.root, self.run, "ship", "Implement approved plan", "Original authorization",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        real_publish = prepare.publication.publish_once

        def interrupt_scope(path, payload, policies):
            if Path(path).name.startswith("autonomy-scope-"):
                raise OSError("interrupted before scope")
            return real_publish(path, payload, policies)

        with patch.object(prepare.publication, "publish_once", side_effect=interrupt_scope):
            with self.assertRaisesRegex(OSError, "before scope"):
                prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertTrue((self.run / "contract.json").exists())
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path))["status"])
        self.assertEqual("existing-run", prepare.prepare(*args, plan_path=str(self.plan_path))["status"])

    def test_prepare_rejects_tampered_saved_authorization_after_interruption(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = (self.root, self.run, "ship", "Implement approved plan", "Original authorization",
                "2026-01-01T00:00:00Z", self.repos, policy, source)
        with patch.object(prepare.publication, "publish_candidate", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                prepare.prepare(*args, plan_path=str(self.plan_path))
        metadata_path = self.run / "run.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["autonomy_bootstrap_authorization"] = "Different authorization"
        metadata_path.write_text(json.dumps(metadata))
        with self.assertRaises(ValueError):
            prepare.prepare(*args, plan_path=str(self.plan_path))
        self.assertFalse((self.run / "contract.json").exists())

    def test_concurrent_prepare_recovers_interrupted_publication_with_original_authorization(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        publishing = threading.Event()
        second_ready = threading.Event()
        real_publish = prepare.publication.publish_candidate
        real_run = prepare.subprocess.run

        def publish(*args):
            if not publishing.is_set():
                publishing.set()
                if not second_ready.wait(15):
                    raise TimeoutError("Second preparation did not reach rubric selection")
                raise OSError("interrupted after init")
            return real_publish(*args)

        def run(*args, **kwargs):
            result = real_run(*args, **kwargs)
            if publishing.is_set() and "review-rubric" in args[0]:
                second_ready.set()
            return result

        def invoke(authorization, approved_at):
            return prepare.prepare(self.root, self.run, "ship", "Implement approved plan", authorization,
                                   approved_at, self.repos, policy, source, plan_path=str(self.plan_path))

        with patch.object(prepare.publication, "publish_candidate", side_effect=publish), \
             patch.object(prepare.subprocess, "run", side_effect=run), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(invoke, "Original authorization", "2026-01-01T00:00:00Z")
            self.assertTrue(publishing.wait(15))
            second = pool.submit(invoke, "Later authorization", "2026-01-02T00:00:00Z")
            with self.assertRaisesRegex(OSError, "interrupted after init"):
                first.result(timeout=30)
            self.assertEqual("prepared", second.result(timeout=30)["status"])
        contract = json.loads((self.run / "contract.json").read_text())
        self.assertEqual(("Original authorization", "2026-01-01T00:00:00Z"),
                         (contract["autonomy"]["user_authorization"], contract["autonomy"]["approved_at"]))

    def test_prepare_cli_publishes_without_manual_run_or_rubric_setup(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "prepare",
                "--workflow", "ship", "--run-dir", str(self.run), "--proposal", str(source),
                "--request", "Implement approved plan", "--authorization", "Run the approved plan autonomously",
                "--approved-at", "2026-01-01T00:00:00Z", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path)]
        result = subprocess.run(argv, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("prepared", json.loads(result.stdout)["status"])
        self.assertEqual(self.plan, (self.run / "approved-plan.md").read_bytes())
        contract = json.loads((self.run / "contract.json").read_text())
        self.assertEqual(["logic", "security", "coverage"], contract["required_passes"]["app"])
        self.assertEqual(8, contract["autonomy"]["review_fix_limit"])
        self.assertEqual(0, subprocess.run(argv, cwd=self.root, capture_output=True, text=True).returncode)

    def test_proposal_context_cli_preserves_plan_bytes_and_does_not_create_run(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        plan = "# План\r\nСохранить поведение.\r\n".encode("utf-8")
        self.plan_path.write_bytes(plan)
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "proposal-context",
                "--workflow", "ship", "--request", "Implement approved plan", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path)]
        result = subprocess.run(argv, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        context = json.loads(result.stdout)
        self.assertEqual(plan, context["source_text"].encode("utf-8"))
        self.assertEqual(hashlib.sha256(plan).hexdigest(), context["proposal_skeleton"]["source_sha256"])
        self.assertEqual({"app"}, set(context["proposal_skeleton"]["scopes"]))
        self.assertEqual([], context["proposal_skeleton"]["contract"]["criteria"])
        with self.assertRaisesRegex(ValueError, "mandatory criterion"):
            self.compile(proposal=context["proposal_skeleton"], approved_plan=plan)
        prompt_result = subprocess.run(argv + ["--format", "prompt"], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, prompt_result.returncode, prompt_result.stderr)
        prompt = json.loads(prompt_result.stdout)["prompt"]
        self.assertTrue(prompt.startswith("RESULT_MODE=proposal\n"))
        self.assertEqual(context, json.loads(prompt.split("INPUTS_JSON:\n", 1)[1]))
        self.assertFalse(self.run.exists())

    def test_proposal_context_refuses_excluded_plan_and_uses_exact_fix_request(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        private = self.repo / "private"
        private.mkdir()
        plan = private / "plan.md"
        plan.write_text("secret plan")
        base = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "proposal-context",
                "--request", "Fix scenario ✓", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {"app": ["private"]}, "inherited_read_policy": None})]
        blocked = subprocess.run(base + ["--workflow", "ship", "--plan-path", str(plan)],
                                 cwd=self.root, capture_output=True, text=True)
        self.assertNotEqual(0, blocked.returncode)
        self.assertNotIn("secret plan", blocked.stdout + blocked.stderr)
        fixed = subprocess.run(base + ["--workflow", "fix"], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, fixed.returncode, fixed.stderr)
        context = json.loads(fixed.stdout)
        self.assertEqual("Fix scenario ✓", context["source_text"])
        self.assertEqual(hashlib.sha256("Fix scenario ✓".encode()).hexdigest(), context["source_sha256"])
        self.assertIsNone(context["source_path"])

    def test_planner_result_requires_observed_completion_and_original_scope(self):
        context = context_module.build(self.root, "ship", "Implement approved plan", self.repos,
                                       {"read_excludes": {}, "inherited_read_policy": None},
                                       plan_path=str(self.plan_path))

        def codex(value):
            events = [{"type": "thread.started", "thread_id": "planner-1"},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(value)}},
                      {"type": "turn.completed"}]
            return "\n".join(json.dumps(event) for event in events)

        result = context_module.planner_result("codex", codex(self.proposal), context)
        self.assertEqual(("proposed", "planner-1", self.proposal),
                         (result["status"], result["session_id"], result["proposal"]))
        blocked = context_module.planner_result("codex", codex({"status": "blocked", "reason": "Missing scope"}), context)
        self.assertEqual(("blocked", "Missing scope"), (blocked["status"], blocked["reason"]))
        for field, value in (("source_sha256", "0" * 64), ("scopes", {})):
            altered = copy.deepcopy(self.proposal)
            altered[field] = value
            with self.assertRaisesRegex(ValueError, "authorized input"):
                context_module.planner_result("codex", codex(altered), context)
        altered = copy.deepcopy(self.proposal)
        altered["contract"]["autonomy"] = {"approved_by": "user"}
        with self.assertRaisesRegex(ValueError, "caller-owned"):
            context_module.planner_result("codex", codex(altered), context)
        with self.assertRaisesRegex(ValueError, "identified final result"):
            context_module.planner_result("codex", json.dumps({"type": "turn.completed"}), context)

    def test_planner_result_rejects_claude_permission_denials(self):
        context = context_module.build(self.root, "ship", "Implement approved plan", self.repos,
                                       {"read_excludes": {}, "inherited_read_policy": None},
                                       plan_path=str(self.plan_path))
        response = {"type": "result", "session_id": "planner-2", "is_error": False,
                    "result": json.dumps(self.proposal), "permission_denials": [{"tool_name": "Read"}]}
        with self.assertRaisesRegex(ValueError, "permission denials"):
            context_module.planner_result("claude", json.dumps(response), context)

    def test_launch_rejects_missing_host_before_creating_a_run(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "launch",
                "--workflow", "ship", "--run-dir", str(self.run), "--proposal", str(source),
                "--request", "Implement approved plan", "--authorization", "Run the approved plan autonomously",
                "--approved-at", "2026-01-01T00:00:00Z", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path), "--host", "codex", "--executable", str(self.root / "missing")]
        result = subprocess.run(argv, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("missing or not executable", json.loads(result.stderr)["reason"])
        self.assertFalse(self.run.exists())

    def test_launch_rejects_executable_in_excluded_directory_before_creating_run(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        private = self.repo / "private"
        private.mkdir()
        executable = private / "host"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o700)
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "launch",
                "--workflow", "ship", "--run-dir", str(self.run), "--proposal", str(source),
                "--request", "Implement approved plan", "--authorization", "Run the approved plan autonomously",
                "--approved-at", "2026-01-01T00:00:00Z", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {"app": ["private"]}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path), "--host", "codex", "--executable", str(executable)]
        result = subprocess.run(argv, cwd=self.root, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("exclud", json.loads(result.stderr)["reason"].lower())
        self.assertFalse(self.run.exists())

    def test_prepare_fix_uses_original_request_without_a_plan_file(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        original = "Fix the original observable behavior"
        proposal = copy.deepcopy(self.proposal)
        proposal["source_sha256"] = hashlib.sha256(original.encode()).hexdigest()
        proposal["contract"]["acceptance"] = {"original_scenario": "null input", "expected_behavior": "correct output",
            "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["ac-1"]}
        source = self.root / "fix-proposal.json"
        source.write_text(json.dumps(proposal))
        run = self.root / "plans/.fix-runs/from-proposal"
        result = prepare.prepare(self.root, run, "fix", original, "Run the fix autonomously", "2026-01-01T00:00:00Z",
                                 self.repos, {"read_excludes": {}, "inherited_read_policy": None}, source)
        self.assertEqual("prepared", result["status"])
        self.assertEqual(original, json.loads((run / "run.json").read_text())["description"])
        self.assertFalse((run / "approved-plan.md").exists())
        self.assertEqual("initialized", setup.advance(self.root, run / "contract.json", "app", "codex", sys.executable,
                                                      verify_models=False)["status"])

    def test_concurrent_prepare_calls_join_the_same_bound_run(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "prepare",
                "--workflow", "ship", "--run-dir", str(self.run), "--proposal", str(source),
                "--request", "Implement approved plan", "--authorization", "Run the approved plan autonomously",
                "--approved-at", "2026-01-01T00:00:00Z", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path)]
        processes = [subprocess.Popen(argv, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(0, process.returncode, stderr)
            results.append(json.loads(stdout))
        self.assertEqual(["existing-run", "prepared"], sorted(item["status"] for item in results))
        self.assertEqual({str(self.run / "contract.json")}, {item["contract_path"] for item in results})
        self.assertEqual(self.plan, (self.run / "approved-plan.md").read_bytes())
        self.assertEqual(1, len(list((self.run / "inputs").glob("autonomy-scope-*.json"))))

    def test_concurrent_related_preparations_do_not_create_two_runs(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        second = self.run.parent / "run-2"
        argv = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "prepare",
                "--workflow", "ship", "--run-dir", str(self.run), "--proposal", str(source),
                "--request", "Implement approved plan", "--authorization", "Run the approved plan autonomously",
                "--approved-at", "2026-01-01T00:00:00Z", "--repositories", json.dumps(self.repos),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--plan-path", str(self.plan_path)]
        other = list(argv)
        other[other.index(str(self.run))] = str(second)
        processes = [subprocess.Popen(command, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for command in (argv, other)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(0, process.returncode, stderr)
            results.append(json.loads(stdout))
        self.assertEqual({"prepared", "existing-run"}, {item["status"] for item in results})
        self.assertEqual(1, sum(path.exists() for path in (self.run, second)))
        self.assertEqual(1, len({item["contract_path"] for item in results}))

    def test_prepare_does_not_reuse_an_unbound_run_directory(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        self.run.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "without bound metadata"):
            prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                            "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None},
                            source, plan_path=str(self.plan_path))
        self.assertEqual([], list(self.run.iterdir()))

    def test_prepare_does_not_reset_a_related_run_budget(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = (self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, policy, source)
        self.assertEqual("prepared", prepare.prepare(*args, plan_path=str(self.plan_path))["status"])
        original = (self.run / "contract.json").read_bytes()
        second = self.run.parent / "run-2"
        existing = prepare.prepare(self.root, second, "ship", "Implement approved plan", "Run autonomously",
                                   "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("existing-run", existing["status"])
        self.assertEqual(str(self.run / "contract.json"), existing["contract_path"])
        self.assertFalse(second.exists())
        self.assertEqual(original, (self.run / "contract.json").read_bytes())

    def test_related_run_with_different_scope_is_not_reused_or_replaced(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                        "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        changed = copy.deepcopy(self.proposal)
        changed["contract"]["criteria"][0]["requirement"] = "Different behavior"
        source.write_text(json.dumps(changed))
        second = self.run.parent / "run-2"
        with self.assertRaisesRegex(ValueError, "Related run differs"):
            prepare.prepare(self.root, second, "ship", "Implement approved plan", "Run autonomously",
                            "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertFalse(second.exists())

    def test_related_run_with_tampered_unstarted_scope_is_not_reused(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                        "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        descriptor = self.run / "inputs" / ("autonomy-scope-" + publication.state.digest("app") + ".json")
        changed_descriptor = json.loads(descriptor.read_text())
        changed_descriptor["scope"] = ["source.py"]
        descriptor.write_text(json.dumps(changed_descriptor))
        changed = copy.deepcopy(self.proposal)
        changed["scopes"]["app"]["scope"] = ["source.py"]
        source.write_text(json.dumps(changed))
        second = self.run.parent / "run-2"
        with self.assertRaisesRegex(ValueError, "bootstrap scope differs"):
            prepare.prepare(self.root, second, "ship", "Implement approved plan", "Run autonomously",
                            "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertFalse(second.exists())

    def test_related_run_scope_order_does_not_create_a_false_mismatch(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        proposal = copy.deepcopy(self.proposal)
        proposal["scopes"]["app"]["source_scope"] = ["source.py", "future.py"]
        source.write_text(json.dumps(proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                        "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        proposal["scopes"]["app"]["source_scope"].reverse()
        source.write_text(json.dumps(proposal))
        second = self.run.parent / "run-2"
        result = prepare.prepare(self.root, second, "ship", "Implement approved plan", "Run autonomously",
                                 "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("existing-run", result["status"])
        self.assertFalse(second.exists())

    def test_initialized_matching_run_is_reused_with_its_recorded_history(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                        "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        setup.advance(self.root, self.run / "contract.json", "app", "codex", sys.executable, verify_models=False)
        state_path = self.run / "app/state-1.json"
        original = state_path.read_bytes()
        second = self.run.parent / "run-2"
        result = prepare.prepare(self.root, second, "ship", "Implement approved plan", "Run autonomously",
                                 "2026-01-01T00:00:00Z", self.repos, policy, source, plan_path=str(self.plan_path))
        self.assertEqual("existing-run", result["status"])
        self.assertEqual(original, state_path.read_bytes())
        self.assertFalse(second.exists())

    def test_exact_legacy_description_is_not_silently_treated_as_unrelated(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        legacy = self.root / "plans/.fix-runs/legacy"
        initialized = subprocess.run([sys.executable, "-I", "-B", str(STATE), "init-run", "--run-dir", str(legacy),
            "--workflow", "fix", "--repo", "app", "--description", "Implement approved plan", "--session-id", ""],
            cwd=self.root, capture_output=True, text=True)
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        with self.assertRaisesRegex(ValueError, "Potential legacy run"):
            prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None},
                source, plan_path=str(self.plan_path))
        self.assertFalse(self.run.exists())

    def test_related_run_discovery_honors_its_inherited_read_exclusions(self):
        (self.root / ".agents/workflows").mkdir(parents=True)
        (self.root / ".agents/workflows/ship-fix").symlink_to(MODULE.parent.parent, target_is_directory=True)
        source = self.root / "proposal.json"
        source.write_text(json.dumps(self.proposal))
        legacy = self.run.parent / "prior"
        legacy.mkdir(parents=True)
        other = self.compile()["contract"]
        other["run_id"] = "prior"
        other["inherited_read_policy"] = {"repo_paths": {"root": str(self.root)},
            "read_excludes": {"root": ["plans/.ship-runs/prior/run.json"]}}
        (legacy / "contract.json").write_text(json.dumps(other))
        (legacy / "run.json").write_text("private")
        capture = prepare.existing.state.capture_bytes
        def guarded_capture(path):
            if Path(path).name == "run.json" and Path(path).parent == legacy:
                raise AssertionError("excluded metadata was read")
            return capture(path)
        with patch.object(prepare.existing.state, "capture_bytes", side_effect=guarded_capture):
            with self.assertRaises(ValueError):
                prepare.prepare(self.root, self.run, "ship", "Implement approved plan", "Run autonomously",
                    "2026-01-01T00:00:00Z", self.repos, {"read_excludes": {}, "inherited_read_policy": None},
                    source, plan_path=str(self.plan_path))
        self.assertFalse(self.run.exists())

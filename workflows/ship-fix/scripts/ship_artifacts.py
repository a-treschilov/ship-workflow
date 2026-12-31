#!/usr/bin/env python3
"""Mechanical /ship artifact steps for implementer: backups, logs, evidence inputs, applied files, capsules.

Binds, copies and validates; never decides semantics. Claims, matrix rows and review dispositions come from
the implementer's JSON input. Every output is write-once. Check commands come from the contract (`run --check`),
so a run cannot quietly substitute a weaker command for a declared one.

Task file (written by the orchestrator, read-only here), absolute paths:
  contract, repo, repo_path, baseline_dir, touched (JSON array file), write_scope
  (list of patterns), evidence_dir; optional: scope_file (repo) or slice_id, source_scope, findings + round_dir.
Created by `init-task` (orchestrator, before each spawn); `capsule-check` needs no task file.
  source_scope (JSON array file of dependency paths included in run manifests).
"""

import argparse
import difflib
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import stat
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
HELPER = HERE / "ship_state.py"
FILE_LIMIT = 1_000_000
GROWTH_LIMIT = 3
RUN_TIMEOUT_SECONDS = 1800


def _module(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


state = _module("artifact_state", "ship_state.py")
workflow = _module("artifact_workflow", "ship_workflow.py")
checks = _module("artifact_checks", "ship_checks.py")
capsule_rules = _module("artifact_capsule_rules", "../lib/capsule_rules.py")
slice_author_binding = _module("artifact_slice_author_binding", "../lib/slice_author_binding.py")
slice_author_retry = _module("artifact_slice_author_retry", "../lib/slice_author_retry.py")
slice_repo_repair_phase = _module("artifact_slice_repo_repair_phase", "../lib/slice_repo_repair_phase.py")
require = state.require
NAME = re.compile(r"[A-Za-z0-9_.-]+")
CAPSULE_FIELDS = capsule_rules.CAPSULE_FIELDS
CAPSULE_LIMIT = capsule_rules.CAPSULE_LIMIT


def load_task_input(path):
    binding = state._helper_access_binding
    if binding is None:
        return state.load(path)
    policies = state.contract_read_policy(binding["contract_path"])
    guarded = state.guard_excluded_paths(Path(path).absolute(), policies, pinned=bool(policies))
    if not policies:
        guarded = guarded.resolve()
    with state.capture_open(guarded) as handle:
        value = json.load(handle)
    require(isinstance(value, dict) and isinstance(value.get("contract"), str)
            and Path(value["contract"]).absolute() == Path(binding["contract_path"]),
            "Task contract differs from controller binding")
    return value


def task_file(path):
    value = load_task_input(path)
    require(isinstance(value, dict), "Task must be an object")
    for key in ("contract", "repo", "repo_path", "baseline_dir", "touched", "write_scope", "evidence_dir"):
        require(value.get(key), f"Task lacks {key}")
    require(Path(value["evidence_dir"]).is_absolute(), "evidence_dir must be absolute")
    binding = state._helper_access_binding
    if binding is None:
        contract = state.load(value["contract"])
    else:
        policies = state.contract_read_policy(binding["contract_path"])
        source = state.guard_excluded_paths(Path(binding["contract_path"]), policies, pinned=bool(policies))
        if not policies:
            source = source.resolve()
        with state.capture_open(source) as handle:
            content = handle.read()
        require(hashlib.sha256(content).hexdigest() == binding["contract_sha256"], "Helper contract changed")
        contract = workflow.with_read_policy(json.loads(content), policies)
    for field in ("baseline_dir", "touched", "evidence_dir"):
        value["_pinned_" + field] = workflow.guarded_resolve(Path(value[field]).absolute(), contract)
        workflow.require_writable_run(value["_pinned_" + field], value["contract"], contract)
    if value.get("round_dir"):
        value["_pinned_round_dir"] = workflow.guarded_resolve(Path(value["round_dir"]).absolute(), contract)
        workflow.require_writable_run(value["_pinned_round_dir"], value["contract"], contract)
    value["touched_list"] = workflow.scope_input(value["touched"], contract, optional=True)
    value["source_scope_list"] = workflow.scope_input(value["source_scope"], contract) if value.get("source_scope") else []
    value["read_excludes"] = workflow.repo_read_excludes(contract, value["repo"])
    value["read_policy"] = workflow.read_policy(contract)
    value["_task_path"] = str(Path(path).absolute())
    return value


def require_readable(task, path):
    state.relative_path(path)
    root = Path(task["repo_path"]).resolve()
    exclusion = task.get("read_excludes", [])
    require(not state.PathNames(root).intersects(path, exclusion, include_ancestors=True),
            "Path intersects read_excludes")
    state.guard_excluded_path(root / path, root, exclusion)


def copy_backup(source, writer, policies):
    """Stream a policy-guarded backup without buffering the whole source file."""
    resolved = workflow.guarded_resolve(Path(source).absolute(), {"_read_policy": policies})
    info = state.capture_lstat(resolved)
    with state.capture_open(resolved, expected=info) as reader:
        while True:
            block = reader.read(1024 * 1024)
            if not block:
                break
            writer.write(block)
        final = os.fstat(reader.fileno())
        require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                == (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns),
                "Source changed during backup")
        after = workflow.guarded_resolve(Path(source).absolute(), {"_read_policy": policies})
        current = state.capture_lstat(after)
        require(after == resolved and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns),
                "Source changed during backup")


def pinned_evidence(task, path):
    return task["_pinned_evidence_dir"] / Path(path).relative_to(Path(task["evidence_dir"]))


def task_load(task, path):
    return workflow.guarded_load(path, {"_read_policy": task["read_policy"]})


def integration_context(task, contract, *, started):
    """Resolve only the findings and paths authorized for this integration author."""
    path = task.get("integration_checkpoint_path")
    expected_hash = task.get("integration_checkpoint_sha256")
    require(isinstance(path, str) and Path(path).is_absolute() and isinstance(expected_hash, str)
            and task.get("slice_id") and task.get("slice_author_phase_id"), "Invalid integration task binding")
    workflow.guard_path(path, contract)
    require(workflow.guarded_sha(path, contract) == expected_hash, "Integration task checkpoint changed")
    saved = workflow.guarded_load(path, contract)
    require(isinstance(saved, dict), "Invalid integration task checkpoint")
    authorization_path = saved.get("authorization_path")
    authorization_sha = saved.get("authorization_sha256")
    require(isinstance(authorization_path, str) and isinstance(authorization_sha, str)
            and workflow.guarded_sha(authorization_path, contract) == authorization_sha,
            "Integration task authorization changed")
    authority = workflow.guarded_load(authorization_path, contract)
    if isinstance(authority, dict) and authority.get("kind") in {"autonomous-slice-failed-check-v1", "autonomous-slice-failed-check-v2"}:
        require(task.get("slice_failed_check") is True and not task.get("repo_refresh_phase_id")
                and not task.get("slice_plan_gap"), "Invalid slice failed-check task")
        if started:
            task_path = Path(task["contract"]).parent / "tasks" / (task["slice_author_phase_id"] + ".json")
            auth = workflow._load_internal("slice_failed_check_phase").validate_active(
                task["contract"], task_path, workflow=workflow)["authorization"]
        else:
            module = workflow._load_internal("slice_failed_check_checkpoint")
            checkpoint = module.verify_current(task["contract"], task["repo"], task["slice_id"], path, expected_hash)
            auth = workflow._load_internal("slice_failed_check_authorization").verify_historical(
                task["contract"], task["repo"], checkpoint["authorization_path"], checkpoint["authorization_sha256"])
            expected = workflow._load_internal("slice_failed_check_dispatch").task_for(
                task["contract"], contract, task["repo"], task["slice_id"], task["slice_author_phase_id"], path,
                expected_hash, auth, workflow=workflow)
            require(task == expected, "Slice failed-check task differs from the original author scope")
        return auth["write_scopes"][task["slice_id"]], set()
    if isinstance(authority, dict) and authority.get("kind") == "autonomous-slice-plan-gap-v1":
        require(task.get("slice_plan_gap") is True and not task.get("repo_refresh_phase_id"),
                "Invalid slice plan-gap task")
        phase = workflow._load_internal("slice_plan_gap_phase")
        task_path = Path(task["contract"]).parent / "tasks" / (task["slice_author_phase_id"] + ".json")
        if started:
            context = phase.validate_active(task["contract"], task_path, workflow=workflow)
            auth = context["authorization"]
        else:
            module = workflow._load_internal("slice_plan_gap_checkpoint")
            attempt = workflow._load_internal("slice_plan_gap_retry").attempt_number(task["slice_author_phase_id"], expected_hash)
            checkpoint = (module.verify_retry(task["contract"], task["repo"], task["slice_id"], path, expected_hash,
                attempt, datetime.now(timezone.utc).isoformat(), workflow=workflow)["checkpoint"] if attempt else
                module.verify_current(task["contract"], task["repo"], task["slice_id"], path, expected_hash, workflow=workflow))
            auth = workflow._load_internal("slice_plan_gap_authorization").verify_historical(
                task["contract"], task["repo"], checkpoint["authorization_path"], checkpoint["authorization_sha256"],
                workflow=workflow)
            expected = workflow._load_internal("slice_plan_gap_dispatch").task_for(
                task["contract"], contract, task["repo"], task["slice_id"], task["slice_author_phase_id"], path,
                expected_hash, auth, workflow=workflow)
            require(task == expected, "Slice plan-gap task differs from the original author scope")
        return auth["write_scopes"][task["slice_id"]], set()
    require(not task.get("slice_plan_gap") and not task.get("slice_failed_check"), "Unexpected slice integration task")
    followup = task.get("repo_refresh_phase_id")
    final_refresh = task.get("repo_refresh_all") is True
    followup_all = task.get("repo_refresh_followup_all") is True
    if started:
        phase_path = Path(task["contract"]).parent / "telemetry" / (task["slice_author_phase_id"] + "-start.json")
        workflow.guard_path(phase_path, contract)
        boundary = workflow.guarded_load(phase_path, contract)
        require(boundary.get("event") == "phase-start" and boundary.get("phase_id") == task["slice_author_phase_id"],
                "Integration task has no matching author phase")
        if followup and (not final_refresh or followup_all):
            observation = boundary.get("slice_repair_source")
            require(followup == task["slice_author_phase_id"] and boundary.get("action") == "review-fix"
                    and isinstance(observation, dict) and observation.get("integration_context", {}).get("checkpoint") ==
                    {"path": path, "sha256": expected_hash}, "Repo finding refresh has no matching slice repair")
            slice_author_binding.verify_historical(task["contract"], contract, task["repo"], task["slice_id"], observation,
                                                   boundary["at"], workflow=workflow)
        else:
            require(boundary.get("integration_checkpoint_path") == path
                    and boundary.get("integration_checkpoint_sha256") == expected_hash,
                    "Integration task has no matching author phase")
    else:
        previous = workflow.guarded_load(saved["previous_state_path"], contract)
        boundary = {"repo": task["repo"], "slice_id": task["slice_id"], "phase": "review-fix",
                    "action": "integration-fix", "phase_id": task["slice_author_phase_id"],
                    "agent_id": saved["author_agent_id"], "integration_checkpoint_path": path,
                    "integration_checkpoint_sha256": expected_hash, "previous_state_path": saved["previous_state_path"],
                    "previous_state_sha256": saved["previous_state_sha256"], "round": previous["latest_review_round"],
                    "at": datetime.now(timezone.utc).isoformat()}
    if followup and (not final_refresh or followup_all) and not started:
        events = workflow.history(Path(task["contract"]).parent / task["repo"] / "slices" / task["slice_id"], contract)
        require(events and events[-1][2].get("status") == "needs-fix", "Repo finding refresh needs a slice review")
        repo_events = workflow.history(Path(task["contract"]).parent / task["repo"], contract)
        require(repo_events and repo_events[-1][2].get("status") == "needs-fix", "Repo finding refresh needs its repo review")
        slice_author_binding.integration_context(Path(task["contract"]), contract, task["repo"], task["slice_id"],
                                                 events[-1][2], repo_events[-1][1], workflow=workflow)
    elif not followup or (final_refresh and not followup_all):
        slice_repo_repair_phase.validate(task["contract"], boundary, workflow=workflow, pending_edits=started)
    auth = slice_repo_repair_phase.checkpoint.authorization.verify_historical(task["contract"], task["repo"],
        saved["authorization_path"], saved["authorization_sha256"], workflow=workflow)
    supplied = task.get("findings")
    require(isinstance(supplied, str) and workflow.guarded_resolve(supplied, contract) ==
            workflow.guarded_resolve(auth["review_path"], contract), "Integration task must use the authorized repo review")
    allowed_findings = {identifier for identifier, owners in auth["finding_slices"].items() if task["slice_id"] in owners}
    if final_refresh:
        writers = [identifier for identifier in auth["execution_order"] if identifier in auth["edit_paths"]]
        require(len(writers) > 1 and writers[-1] == task["slice_id"], "Repo final refresh needs the last slice author")
        allowed_findings = set(auth["finding_slices"])
    return auth["edit_paths"][task["slice_id"]], allowed_findings


def write_text_once(path, text):
    state.write_text_exclusive(path, text)


def next_free(base, suffix):
    index = 1
    while (base / f"{index}{suffix}").exists():
        index += 1
    return base / f"{index}{suffix}"


def backup_for(task, path):
    folder = Path(task["evidence_dir"]) / "backups" / Path(path).parent
    suffix = f".{Path(path).name}.bak"
    physical = task["_pinned_evidence_dir"] / "backups" / Path(path).parent
    matches = [folder / name for name, mode in workflow.guarded_entries(physical, {"_read_policy": task["read_policy"]})
               if name.endswith(suffix) and stat.S_ISREG(mode)]
    numbered = [(int(match.name.split(".", 1)[0]), match) for match in matches if match.name.split(".", 1)[0].isdigit()]
    return max(numbered)[1] if numbered else None


def begin_edit(task, paths, *, work_started=False, adopt=False):
    root = Path(task["repo_path"]).resolve()
    names = state.PathNames(root)
    git_genesis = None
    require(not task.get("repo_refresh_phase_id"), "Repo finding refresh cannot edit source")
    contract = workflow.contract(task["contract"])
    if adopt and task.get("slice_author_phase_id") and not task.get("integration_checkpoint_path"):
        phase_id = task["slice_author_phase_id"]
        phase_path = Path(task["contract"]).parent / "telemetry" / (phase_id + "-start.json")
        phase = workflow.guarded_load(phase_path, contract)
        if phase.get("phase") == "implement" and phase.get("slice_author_git_source") is not None:
            git_author = workflow._load_internal("git_initial_slice_author")
            git_author.verify(phase["slice_author_git_source"], task["contract"], contract, task["repo"], task["slice_id"],
                              phase_id, workflow=workflow)
            observation = phase["slice_author_source"]
            base = slice_author_retry.base_identifier(contract, task["repo"], task["slice_id"], observation["ready_state"],
                                                       observation["schedule_sha256"], state=state)
            match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase_id)
            require(match is not None, "Git initial author adoption requires a prior observed attempt")
            _, prior, reference, _ = slice_author_retry.validate_chain(task["contract"], contract, task["repo"],
                task["slice_id"], base, int(match.group(1)), phase["at"], workflow=workflow)
            report = prior.get("reconciliation") if isinstance(prior, dict) else None
            require(phase.get("slice_author_retry") == reference and isinstance(report, dict)
                    and names.keys(paths) <= names.keys(report.get("unowned_paths", [])),
                    "Git initial author adoption is outside reconciled paths")
            git_genesis = git_author.inventory.genesis(task["contract"], contract, task["repo"], workflow=workflow)
    review_reserved = workflow.pending_slice_repo_recovery(task["contract"], task["repo"])
    gap_reserved = workflow.pending_slice_plan_gap(task["contract"], task["repo"])
    failed_reserved = workflow.pending_slice_failed_check(task["contract"], task["repo"])
    if failed_reserved and task.get("slice_failed_check") is True:
        phase_path = Path(task["contract"]).parent / "telemetry" / (task["slice_author_phase_id"] + "-start.json")
        require(workflow.guarded_exists(phase_path, contract), "A failed-check repair reserves this repository")
        integration_context(task, contract, started=True)
    require(sum(bool(item) for item in (review_reserved, gap_reserved, failed_reserved)) <= 1,
            "Competing slice repair reservations")
    reserved = review_reserved or gap_reserved or failed_reserved
    gate_phase = None
    if (gap_reserved or failed_reserved) and not task.get("integration_checkpoint_path") and task.get("slice_author_phase_id"):
        candidate_id = task["slice_author_phase_id"]
        require(isinstance(candidate_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", candidate_id), "Invalid slice author phase")
        candidate = Path(task["contract"]).parent / "telemetry" / (candidate_id + "-start.json")
        workflow.guard_path(candidate, contract)
        if workflow.guarded_exists(candidate, contract):
            gate_phase = workflow.guarded_load(candidate, contract)
    is_gate = isinstance(gate_phase, dict) and gate_phase.get("phase") == gate_phase.get("action") == "gate-fix"
    if failed_reserved and not task.get("integration_checkpoint_path") and is_gate:
        require(workflow._load_internal("direct_check_boundary").reserved_gate_task(
            task["contract"], contract, task["repo"], task["slice_id"], task["slice_author_phase_id"],
            Path(task["_task_path"]), failed_reserved, workflow=workflow),
            "Failed-check gate repair task changed")
    elif reserved and not task.get("integration_checkpoint_path") and is_gate:
        identifier = task["slice_author_phase_id"]
        require(re.fullmatch(r"[A-Za-z0-9_-]+", identifier) and gate_phase.get("event") == "phase-start"
                and gate_phase.get("slice_id") == task.get("slice_id")
                and task.get("slice_id") in reserved["authorization"]["execution_order"],
                "Gate edit differs from the reserved plan-gap slice")
        observation = gate_phase.get("slice_repair_source")
        require(isinstance(observation, dict) and observation.get("gate_failure") is not None,
                "Gate edit lacks its failed-check observation")
        slice_author_binding.verify_historical(task["contract"], contract, task["repo"], task["slice_id"], observation,
                                               gate_phase["at"], workflow=workflow)
        history = workflow.history(Path(task["contract"]).parent / task["repo"] / "slices" / task["slice_id"], contract)
        require(history and history[-1][2].get("status") in {"implemented", "edited-unverified", "accepted"}
                and str(history[-1][1]) == gate_phase.get("previous_state_path"), "Slice gate predecessor changed")
        workflow.audit_slice_history(task["contract"], task["repo"], task["slice_id"], strict=True)
        original = workflow.guarded_load(history[0][2]["implementation_task_path"], contract)
        directory = Path(task["contract"]).parent / task["repo"] / "slices" / task["slice_id"] / "gate-repair" / identifier
        expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence")}
        expected_path = Path(task["contract"]).parent / "tasks" / (identifier + ".json")
        require(workflow.guarded_resolve(task["_task_path"], contract) == workflow.guarded_resolve(expected_path, contract)
                and workflow.guarded_load(expected_path, contract) == expected,
                "Slice gate task differs from the original author scope")
    if failed_reserved and not task.get("integration_checkpoint_path") and not is_gate:
        require(workflow._load_internal("direct_check_boundary").reserved_review_task(
            task["contract"], contract, task["repo"], task["slice_id"], task["slice_author_phase_id"],
            Path(task["_task_path"]), failed_reserved, workflow=workflow),
            "Failed-check review repair task changed")
    elif reserved and not task.get("integration_checkpoint_path") and not is_gate:
        identifier = task.get("slice_author_phase_id")
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                "A slice repo repair reserves this repository")
        start_path = Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json")
        workflow.guard_path(start_path, contract)
        start = workflow.guarded_load(start_path, contract)
        observation = start.get("slice_repair_source") if isinstance(start, dict) else None
        require(isinstance(start, dict) and start.get("event") == "phase-start" and start.get("phase") == "review-fix"
                and start.get("action") == "review-fix" and start.get("slice_id") == task.get("slice_id")
                and isinstance(observation, dict) and observation.get("integration_context", {}).get("reservation") ==
                {"path": reserved["path"], "sha256": reserved["sha256"]},
                "Edit task differs from the reserved slice repair")
        slice_author_binding.verify_historical(task["contract"], contract, task["repo"], task["slice_id"], observation,
                                               start["at"], workflow=workflow)
        expected_path = Path(task["contract"]).parent / "tasks" / (identifier + ".json")
        require(workflow.guarded_resolve(task["_task_path"], contract) == workflow.guarded_resolve(expected_path, contract),
                "Slice repair task has an unexpected path")
        history = workflow.history(Path(task["contract"]).parent / task["repo"] / "slices" / task["slice_id"], contract)
        require(history and history[-1][2].get("status") == "needs-fix"
                and str(history[-1][1]) == start.get("previous_state_path"), "Slice repair predecessor changed")
        workflow.audit_slice_history(task["contract"], task["repo"], task["slice_id"], strict=True)
        original_path = history[0][2].get("implementation_task_path")
        original = workflow.guarded_load(original_path, contract)
        directory = Path(task["contract"]).parent / task["repo"] / "slices" / task["slice_id"] / "repair" / identifier
        expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence"),
                    "findings": history[-1][2]["review_path"], "round_dir": str(directory / "round")}
        require(workflow.guarded_load(expected_path, contract) == expected, "Slice repair task differs from the original author scope")
    if task.get("integration_checkpoint_path"):
        allowed, _ = integration_context(task, contract, started=True)
        if task.get("slice_failed_check") is True:
            require(not adopt, "Failed-check adoption requires a recorded reconciliation")
            require(all(workflow.in_scope(path, allowed, names) for path in paths),
                    "Failed-check edit is outside the authorized scope")
        elif task.get("slice_plan_gap") is True:
            if adopt:
                identifier = task["slice_author_phase_id"]
                checkpoint_path = Path(task["integration_checkpoint_path"])
                checkpoint_sha = task["integration_checkpoint_sha256"]
                retry = workflow._load_internal("slice_plan_gap_retry")
                attempt = retry.attempt_number(identifier, checkpoint_sha)
                require(attempt > 0, "Slice plan-gap adoption requires a recorded reconciliation")
                boundary = workflow.guarded_load(Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json"), contract)
                checkpoint = workflow.guarded_load(checkpoint_path, contract)
                chain = retry.validate_chain(task["contract"], contract, task["repo"], task["slice_id"], checkpoint_path,
                                             checkpoint_sha, checkpoint, attempt, boundary["at"], workflow=workflow)
                unresolved = names.keys(chain["reconciled"]) - names.keys(chain["recognized"])
                require(names.keys(paths) <= unresolved, "Slice plan-gap adoption is outside reconciled paths")
                if boundary.get("slice_git_integration_inventory") is not None:
                    git = workflow._load_internal("git_slice_inventory")
                    current = git.capture(contract, task["repo"], workflow=workflow)
                    git_genesis = git.genesis(task["contract"], contract, task["repo"], workflow=workflow)
                else:
                    current = workflow.capture_non_git_inventory(contract, task["repo"])
                workflow._load_internal("slice_repo_scope_reconciliation").match_expected(
                    current, chain["expected_states"], workflow.source_names(contract, task["repo"]), workflow=workflow)
            require(all(workflow.in_scope(path, allowed, names) for path in paths),
                    "Slice plan-gap edit is outside the authorized scope")
        else:
            originally_allowed = names.keys(allowed)
            checkpoint_path = task["integration_checkpoint_path"]
            checkpoint_sha = task["integration_checkpoint_sha256"]
            checkpoint = workflow.guarded_load(checkpoint_path, contract)
            retry = workflow._load_internal("slice_repo_repair_retry")
            attempt = retry.attempt_number(task["slice_author_phase_id"], checkpoint_sha)
            if attempt:
                phase_path = Path(task["contract"]).parent / "telemetry" / (task["slice_author_phase_id"] + "-start.json")
                boundary = workflow.guarded_load(phase_path, contract)
                reconciled, recognized = retry.verified_paths(task["contract"], contract, task["repo"], task["slice_id"],
                    Path(checkpoint_path), checkpoint_sha, checkpoint, attempt, boundary["at"], workflow=workflow)
                allowed = list(allowed) + sorted(names.keys(recognized) & names.keys(reconciled))
                if adopt:
                    allowed += reconciled
                extra = names.keys(paths) - originally_allowed
                if adopt and extra:
                    require(extra <= names.keys(allowed), "Integration adoption is outside reconciled paths")
                    scope = workflow._load_internal("slice_repo_scope_reconciliation")
                    if boundary.get("slice_git_integration_inventory") is not None:
                        git = workflow._load_internal("git_slice_inventory")
                        baseline = git.verify_observation(boundary["slice_git_integration_inventory"], contract, task["repo"],
                            task["slice_id"], task["slice_author_phase_id"], task["contract"], checkpoint_sha, workflow=workflow)
                        require(names.keys(paths) <= names.keys(reconciled), "Git adoption requires reconciled new paths")
                        git_genesis = git.genesis(task["contract"], contract, task["repo"], workflow=workflow)
                    else:
                        baseline = scope.verify_observation(boundary.get("slice_integration_inventory"), contract, task["repo"],
                            task["slice_id"], task["slice_author_phase_id"], workflow.guarded_sha(task["contract"], contract),
                            checkpoint_sha, workflow=workflow)
                    previous = workflow.guarded_load(checkpoint["previous_state_path"], contract)
                    current = workflow.state.capture(task["repo_path"], sorted(extra), previous.get("excludes", []),
                        workflow.repo_read_excludes(contract, task["repo"]), policies=workflow.read_policy(contract))
                    scope.match_scoped(baseline, current, workflow.source_names(contract, task["repo"]), workflow=workflow)
            require(names.keys(paths) <= names.keys(allowed), "Integration edit is outside the authorized paths")
    for path in paths:
        require_readable(task, path)
        require(workflow.in_scope(path, task["write_scope"], names), f"Outside write_scope: {path}")
    if not work_started:
        workflow.mark_work_started(task["contract"], task["repo"])
    journal = state.touched_scope.create(state, task["_pinned_touched"], task["repo"], root,
                                         task["_pinned_baseline_dir"], task["read_policy"])
    if task.get("slice_id"):
        registry = (Path(task["contract"]).resolve().parent / task["repo"] / "scope-journals" /
                    (state.digest(task["slice_id"]) + ".json"))
        registry = state.guard_excluded_paths(registry, task["read_policy"], pinned=True)
        binding = {"slice_id": task["slice_id"], "scope": str(task["_pinned_touched"]),
                   "baseline": str(task["_pinned_baseline_dir"]), "root": str(root)}
        if state.guarded_exists(registry, task["read_policy"]):
            require(state.touched_scope.load_json(state, registry, task["read_policy"]) == binding,
                    "Slice touched journal cannot be replaced")
        else:
            state.write_once(registry, binding, pinned=True)
    elif task.get("scope_file"):
        scope_file = workflow.guarded_resolve(Path(task["scope_file"]).absolute(), task_load(task, task["contract"]))
        registry = (Path(task["contract"]).resolve().parent / task["repo"] / "scope-journals" /
                    ("repo-" + state.digest(str(scope_file)) + ".json"))
        registry = state.guard_excluded_paths(registry, task["read_policy"], pinned=True)
        binding = {"scope_file": str(scope_file), "touched": str(task["_pinned_touched"]),
                   "baseline": str(task["_pinned_baseline_dir"]), "root": str(root)}
        if state.guarded_exists(registry, task["read_policy"]):
            require(state.touched_scope.load_json(state, registry, task["read_policy"]) == binding,
                    "Repository touched journal cannot be replaced")
        else:
            state.write_once(registry, binding, pinned=True)
    events = workflow.history(Path(task["contract"]).resolve().parent / task["repo"])
    initial_files = None
    complete_initial = None
    git_recorded = None
    if events:
        initial_event = events[0][2]
        initial = state.checked_manifest(initial_event["initial_manifest"],
                                         loader=lambda path: task_load(task, path))
        initial_files = names.files(initial["files"])
        inventory_path = initial_event.get("non_git_inventory_path")
        if not adopt and not task.get("slice_id") and initial_event.get("git_worktree_inventory_path") is not None:
            git_recorded = workflow._load_internal("git_initial_author").last_recorded_source(
                task["contract"], contract, task["repo"], workflow=workflow)
        if adopt and not task.get("slice_id") and initial_event.get("git_worktree_inventory_path") is not None:
            identifier = Path(task["_task_path"]).stem
            phase_path = Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json")
            boundary = workflow.guarded_load(phase_path, contract)
            require(boundary.get("phase") == "implement" and boundary.get("phase_id") == identifier
                    and boundary.get("repo") == task["repo"] and boundary.get("slice_id") is None,
                    "Git adoption requires its initial author phase")
            git_author = workflow._load_internal("git_initial_author")
            started = git_author.verify(boundary.get("author_git_source"), task["contract"], contract, task["repo"],
                                        identifier, workflow=workflow)
            original = git_author.genesis(task["contract"], contract, task["repo"], workflow=workflow)
            initial_git = names.files(original["source"]["files"])
            start_git = names.files(started["files"])
            retry = boundary.get("repair_source", {}).get("implementation_retry")
            if retry is not None:
                git_author.verify_retry_chain(task["contract"], contract, task["repo"], boundary, workflow=workflow)
                decision = workflow.guarded_load(retry["path"], contract)
                report = decision.get("reconciliation") if isinstance(decision, dict) else None
                require(isinstance(report, dict) and names.keys(paths) <= names.keys(report.get("unowned_paths", [])),
                        "Git adoption is outside its prior reconciliation")
            else:
                require(all(start_git.get(key, state.MISSING) == initial_git.get(key, state.MISSING)
                            for key in names.keys(paths)), "Git source changed before author dispatch")
            git_genesis = {**original, "baselines": {"directory": original["baseline_dir"]}, "kind": "git-worktree-v1"}
        if inventory_path is not None:
            contract_value = workflow.contract(task["contract"])
            require(contract_value.get("telemetry_policy", {}).get("non_git_inventory_required") is True,
                    "Unexpected complete non-Git inventory")
            record = task_load(task, inventory_path)
            require(initial_event.get("artifact_hashes", {}).get(inventory_path) == workflow.guarded_sha(inventory_path, contract_value)
                    and initial_event.get("non_git_inventory_sha256") == workflow.guarded_sha(inventory_path, contract_value)
                    and record.get("run_id") == initial_event["run_id"] and record.get("repo") == task["repo"]
                    and record.get("contract_sha256") == workflow.guarded_sha(task["contract"], contract_value)
                    and record.get("baseline_dir") == task["_pinned_baseline_dir"].as_posix(),
                    "Non-Git inventory binding changed")
            complete_initial = record.get("source")
            workflow.non_git_inventory.validate_manifest(complete_initial, state=state)
    guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), task["read_policy"], pinned=True)
    if adopt:
        require(complete_initial is not None or git_genesis is not None,
                "Adopting an existing edit requires a complete initial inventory")
    for path in paths:
        prior_preparation = journal["prepared"].get(path)
        existing = state.baseline_record(root, task["_pinned_baseline_dir"], path, guard=guard, pinned=True)
        source = state.safe_path(root.resolve(), path, guard=guard)
        if git_recorded is not None and prior_preparation is None:
            workflow._load_internal("git_initial_author").require_first_touch(git_recorded, path,
                state.file_state(source, pinned=True), names=names, state=state, require=require)
        if git_genesis is not None:
            initial_git = names.files(git_genesis["source"]["files"])
            initial_state = initial_git.get(names.key(path), state.MISSING)
            if initial_state != state.MISSING:
                require(git_genesis.get("baselines") is not None
                        and git_genesis["baselines"]["directory"] == str(task["_pinned_baseline_dir"]),
                        "Git adoption requires the preserved initial baseline")
            if existing is None:
                require(initial_state == state.MISSING, "Preserved Git baseline is missing")
                target = state.safe_path(task["_pinned_baseline_dir"], path, guard=guard)
                require(state.file_state(target, pinned=True) == state.MISSING, "Unrecorded Git baseline exists")
                marker = state.baseline_marker_directory(task["_pinned_baseline_dir"]) / (state.digest(path) + ".json")
                guard(marker)
                state.write_once(marker, {"path": path, "state": state.MISSING}, pinned=True)
                existing = state.baseline_record(root, task["_pinned_baseline_dir"], path, guard=guard, pinned=True)
            require(existing is not None and existing["state"] == initial_state, "Git adoption baseline differs")
        if complete_initial is not None:
            if adopt and existing is None:
                workflow.non_git_inventory.require_initial_baseline(complete_initial, path,
                    {"path": path, "state": state.MISSING}, state=state, read_excludes=task["read_excludes"])
                target = state.safe_path(task["_pinned_baseline_dir"], path, guard=guard)
                require(state.file_state(target, pinned=True) == state.MISSING,
                        "Unrecorded inventory baseline already exists")
                marker = state.baseline_marker_directory(task["_pinned_baseline_dir"]) / (state.digest(path) + ".json")
                guard(marker)
                state.write_once(marker, {"path": path, "state": state.MISSING}, pinned=True)
                existing = state.baseline_record(root, task["_pinned_baseline_dir"], path, guard=guard, pinned=True)
            candidate = existing if existing is not None else {"path": path, "state": state.file_state(source, pinned=True)}
            workflow.non_git_inventory.require_initial_baseline(complete_initial, path, candidate, state=state,
                                                                 read_excludes=task["read_excludes"])
        elif existing is None and initial_files is not None:
            require(state.file_state(source, pinned=True) == initial_files.get(names.key(path), state.MISSING),
                    "First-touch baseline differs from run start; resolve concurrent edits")
        state.baseline(root, task["baseline_dir"], path, pinned_directory=task["_pinned_baseline_dir"],
                       policies=task["read_policy"])
        record = state.baseline_record(root, task["_pinned_baseline_dir"], path, guard=guard, pinned=True)
        if complete_initial is not None:
            workflow.non_git_inventory.require_initial_baseline(complete_initial, path, record, state=state,
                                                                 read_excludes=task["read_excludes"])
        elif existing is None and initial_files is not None:
            require(record is not None and record["state"] == initial_files.get(names.key(path), state.MISSING),
                    "First-touch baseline differs from run start; resolve concurrent edits")
        if adopt and prior_preparation is None:
            adoption = task["_pinned_evidence_dir"] / "adoptions" / (state.digest(path) + ".json")
            guard(adoption)
            event = events[0][2]
            contract_value = workflow.contract(task["contract"])
            if git_genesis is not None and git_genesis.get("kind") != "git-worktree-v1":
                binding = {"schema_version": 1, "kind": "git-scope-v1", "repo": task["repo"], "path": path,
                           "task_path": task["_task_path"], "task_sha256": workflow.guarded_sha(task["_task_path"], contract_value),
                           "genesis_path": git_genesis["path"], "genesis_sha256": git_genesis["sha256"], "baseline": record}
            elif git_genesis is not None:
                binding = {"schema_version": 1, "repo": task["repo"], "path": path,
                           "task_path": task["_task_path"], "task_sha256": workflow.guarded_sha(task["_task_path"], contract_value),
                           "inventory_path": git_genesis["path"], "inventory_sha256": git_genesis["sha256"], "baseline": record}
            else:
                binding = {"schema_version": 1, "repo": task["repo"], "path": path,
                           "task_path": task["_task_path"], "task_sha256": workflow.guarded_sha(task["_task_path"], contract_value),
                           "inventory_path": event["non_git_inventory_path"], "inventory_sha256": event["non_git_inventory_sha256"],
                           "baseline": record}
            if state.guarded_exists(adoption, task["read_policy"]):
                previous = task_load(task, adoption)
                require(previous == binding, "Adoption record changed")
            else:
                state.write_once(adoption, binding, pinned=True)
        if source.is_file():
            folder = task["_pinned_evidence_dir"] / "backups" / Path(path).parent
            with state.open_directory(folder, create=True) as directory:
                index = 1
                while True:
                    name = f"{index}.{Path(path).name}.bak"
                    try:
                        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o666, dir_fd=directory)
                        break
                    except FileExistsError:
                        index += 1
                with os.fdopen(fd, "wb") as handle:
                    copy_backup(source, handle, task["read_policy"])
            target = Path(task["evidence_dir"]) / "backups" / Path(path).parent / name
            print(f"backup {path} -> {target}")
        prepared = prior_preparation or {"path": path, "baseline": record,
                                         **({"adoption_path": str(adoption)} if adopt else {})}
        state.touched_scope.write_record(state, journal, "prepared", path, prepared, task["read_policy"])
    print(f"{'adopt-edit' if adopt else 'begin-edit'} ok: {len(paths)} path(s)")


def check_file(task, paths):
    failed = []
    for path in paths:
        require_readable(task, path)
        source = state.safe_path(Path(task["repo_path"]).resolve(), path)
        data = workflow.guarded_bytes(source, {"_read_policy": task["read_policy"]})
        size = len(data)
        lines = data.count(b"\n")
        backup = backup_for(task, path)
        if backup:
            previous = workflow.guarded_bytes(backup, {"_read_policy": task["read_policy"]})
            old_size, old_lines = len(previous), previous.count(b"\n")
            grown = size > FILE_LIMIT and size > GROWTH_LIMIT * max(old_size, 1)
            grown = grown or (lines > 1000 and lines > GROWTH_LIMIT * max(old_lines, 1))
        else:
            grown = size > 5 * FILE_LIMIT
        status = "FAIL" if grown else "ok"
        print(f"{status} {path} bytes={size} lines={lines} backup={'yes' if backup else 'no'}")
        if grown:
            failed.append(path)
    require(not failed, "Suspicious growth (restore from backup): " + ", ".join(failed))


def run_name(name):
    require(NAME.fullmatch(name or ""), "Run name must be [A-Za-z0-9_.-]+")
    return name


def run_check(contract, repo, identifier):
    for entry in contract.get("pre_review_checks", {}).get(repo, []) + contract.get("preflight_checks", {}).get(repo, []) + contract.get("required_gates", {}).get(repo, []):
        if entry.get("id") == identifier:
            require(isinstance(entry.get("argv"), list), f"Check {identifier} has no argv declaration")
            return entry["argv"]
    raise ValueError(f"Unknown check: {identifier}")


def command_identity(argv):
    return hashlib.sha256(json.dumps(argv, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def run(task, name, argv, check, deliverable_manifest=None, *, boundary=None):
    run_name(name)
    evidence = Path(task["evidence_dir"])
    record = evidence / "runs" / f"{name}.json"
    log = evidence / "logs" / f"{name}.log"
    require(not record.exists() and not log.exists(), f"Run {name} already exists; choose a new name")
    contract = task_load(task, task["contract"])
    repo = task["repo"]
    if contract.get("external_stores") or workflow.staged_deliverables(contract, repo) or deliverable_manifest:
        contract = workflow.contract(task["contract"])
    if check:
        argv = run_check(contract, repo, check)
    require(argv, "Give --check ID or argv after --")
    if boundary is not None and getattr(boundary, "command_sha256", None) is not None:
        require(command_identity(argv) == boundary.command_sha256, "Direct check command changed before execution")
    workflow.mark_work_started(task["contract"], task["repo"])
    dependencies, excludes = workflow.capture_policy(task["contract"], task["repo"])
    journal = state.touched_scope.read(state, task["_pinned_touched"], task["repo"],
                                       Path(task["repo_path"]).resolve(), task["_pinned_baseline_dir"],
                                       task["read_policy"])
    observed = (state.touched_scope.observations(state, journal, Path(task["repo_path"]).resolve(),
                                                  task["_pinned_baseline_dir"], task["read_policy"])
                if journal else set())
    scope = sorted(set(task["touched_list"]) | observed | set(task["source_scope_list"]) | set(dependencies))
    root = task["repo_path"]
    before = state.capture(root, scope, excludes, task.get("read_excludes", []), policies=task.get("read_policy", ()))
    before_path = evidence / "runs" / f"{name}-before.json"
    state.write_once(pinned_evidence(task, before_path), before, pinned=True)
    check_spec = spec_for(contract, repo, check) if check else {}
    item, delivery = None, None
    if deliverable_manifest:
        slice_id = task.get("slice_id")
        schedule = contract["slice_schedules"][repo]["path"] if slice_id else None
        item = workflow.selected_slice(contract, repo, slice_id, schedule)
        delivery, _ = workflow.deliverable_binding(contract, repo, deliverable_manifest, slice_item=item)
    inputs, observed = workflow.before_check_inputs(contract, repo, check_spec, evidence / "inputs" / f"{name}-files",
                                                    pinned_out_dir=task["_pinned_evidence_dir"] / "inputs" / f"{name}-files")
    if boundary is not None:
        boundary.unconfirmed = True
    returncode, raw, timed_out = bounded_run(argv, root)
    text = checks.sanitize(raw, truncated=timed_out or len(raw) >= checks.LIMIT)
    suffix = " (timeout)" if timed_out else ""
    write_text_once(pinned_evidence(task, log), text + f"\nEXIT={returncode}{suffix}\n")
    inputs, input_bindings = workflow.after_check_inputs(contract, check_spec, inputs, observed)
    if deliverable_manifest:
        require(delivery == workflow.deliverable_binding(contract, repo, deliverable_manifest, slice_item=item)[0],
                "Deliverable version changed during execution")
    references = workflow.execution_references(inputs, input_bindings, delivery)
    if journal:
        after_observed = state.touched_scope.observations(state, journal, Path(task["repo_path"]).resolve(),
                                                          task["_pinned_baseline_dir"], task["read_policy"])
        names = state.PathNames(Path(root).resolve())
        require(names.keys(after_observed) <= names.keys(scope),
                "A prepared path changed during the check; run scope-check before retrying")
    after = state.capture(root, scope, excludes, task.get("read_excludes", []), policies=task.get("read_policy", ()))
    after_path = evidence / "runs" / f"{name}-after.json"
    state.write_once(pinned_evidence(task, after_path), after, pinned=True)
    state.write_once(pinned_evidence(task, record), {"name": name, "producer": "implementer", "command": shlex.join(argv), "exit_code": returncode,
                              "before_manifest": str(before_path), "after_manifest": str(after_path),
                              "log": str(log), "check": check, "timed_out": timed_out, "input_artifacts": inputs,
                              **({"check_id": check, **references} if references else {})}, pinned=True)
    print(f"run {name}: exit={returncode} log={log}")
    for line in text.splitlines()[-20:]:
        print("  " + line)
    if boundary is not None and getattr(boundary, "bound", False) and not timed_out:
        boundary.unconfirmed = False


def bounded_run(argv, cwd, timeout=RUN_TIMEOUT_SECONDS):
    """Run argv with a timeout, retaining at most checks.LIMIT bytes of combined output."""
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    selector = selectors.DefaultSelector()
    os.set_blocking(proc.stdout.fileno(), False)
    selector.register(proc.stdout, selectors.EVENT_READ)
    buf, deadline, timed_out = bytearray(), time.monotonic() + timeout, False
    try:
        while True:
            if proc.poll() is not None and not selector.get_map():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                proc.kill()
                break
            for key, _ in selector.select(0.2):
                chunk = os.read(key.fileobj.fileno(), 16384)
                if not chunk:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                if len(buf) < checks.LIMIT:
                    buf.extend(chunk[:checks.LIMIT - len(buf)])
        proc.wait()
    finally:
        selector.close()
        if not proc.stdout.closed:
            proc.stdout.close()
    return proc.returncode, bytes(buf), timed_out


def spec_for(contract, repo, identifier):
    for entry in contract.get("criteria", []):
        if entry.get("id") == identifier:
            return entry
    for key in ("pre_review_checks", "preflight_checks", "required_gates"):
        for entry in contract.get(key, {}).get(repo, []):
            if entry.get("id") == identifier:
                return entry
    raise ValueError(f"Unknown criterion or check: {identifier}")


def finding_specs(task, contract, identifiers, *, require_all=True):
    """Resolve finding claims only from the current, sealed review in this task."""
    if not identifiers:
        return {}
    require(task.get("findings"), "Finding claims require the task's current review")
    root = Path(task["contract"]).parent
    directory = root / task["repo"]
    integration = task.get("integration_checkpoint_path") is not None
    if integration:
        _, allowed_findings = integration_context(task, contract, started=True)
        workflow.validate_history(task["contract"], task["repo"])
    elif task.get("slice_id"):
        directory = directory / "slices" / task["slice_id"]
        workflow.audit_slice_history(task["contract"], task["repo"], task["slice_id"], strict=True)
    else:
        workflow.validate_history(task["contract"], task["repo"])
    events = workflow.history(directory, contract)
    require(events and events[-1][2].get("status") in {"needs-fix", "blocked"},
            "Finding claims require a current review needing repair")
    latest = events[-1][2]
    reference = latest.get("review_path")
    require(isinstance(reference, str) and Path(reference).is_absolute(), "Current review path is missing")
    supplied = workflow.guarded_resolve(Path(task["findings"]).absolute(), contract)
    current = workflow.guarded_resolve(Path(reference).absolute(), contract)
    require(supplied == current, "Finding claims must use the current review")
    require(latest.get("artifact_hashes", {}).get(reference) == workflow.guarded_sha(current, contract),
            "Current review is not sealed by the lifecycle state")
    review = workflow.guarded_load(current, contract)
    workflow.bound(contract, task["repo"], review)
    if task.get("slice_id") and not integration:
        require(review.get("slice_id", task["slice_id"]) == task["slice_id"], "Review belongs to another slice")
    findings = review.get("findings")
    require(isinstance(findings, list) and all(isinstance(item, dict) for item in findings), "Invalid review findings")
    by_id = {item.get("id"): item for item in findings}
    require(len(by_id) == len(findings) and (not require_all or identifiers <= by_id.keys()),
            "Unknown current finding ID")
    if integration:
        require(identifiers & by_id.keys() <= allowed_findings, "Finding is not assigned to this integration slice")
    specs = {}
    for identifier in identifiers & by_id.keys():
        finding = by_id[identifier]
        kind = finding.get("verification_kind")
        require(kind in {"static", "empirical"}, "Finding lacks a valid verification kind")
        linked = [item for item in contract.get("criteria", [])
                  if item.get("id") in finding.get("criterion_ids", []) and item.get("kind") == kind]
        spec = {"kind": kind}
        for field in ("environment", "data_scope"):
            values = {item.get(field) for item in linked}
            if linked and None not in values and len(values) == 1:
                spec[field] = values.pop()
        specs[identifier] = spec
    return specs


def claim_specs(task, contract, claims):
    """Keep contract claims strict while allowing only current review finding IDs."""
    resolved, unknown = {}, set()
    for identifier, _ in claims:
        try:
            resolved[identifier] = spec_for(contract, task["repo"], identifier)
        except ValueError:
            unknown.add(identifier)
    found = finding_specs(task, contract, {identifier for identifier, _ in claims}, require_all=False) if task.get("findings") else {}
    require(unknown <= found.keys(), "Unknown criterion, check or current finding ID")
    for identifier in found.keys() & resolved.keys():
        require(found[identifier]["kind"] == resolved[identifier]["kind"],
                "Finding and contract claim have different verification kinds")
    resolved.update({identifier: found[identifier] for identifier in unknown})
    return resolved


def evidence_input(contract, repo, run_record, claims, environment, data_scope, *, specs=None):
    """Evidence fields derive from the contract, never from the implementer's free text."""
    kinds, declarations = set(), []
    for identifier, assertion in claims:
        spec = specs[identifier] if specs is not None else spec_for(contract, repo, identifier)
        kinds.add(spec["kind"])
        declarations.append(spec)
        state.text(assertion, "claim assertion")
    require(len(kinds) == 1, "All claims of one run must share one verification kind")
    first = declarations[0]
    for spec in declarations:
        if spec.get("argv"):
            require(run_record["command"] == shlex.join(spec["argv"]), "Run command differs from declared check")
    env = first.get("environment") or environment
    scope = first.get("data_scope") or data_scope
    require(env and scope, "Environment and data scope are required (contract or --environment/--data-scope)")
    kind = kinds.pop()
    status = "passed" if run_record["exit_code"] == 0 else "failed"
    return {"kind": kind, "status": status,
            "producer": "implementer", "command": run_record["command"], "exit_code": run_record["exit_code"],
            "environment": env, "data_scope": scope,
            "claims": [{"id": i, "assertion": a} for i, a in claims],
            "before_manifest": run_record["before_manifest"], "after_manifest": run_record["after_manifest"],
            "artifact_paths": [run_record["log"], *run_record.get("input_artifacts", [])],
            **({"assertion": "; ".join(assertion for _, assertion in claims)} if kind == "static" else {}),
            **({"reason": f"Command exited {run_record['exit_code']}; see its recorded log."} if status == "failed" else {}),
            **{field: run_record[field] for field in ("input_bindings", "deliverable_binding") if field in run_record}}


def record(task, name, claims, environment, data_scope):
    evidence = Path(task["evidence_dir"])
    execution_path = evidence / "runs" / f"{run_name(name)}.json"
    run_record = task_load(task, execution_path)
    parsed = []
    for item in claims:
        require("=" in item, "Claim must be ID=assertion")
        identifier, assertion = item.split("=", 1)
        parsed.append((identifier, assertion))
    contract = workflow.contract(task["contract"])
    specs = claim_specs(task, contract, parsed)
    body = evidence_input(contract, task["repo"], run_record, parsed, environment, data_scope, specs=specs)
    body["execution_record"] = str(execution_path)
    body["artifact_paths"].append(str(execution_path))
    request = evidence / "inputs" / f"{name}-record.json"
    state.write_once(pinned_evidence(task, request), body, pinned=True)
    target = evidence / "records" / f"{name}.json"
    argv = [sys.executable, "-I", "-B", str(HELPER), "record-evidence", "--contract", task["contract"],
            "--repo", task["repo"], "--file", str(request), "--out", str(target)]
    options = {}
    binding = state.controller_binding.current()
    if binding is not None:
        require(binding["contract_sha256"] is not None, "Evidence helper needs a selected contract hash")
        argv.append("--access-binding-stdin")
        options["input"] = json.dumps(binding)
    completed = subprocess.run(argv, capture_output=True, text=True, **options)
    require(completed.returncode == 0, "record-evidence refused: " + (completed.stdout + completed.stderr).strip())
    print(f"record {name}: {target}")


def preflight(task, plan_file):
    """Inspect planned operations without executing commands or creating artifacts."""
    operations = task_load(task, plan_file)
    require(isinstance(operations, list) and operations, "Preflight input must be a non-empty array")
    contract = workflow.contract(task["contract"])
    evidence = Path(task["evidence_dir"])
    planned_runs, planned_records = set(), set()
    results = []
    for index, operation in enumerate(operations):
        deferred = []
        try:
            require(isinstance(operation, dict), "Operation must be an object")
            kind = operation.get("op")
            if kind == "run":
                name = run_name(operation.get("name"))
                require(name not in planned_runs, f"Duplicate run: {name}")
                for path in (evidence / "runs" / f"{name}.json", evidence / "logs" / f"{name}.log",
                             evidence / "runs" / f"{name}-before.json", evidence / "runs" / f"{name}-after.json"):
                    require(not path.exists(), f"Run output already exists: {path}")
                if operation.get("check"):
                    run_check(contract, task["repo"], operation["check"])
                else:
                    argv = operation.get("argv")
                    require(isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv),
                            "Exploratory run needs a non-empty argv array")
                planned_runs.add(name)
                deferred.append("Command execution and outcome are not checked")
            elif kind == "record":
                name = run_name(operation.get("name"))
                require(name not in planned_records, f"Duplicate record: {name}")
                require(not (evidence / "records" / f"{name}.json").exists(), f"Evidence record already exists: {name}")
                claims = operation.get("claims")
                require(isinstance(claims, list) and claims, "Record needs claims")
                parsed = []
                for item in claims:
                    require(isinstance(item, str) and "=" in item, "Claim must be ID=assertion")
                    identifier, assertion = item.split("=", 1)
                    state.text(assertion, "claim assertion")
                    parsed.append((identifier, assertion))
                require(len({x[0] for x in parsed}) == len(parsed), "Duplicate claim ID")
                specs = claim_specs(task, contract, parsed)
                require(len({specs[x[0]]["kind"] for x in parsed}) == 1,
                        "All claims of one run must share one verification kind")
                run_path = evidence / "runs" / f"{name}.json"
                if run_path.is_file():
                    evidence_input(contract, task["repo"], task_load(task, run_path), parsed,
                                   operation.get("environment"), operation.get("data_scope"), specs=specs)
                else:
                    require(name in planned_runs, f"Missing run: {name}")
                    deferred.append("Run result, command binding and evidence validation are not checked")
                deferred.append("Claim truth and final evidence validity are not checked")
                planned_records.add(name)
            elif kind == "matrix":
                rows = task_load(task, operation.get("rows"))
                require(isinstance(rows, list) and rows, "Matrix input is a non-empty array of rows")
                for row in rows:
                    require(isinstance(row, dict) and isinstance(row.get("runs", []), list), "Invalid matrix row")
                    for name in row.get("runs", []):
                        run_name(name)
                        if not (evidence / "records" / f"{name}.json").is_file():
                            require(name in planned_records, f"No evidence record for run {name}")
                            deferred.append(f"Evidence record pending: {name}")
                deferred.append("Matrix semantics and source freshness are not checked")
            elif kind == "capsule-check":
                capsule_draft(operation.get("draft"), loader=lambda path: task_load(task, path))
                deferred.append("Capsule claims and source binding are not checked")
            else:
                raise ValueError(f"Unknown preflight operation: {kind}")
            results.append({"index": index, "op": kind, "status": "deferred" if deferred else "ready",
                            "limitations": deferred})
        except (ValueError, OSError, KeyError, TypeError) as error:
            results.append({"index": index, "op": operation.get("op") if isinstance(operation, dict) else None,
                            "status": "refused", "reason": str(error)})
    print(json.dumps(results, indent=2))
    require(all(result["status"] != "refused" for result in results), "Preflight refused one or more operations")


def evidence_paths(task, runs):
    paths = []
    for name in runs:
        path = Path(task["evidence_dir"]) / "records" / f"{run_name(name)}.json"
        require(path.is_file(), f"No evidence record for run {name}; run record first")
        paths.append(str(path))
    return paths


def matrix(task, rows_file, base_file=None):
    rows = task_load(task, rows_file)
    require(isinstance(rows, list) and rows, "Matrix input is a non-empty array of rows")
    key = "rows" if task.get("slice_id") else "criteria"
    out = []
    if base_file:
        base = task_load(task, workflow.absolute_file(base_file, {"_read_policy": task["read_policy"]}))
        workflow.bound(task_load(task, task["contract"]), task["repo"], base)
        require(base.get("slice_id") == task.get("slice_id"), "Matrix base belongs to another slice")
        require(isinstance(base.get(key), list), "Matrix base lacks rows")
        out = list(base[key])
    identity = lambda row: (row.get("criterion_id"), row.get("part")) if task.get("slice_id") else row.get("criterion_id")
    replacements = set()
    for row in rows:
        row_id = identity(row)
        require(row_id not in replacements, "Duplicate matrix replacement")
        replacements.add(row_id)
        entry = {key: value for key, value in row.items() if key != "runs"}
        entry["evidence_paths"] = evidence_paths(task, row.get("runs", []))
        if base_file:
            matches = [i for i, old in enumerate(out) if identity(old) == row_id]
            if not matches and task.get("slice_id") is None:
                # A fix amendment can add a criterion after the base matrix
                # was created. Preserve the old rows and append only a real,
                # applicable approved addition, never a fabricated requirement.
                value = workflow.contract(task["contract"])
                additions = {criterion["id"] for record in value.get("_fix_amendments", [])
                             for criterion in record["criteria"] if task["repo"] in criterion["repos"]}
                require(row_id in additions and "replaces_evidence_paths" not in row,
                        "New matrix row must name an approved fix amendment")
                out.append(entry)
                continue
            require(len(matches) == 1, "Matrix replacement must name one existing row")
            require(row.get("replaces_evidence_paths") == out[matches[0]].get("evidence_paths"),
                    "Matrix replacement must name previous evidence")
            entry.pop("replaces_evidence_paths", None)
            out[matches[0]] = entry
            continue
        out.append(entry)
    body = {"schema_version": workflow.VERSION, "run_id": task_load(task, task["contract"])["run_id"],
            "repo": task["repo"], key: out}
    if task.get("slice_id"):
        body["slice_id"] = task["slice_id"]
    target = next_free(Path(task["evidence_dir"]) / "matrix", ".json")
    state.write_once(pinned_evidence(task, target), body, pinned=True)
    print(f"matrix: {target}")


def applied(task, result_file):
    result = task_load(task, result_file)
    findings = task_load(task, task["findings"])
    kinds = {f["id"]: f["verification_kind"] for f in findings["findings"]}
    contract = task_load(task, task["contract"])
    body = {"schema_version": workflow.VERSION, "run_id": contract["run_id"], "repo": task["repo"],
            "round": findings["round"], "applied": [], "failed": [], "skipped": []}
    for entry in result.get("applied", []):
        require(entry.get("id") in kinds, f"Applied id not in findings: {entry.get('id')}")
        body["applied"].append({"id": entry["id"], "verified": entry.get("verified"),
                                "verification_kind": kinds[entry["id"]],
                                "evidence_paths": evidence_paths(task, entry.get("runs", []))})
    for group in ("failed", "skipped"):
        for entry in result.get(group, []):
            body[group].append({"id": entry.get("id"), "reason": entry.get("reason")})
    state.applied(body, findings)
    target = Path(task["round_dir"]) / f"round-{findings['round']}-applied.json"
    state.write_once(task["_pinned_round_dir"] / target.name, body, pinned=True)
    print(f"applied: {target}")


def git_changes(root):
    if not (Path(root) / ".git").exists():
        return None
    completed = subprocess.run(["git", "-C", root, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                               capture_output=True)
    require(completed.returncode == 0, "git status failed for scope check")
    entries = completed.stdout.decode().split("\0")
    paths = set()
    for entry in entries:
        if len(entry) > 3:
            paths.add(entry[3:])
    return paths


def scope_check(task, *, reconcile=False, before_link=None, observe_only=False):
    root = Path(task["repo_path"]).absolute()
    read_excludes = task.get("read_excludes", [])
    policies = task.get("read_policy", ())
    pinned = bool(read_excludes or policies)
    marker = (state.guard_excluded_paths(root / ".git", policies, pinned=True) if policies else
              state.guard_excluded_path(root / ".git", root, read_excludes, pinned=pinned))
    try:
        state.capture_lstat(marker) if pinned else marker.stat()
        is_git = True
    except FileNotFoundError:
        is_git = False
    events = workflow.history(Path(task["contract"]).resolve().parent / task["repo"])
    names = state.PathNames(root.resolve(), read_excludes)
    journal = state.touched_scope.read(state, task["_pinned_touched"], task["repo"], root.resolve(),
                                       task["_pinned_baseline_dir"], policies)
    observed = state.touched_scope.observations(state, journal, root.resolve(), task["_pinned_baseline_dir"], policies) if journal else set()
    if journal:
        observed |= {path for path, entry in journal["prepared"].items() if "adoption_path" in entry}
    touched = set(task["touched_list"])
    prepared = set(journal["prepared"]) if journal else set()
    if journal:
        expected = journal["initial"] | journal["confirmed"]
        require(touched <= expected, "Touched scope contains unconfirmed paths")
        touched |= expected | observed
    changed = None
    inventory_binding = None
    protected_unchanged = set()
    accepted = set()
    if events:
        initial_path = events[0][2].get("initial_manifest")
        require(initial_path, "Initialized state lacks initial manifest")
        initial = state.checked_manifest(initial_path)
        dependencies, excludes = workflow.capture_policy(task["contract"], task["repo"])
        scope = set(initial["files"]) | touched | prepared | set(dependencies)
        if task.get("slice_author_phase_id"):
            identifier = task["slice_author_phase_id"]
            require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                    "Invalid slice author phase ID")
            contract_value = workflow.contract(task["contract"])
            start_path = Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json")
            start = workflow.guarded_load(start_path, contract_value)
            require(isinstance(start, dict) and start.get("event") == "phase-start"
                    and start.get("phase") in {"implement", "review-fix", "gate-fix"} and start.get("phase_id") == identifier
                    and start.get("run_id") == contract_value["run_id"] and start.get("repo") == task["repo"]
                    and start.get("slice_id") == task.get("slice_id"), "Invalid slice scope source boundary")
            if task.get("integration_checkpoint_path") and (not task.get("repo_refresh_phase_id") or (task.get("repo_refresh_all") and not task.get("repo_refresh_followup_all"))):
                integration_context(task, contract_value, started=True)
                binding = start.get("slice_integration_source")
                require(isinstance(binding, dict) and isinstance(binding.get("start_manifest"), str),
                        "Missing slice integration source")
                observation = {"manifest": workflow.manifest(contract_value, task["repo"], binding["start_manifest"])}
            else:
                observation = start.get("slice_repair_source" if start["phase"] in {"review-fix", "gate-fix"} else "slice_author_source")
            require(isinstance(observation, dict) and isinstance(observation.get("manifest"), dict)
                    and isinstance(observation["manifest"].get("files"), dict), "Missing slice scope source")
            scope.update(observation["manifest"]["files"])
        scope = sorted(scope)
        current = state.capture(root, scope, excludes, read_excludes, policies=policies)
        require(initial["repo_path"] == current["repo_path"], "Initial manifest belongs to another repo")
        inventory_path = events[0][2].get("non_git_inventory_path")
        if inventory_path is not None:
            value = workflow.contract(task["contract"])
            require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True,
                    "Unexpected complete non-Git inventory")
            record = task_load(task, inventory_path)
            require(events[0][2].get("artifact_hashes", {}).get(inventory_path) == workflow.guarded_sha(inventory_path, value)
                    and events[0][2].get("non_git_inventory_sha256") == workflow.guarded_sha(inventory_path, value)
                    and record.get("run_id") == events[0][2]["run_id"] and record.get("repo") == task["repo"],
                    "Non-Git inventory binding changed")
            initial = record["source"]
            workflow.non_git_inventory.validate_manifest(initial, state=state)
            current = workflow.capture_non_git_inventory(value, task["repo"])
            inventory_binding = {"path": inventory_path, "sha256": events[0][2]["non_git_inventory_sha256"]}
        elif (task.get("slice_author_phase_id") and start.get("phase") == "implement"
              and start.get("slice_author_git_source") is not None
              and events[0][2].get("git_slice_baselines_path") is not None):
            value = workflow.contract(task["contract"])
            git_author = workflow._load_internal("git_initial_slice_author")
            git_author.verify(start.get("slice_author_git_source"), task["contract"], value, task["repo"], task["slice_id"],
                              task["slice_author_phase_id"], workflow=workflow)
            genesis = git_author.inventory.genesis(task["contract"], value, task["repo"], workflow=workflow)
            initial = genesis["source"]
            current = git_author.inventory.capture(value, task["repo"], workflow=workflow)
            inventory_binding = {"path": genesis["path"], "sha256": genesis["sha256"]}
        elif ((task.get("slice_plan_gap") is True or task.get("slice_failed_check") is True)
              and task.get("slice_author_phase_id")
              and start.get("slice_git_integration_inventory") is not None):
            value = workflow.contract(task["contract"])
            git = workflow._load_internal("git_slice_inventory")
            git.verify_observation(start["slice_git_integration_inventory"], value, task["repo"], task["slice_id"],
                                   task["slice_author_phase_id"], task["contract"],
                                   task["integration_checkpoint_sha256"], workflow=workflow)
            genesis = git.genesis(task["contract"], value, task["repo"], workflow=workflow)
            initial = genesis["source"]
            current = git.capture(value, task["repo"], workflow=workflow)
            inventory_binding = {"path": genesis["path"], "sha256": genesis["sha256"]}
        elif not task.get("slice_id") and events[0][2].get("git_worktree_inventory_path") is not None:
            identifier = Path(task["_task_path"]).stem
            start_path = Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json")
            value = workflow.contract(task["contract"])
            if workflow.guarded_exists(start_path, value):
                boundary = workflow.guarded_load(start_path, value)
                if boundary.get("phase") == "implement" and boundary.get("author_git_source") is not None:
                    git_author = workflow._load_internal("git_initial_author")
                    started = git_author.verify(boundary["author_git_source"], task["contract"], value, task["repo"], identifier,
                                                workflow=workflow)
                    genesis = git_author.genesis(task["contract"], value, task["repo"], workflow=workflow)
                    initial = genesis["source"]
                    current = git_author.inventory.capture(value["repo_paths"][task["repo"]], Path(task["contract"]).parent,
                                                           value, task["repo"], workflow=workflow)
                    inventory_binding = {"path": genesis["path"], "sha256": genesis["sha256"]}
                    recorded = git_author.last_recorded_source(task["contract"], value, task["repo"], workflow=workflow)
                    start_files, current_files = names.files(started["files"]), names.files(current["files"])
                    protected_unchanged = {key for key in names.keys(recorded["protected_paths"])
                        if start_files.get(key, state.MISSING) == current_files.get(key, state.MISSING)}
                elif boundary.get("phase") in {"review-fix", "gate-fix"} and boundary.get("writer_git_source") is not None:
                    git_author = workflow._load_internal("git_initial_author")
                    initial = git_author.verify(boundary["writer_git_source"], task["contract"], value, task["repo"], identifier,
                                                workflow=workflow)
                    current = git_author.inventory.capture(value["repo_paths"][task["repo"]], Path(task["contract"]).parent,
                                                           value, task["repo"], workflow=workflow)
        path_keys = names.changed(initial, current, missing=state.MISSING) - protected_unchanged
        spellings = names.spellings(initial["files"].keys() | current["files"].keys() | touched | prepared)
        accepted = set()
        if task.get("slice_author_phase_id"):
            identifier = task["slice_author_phase_id"]
            require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                    "Invalid slice author phase ID")
            value = workflow.contract(task["contract"])
            start_path = Path(task["contract"]).parent / "telemetry" / (identifier + "-start.json")
            start = workflow.guarded_load(start_path, value)
            require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True
                    and task.get("slice_id") and isinstance(start, dict)
                    and start.get("event") == "phase-start" and start.get("phase") in {"implement", "review-fix", "gate-fix"}
                    and start.get("phase_id") == identifier and start.get("run_id") == value["run_id"]
                    and start.get("repo") == task["repo"] and start.get("slice_id") == task["slice_id"],
                    "Slice scope check lacks its bound author phase")
            if task.get("integration_checkpoint_path") and (not task.get("repo_refresh_phase_id") or (task.get("repo_refresh_all") and not task.get("repo_refresh_followup_all"))):
                integration_context(task, value, started=True)
                binding = start.get("slice_integration_source")
                require(isinstance(binding, dict) and isinstance(binding.get("start_manifest"), str),
                        "Missing slice integration source")
                source = workflow.manifest(value, task["repo"], binding["start_manifest"])
                initial_files, start_files, current_files = (names.files(item["files"]) for item in (initial, source, current))
                accepted = {key for key in path_keys if key in start_files
                            and start_files.get(key, state.MISSING) == current_files.get(key, state.MISSING)
                            and start_files.get(key, state.MISSING) != initial_files.get(key, state.MISSING)}
            else:
                repairing = start["phase"] in {"review-fix", "gate-fix"}
                observation = start.get("slice_repair_source" if repairing else "slice_author_source")
                require(isinstance(observation, dict), "Slice scope check lacks its source observation")
                allowed = ()
                partial = None
                if repairing:
                    require(observation.get("repair_state") == {"path": start.get("previous_state_path"),
                            "sha256": start.get("previous_state_sha256")}, "Slice repair scope predecessor changed")
                    if start["phase"] == "review-fix":
                        repair_retry = workflow._load_internal("slice_repair_retry")
                        previous_path = start["previous_state_path"]
                        previous = workflow.guarded_load(previous_path, value)
                        base = repair_retry.base_identifier(previous_path, value, workflow=workflow)
                        match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
                        if match:
                            _, _, partial, recovery = repair_retry.validate_chain(task["contract"], value, task["repo"],
                                task["slice_id"], previous_path, previous, int(match.group(1)), start["at"], workflow=workflow)
                            require(start.get("repair_recovery_path") == recovery, "Slice repair recovery changed")
                    else:
                        require(isinstance(observation.get("gate_failure"), dict), "Slice gate repair needs its bound failure")
                        base = "auto-slice-gate-fix-" + start["gate_reservation_state_sha256"]
                        match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
                        require(identifier == base or match is not None, "Invalid slice gate retry phase")
                        recovery = None
                        if match:
                            previous = workflow.guarded_load(start["previous_state_path"], value)
                            _, _, partial, recovery, allowed, _, _ = workflow._load_internal("slice_gate_retry").validate_chain(task["contract"], value, task["repo"],
                                task["slice_id"], start["previous_state_path"], previous, start["gate_reservation_state_path"],
                                int(match.group(1)), start["at"], workflow=workflow)
                        require(start.get("repair_recovery_path") == recovery, "Slice gate repair recovery changed")
                else:
                    base = slice_author_retry.base_identifier(value, task["repo"], task["slice_id"], observation["ready_state"],
                                                               observation["schedule_sha256"], state=state)
                    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
                    if match:
                        _, prior, reference, _ = slice_author_retry.validate_chain(task["contract"], value, task["repo"],
                            task["slice_id"], base, int(match.group(1)), start["at"], workflow=workflow)
                        require(start.get("slice_author_retry") == reference and observation == prior["observation"],
                                "Slice scope check retry binding changed")
                        allowed = slice_author_retry.allowed_paths(prior)
                    else:
                        require(start.get("slice_author_retry") is None, "Unexpected slice scope retry binding")
                accepted = slice_author_binding.current_accepted_keys(task["contract"], value, task["repo"], task["slice_id"],
                    observation, start["at"], current, workflow=workflow, allowed_touched=allowed, partial_source=partial)
        outside = sorted(p for p in path_keys - accepted
                         if not any(workflow.in_scope(path, task["write_scope"], names) for path in spellings[p]))
        unowned = sorted(path_keys - names.keys(touched) - accepted)
        changed = path_keys
    else:
        require(not pinned and is_git, "scope-check requires initialized history")
        changed = git_changes(task["repo_path"])
        outside = sorted(p for p in changed if not workflow.in_scope(p, task["write_scope"], names))
        unowned = sorted(names.keys(changed) - names.keys(touched))
    if reconcile:
        require(inventory_binding is not None, "Scope reconciliation requires a complete bound source inventory")
        require(not outside, "Scope reconciliation cannot extend write_scope")
    else:
        print(f"changed={len(changed)} touched={len(touched)}")
        for path in outside:
            print(f"OUTSIDE write_scope: {path}")
        for path in unowned:
            print(f"NOT in touched: {path}")
    if journal and not observe_only:
        for path in sorted(observed):
            if (task.get("slice_failed_check") is True and path in journal["confirmed"]
                    and names.key(path) in accepted):
                # This path was already confirmed by the original author and
                # has not changed since the repair's starting observation.
                continue
            require(workflow.in_scope(path, task["write_scope"], names), f"Outside write_scope: {path}")
            state.touched_scope.write_record(state, journal, "confirmed", path, {"path": path}, policies,
                                             before_link=before_link)
        state.touched_scope.publish(state, task["_pinned_touched"], touched, before_replace=before_link)
    if reconcile:
        print(json.dumps({"schema_version": 1, "unowned_paths": unowned, "source": current,
                          "inventory": inventory_binding}, sort_keys=True))
        return
    require(not outside and not unowned, "Scope violations; resolve ownership before continuing: "
            + ", ".join(sorted(set(outside) | set(unowned))))
    print("scope-check ok")


def capsule_draft(draft_file, *, loader=state.load):
    """Shape check only: the author's text, never the binding fields the orchestrator writes."""
    return capsule_rules.validate(loader(draft_file), require=require)


def capsule_check(draft_file):
    capsule_draft(draft_file)
    print(f"capsule-check ok: {draft_file}")


def capsule(task, draft_file, agent_id, out=None, *, before_link=None):
    """Sealed by the orchestrator with the agent identity it observed; the agent cannot name its own author."""
    require(isinstance(agent_id, str) and agent_id.strip(), "capsule needs --agent-id of the author that wrote it")
    draft = capsule_draft(draft_file, loader=lambda path: task_load(task, path))
    contract = task_load(task, task["contract"])
    # The helper binds a capsule to its own fingerprint scope; a repo task must name the scope file it uses.
    require(task.get("slice_id") or task.get("scope_file"), "Repo capsule needs scope_file in the task")
    # Same scope the helper fingerprints: a slice uses its touched list, a repo its scope file, plus dependencies.
    base = (workflow.scope_input(task["scope_file"], contract)
            if task.get("scope_file") and not task.get("slice_id") else task["touched_list"])
    scope = sorted(set(base) | set(task["source_scope_list"]))
    _, excludes = workflow.capture_policy(task["contract"], task["repo"])
    manifest = state.capture(task["repo_path"], scope, excludes, task.get("read_excludes", []),
                             policies=task.get("read_policy", ()))
    directory = Path(task["evidence_dir"]) / "capsules"
    target = Path(out) if out is not None else next_free(directory, ".json")
    if out is not None:
        require(target.is_absolute() and target.parent == directory and re.fullmatch(r"[A-Za-z0-9_-]+\.json", target.name),
                "Capsule output must be a named JSON file in the task's capsules directory")
    sidecar = directory / (target.stem + ".manifest.json")
    def publish(path, expected):
        try:
            state.write_once(pinned_evidence(task, path), expected, pinned=True, before_link=before_link)
        except FileExistsError:
            require(out is not None and task_load(task, path) == expected,
                    "Existing capsule artifact differs from the requested author or source")
    if out is not None:
        intent = directory / (target.stem + ".intent.json")
        publish(intent, {"schema_version": 1, "run_id": contract["run_id"], "repo": task["repo"],
                         "target": str(target), "written_by": agent_id, "source_fingerprint": manifest["fingerprint"],
                         "draft": draft, **({"slice_id": task["slice_id"]} if task.get("slice_id") else {})})
    publish(sidecar, manifest)
    value = {**draft, "schema_version": workflow.VERSION, "run_id": contract["run_id"], "repo": task["repo"],
             "written_by": agent_id, "source_fingerprint": manifest["fingerprint"],
             "manifest_path": str(sidecar)}
    if task.get("slice_id"):
        value["slice_id"] = task["slice_id"]
    publish(target, value)
    print(f"capsule: {target}")


def since_capsule(task, capsule_file):
    value = task_load(task, capsule_file)
    manifest = state.checked_manifest(value["manifest_path"], loader=lambda path: task_load(task, path))
    require(manifest["fingerprint"] == value["source_fingerprint"], "Capsule fingerprint mismatch")
    contract = task_load(task, task["contract"])
    base = (workflow.scope_input(task["scope_file"], contract)
            if task.get("scope_file") and not task.get("slice_id") else task["touched_list"])
    _, excludes = workflow.capture_policy(task["contract"], task["repo"])
    current = state.capture(task["repo_path"], sorted(set(base) | set(task["source_scope_list"])), excludes,
                            task.get("read_excludes", []), policies=task.get("read_policy", ()))
    read_excludes = task.get("read_excludes", [])
    if state.same_source(manifest, current, read_excludes):
        print("no change since capsule")
        return
    changed = sorted(state.PathNames(current["repo_path"], read_excludes).changed(manifest, current))
    for path in changed:
        print(f"changed since capsule: {path}")


def init_task(args):
    """Orchestrator step before each spawn or resume: writes the task file the implementer reads."""
    policies = state.contract_read_policy(args.contract)
    guarded = state.guard_excluded_paths(Path(args.contract).absolute(), policies, pinned=bool(policies))
    contract_path = str(guarded if policies else guarded.resolve())
    contract = workflow.contract(contract_path)
    workflow.slicer.require_setup(state, Path(contract_path), contract, workflow.read_policy(contract))
    require(args.repo in contract["repos"], f"Unknown repo: {args.repo}")
    workflow.require_unreserved(contract, contract_path, args.repo)
    for path in (args.touched, args.baseline, args.evidence_dir, args.out):
        workflow.require_writable_run(path, contract_path, contract)
    if args.round_dir:
        workflow.require_writable_run(args.round_dir, contract_path, contract)
    out = workflow.guarded_resolve(Path(args.out).absolute(), contract)
    workflow.require_writable_run(out, contract_path, contract)
    require(out.is_relative_to(Path(contract_path).parent.resolve()), "--out must lie inside the run directory")
    require(bool(args.slice) != bool(args.scope_file), "Give exactly one of --slice or --scope-file")
    require(bool(args.findings) == bool(args.round_dir), "--findings and --round-dir go together")
    if args.slice:
        require(args.schedule, "--slice needs --schedule")
        if "slicer_proposals" in contract:
            declared = contract["slice_schedules"].get(args.repo)
            require(declared and declared["path"] == args.schedule, "--schedule needs the exact approved schedule")
            item = workflow.selected_slice(contract, args.repo, args.slice, args.schedule)
        else:
            plan = state.load(Path(args.schedule).resolve())
            item = next((entry for entry in plan["slices"] if entry["id"] == args.slice), None)
            require(item, f"Unknown slice: {args.slice}")
        write_scope = item["write_scope"]
    else:
        # Repo-level writes are bounded by the scope file and touched list, not by a pattern here.
        write_scope = ["**"]
    touched = workflow.guarded_resolve(Path(args.touched).absolute(), contract)
    workflow.require_writable_run(touched, contract_path, contract)
    if not touched.exists():
        state.write_once(touched, [], pinned=True)
    task = {"contract": contract_path, "repo": args.repo, "repo_path": contract["repo_paths"][args.repo],
            "baseline_dir": str(workflow.guarded_resolve(Path(args.baseline).absolute(), contract)), "touched": str(touched),
            "write_scope": write_scope, "evidence_dir": str(workflow.guarded_resolve(Path(args.evidence_dir).absolute(), contract))}
    for field in ("baseline_dir", "evidence_dir"):
        workflow.require_writable_run(task[field], contract_path, contract)
    if args.scope_file:
        task["scope_file"] = str(Path(args.scope_file).resolve())
    if args.source_scope:
        task["source_scope"] = str(Path(args.source_scope).resolve())
    if args.slice:
        task["slice_id"] = args.slice
    if args.slice_phase_id:
        require(args.slice and re.fullmatch(r"[A-Za-z0-9_-]+", args.slice_phase_id)
                and contract.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True
                and out == Path(contract_path).parent / "tasks" / (args.slice_phase_id +
                    ("-repo-final.json" if args.integration_final_refresh else "-repo-refresh.json" if args.integration_followup else ".json")),
                "Slice author phase requires its bound task path and policy")
        task["slice_author_phase_id"] = args.slice_phase_id
    if args.integration_followup:
        require(args.integration_checkpoint and args.slice_phase_id, "Repo refresh needs an integration checkpoint and slice phase")
        task["repo_refresh_phase_id"] = args.slice_phase_id
    if args.integration_followup_all:
        require(args.integration_followup, "All-findings follow-up requires a follow-up task")
        task["repo_refresh_all"] = True
        task["repo_refresh_followup_all"] = True
    if args.integration_final_refresh:
        require(not args.integration_followup and args.integration_checkpoint and args.slice_phase_id,
                "Repo final refresh needs an integration checkpoint and slice phase")
        task["repo_refresh_phase_id"] = args.slice_phase_id
        task["repo_refresh_all"] = True
    if args.findings:
        task["findings"] = str(Path(args.findings).resolve())
        task["round_dir"] = str(workflow.guarded_resolve(Path(args.round_dir).absolute(), contract))
        workflow.require_writable_run(task["round_dir"], contract_path, contract)
    if args.integration_checkpoint:
        require(args.slice and args.slice_phase_id, "Integration task needs a slice and phase")
        checkpoint_path = workflow.guarded_resolve(Path(args.integration_checkpoint).absolute(), contract)
        task["integration_checkpoint_path"] = str(checkpoint_path)
        task["integration_checkpoint_sha256"] = workflow.guarded_sha(checkpoint_path, contract)
        checkpoint = workflow.guarded_load(checkpoint_path, contract)
        require(isinstance(checkpoint, dict) and isinstance(checkpoint.get("authorization_path"), str),
                "Invalid integration task checkpoint")
        authorization = workflow.guarded_load(checkpoint["authorization_path"], contract)
        if isinstance(authorization, dict) and authorization.get("kind") in {"autonomous-slice-failed-check-v1", "autonomous-slice-failed-check-v2"}:
            require(not args.findings and not args.integration_followup and not args.integration_final_refresh,
                    "Slice failed-check task cannot use review findings")
            scopes = authorization.get("write_scopes")
            require(isinstance(scopes, dict), "Invalid failed-check write scopes")
            scope = scopes.get(args.slice)
            require(isinstance(scope, list) and scope, "Slice has no authorized failed-check scope")
            task["write_scope"] = scope
            task["slice_failed_check"] = True
        elif isinstance(authorization, dict) and authorization.get("kind") == "autonomous-slice-plan-gap-v1":
            require(not args.findings and not args.integration_followup and not args.integration_final_refresh,
                    "Slice plan-gap task cannot use review findings")
            task["slice_plan_gap"] = True
        else:
            require(args.findings, "Integration task needs a review")
        integration_context(task, contract, started=False)
    state.write_once(out, task, pinned=True)
    print(f"init-task: {out}")


def parser():
    main = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    main.add_argument("--task")
    main.add_argument("--access-binding-stdin", action="store_true", help=argparse.SUPPRESS)
    commands = main.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("init-task")
    sub.add_argument("--contract", required=True)
    sub.add_argument("--repo", required=True)
    sub.add_argument("--touched", required=True)
    sub.add_argument("--baseline", required=True)
    sub.add_argument("--evidence-dir", required=True)
    sub.add_argument("--out", required=True)
    sub.add_argument("--scope-file")
    sub.add_argument("--source-scope")
    sub.add_argument("--slice")
    sub.add_argument("--schedule")
    sub.add_argument("--slice-phase-id")
    sub.add_argument("--integration-checkpoint")
    sub.add_argument("--integration-followup", action="store_true")
    sub.add_argument("--integration-followup-all", action="store_true")
    sub.add_argument("--integration-final-refresh", action="store_true")
    sub.add_argument("--findings")
    sub.add_argument("--round-dir")
    sub = commands.add_parser("capsule-check")
    sub.add_argument("draft")
    sub = commands.add_parser("begin-edit")
    sub.add_argument("paths", nargs="+")
    sub = commands.add_parser("adopt-edit")
    sub.add_argument("paths", nargs="+")
    sub = commands.add_parser("check-file")
    sub.add_argument("paths", nargs="+")
    sub = commands.add_parser("run")
    sub.add_argument("name")
    sub.add_argument("--check")
    sub.add_argument("--deliverable-manifest")
    sub.add_argument("argv", nargs="*")
    sub = commands.add_parser("record")
    sub.add_argument("name")
    sub.add_argument("--claim", action="append", required=True)
    sub.add_argument("--environment")
    sub.add_argument("--data-scope")
    sub = commands.add_parser("matrix")
    sub.add_argument("rows")
    sub.add_argument("--base")
    sub = commands.add_parser("applied")
    sub.add_argument("result")
    sub = commands.add_parser("preflight")
    sub.add_argument("plan")
    sub = commands.add_parser("scope-check")
    sub.add_argument("--reconcile", action="store_true")
    sub.add_argument("--observe-only", action="store_true", help=argparse.SUPPRESS)
    sub.add_argument("--autonomous-deadline", action="store_true", help=argparse.SUPPRESS)
    sub = commands.add_parser("capsule")
    sub.add_argument("draft")
    sub.add_argument("--agent-id", required=True)
    sub.add_argument("--out")
    sub.add_argument("--autonomous-deadline", action="store_true", help=argparse.SUPPRESS)
    sub = commands.add_parser("since-capsule")
    sub.add_argument("capsule")
    return main


def main(argv):
    args = parser().parse_args(argv)
    if args.access_binding_stdin:
        raw_binding = sys.stdin.read(1048577)
        require(len(raw_binding) <= 1048576, "Helper access binding is too large")
        state.configure_helper_binding(json.loads(raw_binding))
        workflow.configure_helper_binding(state._helper_access_binding)
        if args.command == "init-task":
            require(Path(args.contract).absolute() == Path(state._helper_access_binding["contract_path"]),
                    "Helper access binding names a different contract")
        with state.controller_binding.scope(state._helper_access_binding["contract_path"],
                                            state._helper_access_binding["inherited_policy"],
                                            state._helper_access_binding["contract_sha256"]):
            return main_dispatch(args)
    return main_dispatch(args)


def main_dispatch(args):
    if args.command == "init-task":
        policies = state.contract_read_policy(args.contract)
        source = state.guard_excluded_paths(Path(args.contract).absolute(), policies, pinned=bool(policies))
        if not policies:
            source = source.resolve()
        root = source.parent
        state.guard_excluded_paths(root, policies, pinned=bool(policies))
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            init_task(args)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return
    if args.command == "capsule-check":
        capsule_check(args.draft)
        return
    require(args.task, "--task is required for this command")
    if args.command in {"scope-check", "capsule"} and args.autonomous_deadline:
        selected = state.controller_binding.current()
        require(isinstance(selected, dict) and selected.get("contract_sha256"),
                "Autonomous publication requires the selected controller binding")
    if args.command == "scope-check" and args.observe_only:
        require(args.reconcile, "Read-only scope observation requires reconciliation mode")
    publication_guard = None
    if args.command in {"record", "matrix", "applied", "capsule"}:
        task = load_task_input(args.task)
        if args.command == "capsule" and args.autonomous_deadline:
            publication_guard, publication_deadline = state.autonomous_publication_guard(workflow, task["contract"])
            publication_guard()
        options = {"before_link": publication_guard, "deadline": publication_deadline} if publication_guard is not None else {}
        workflow.mark_work_started(task["contract"], task["repo"], **options)
    task = task_file(args.task)
    scope_deadline = None
    if args.command == "scope-check" and args.autonomous_deadline:
        publication_guard, scope_deadline = state.autonomous_publication_guard(workflow, task["contract"])
    if args.command == "scope-check" and args.observe_only:
        observation_deadline = datetime.now(timezone.utc) + timedelta(seconds=1)
        scope_deadline = min(scope_deadline, observation_deadline) if scope_deadline else observation_deadline
    if args.command in {"begin-edit", "adopt-edit", "scope-check"}:
        if args.command in {"begin-edit", "adopt-edit"}:
            names = state.PathNames(Path(task["repo_path"]).resolve())
            for path in args.paths:
                require_readable(task, path)
                require(workflow.in_scope(path, task["write_scope"], names), f"Outside write_scope: {path}")
            workflow.mark_work_started(task["contract"], task["repo"])
        guard = workflow._load_internal("failed_check_lock").hold(task["contract"], workflow=workflow,
                                                                 deadline=scope_deadline,
                                                                 create=not (args.command == "scope-check" and args.observe_only))
        with guard:
            with state.open_directory(task["_pinned_touched"].parent,
                                      create=not (args.command == "scope-check" and args.observe_only)) as descriptor:
                if scope_deadline is None:
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                else:
                    while True:
                        if datetime.now(timezone.utc) >= scope_deadline:
                            raise TimeoutError("Original autonomous deadline reached while waiting for scope lock")
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            time.sleep(.05)
                try:
                    task = task_file(args.task)
                    if args.command in {"begin-edit", "adopt-edit"}:
                        begin_edit(task, args.paths, work_started=True, adopt=args.command == "adopt-edit")
                    else:
                        if workflow.pending_slice_failed_check(task["contract"], task["repo"]):
                            value = workflow.contract(task["contract"])
                            if task.get("slice_failed_check") is True:
                                integration_context(task, value, started=True)
                            else:
                                identifier = task.get("slice_author_phase_id")
                                require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                                        "A failed-check repair reserves this repository")
                                reserved = workflow.pending_slice_failed_check(task["contract"], task["repo"])
                                boundary = workflow._load_internal("direct_check_boundary")
                                require(boundary.reserved_review_task(task["contract"], value, task["repo"], task["slice_id"],
                                            identifier, Path(task["_task_path"]), reserved, workflow=workflow)
                                        or boundary.reserved_gate_task(task["contract"], value, task["repo"], task["slice_id"],
                                            identifier, Path(task["_task_path"]), reserved, workflow=workflow),
                                    "Failed-check review repair task changed")
                        scope_check(task, reconcile=args.reconcile, before_link=publication_guard,
                                    observe_only=args.observe_only)
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        return
    if args.command == "check-file":
        check_file(task, args.paths)
    elif args.command == "run":
        command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        selected = run_check(task_load(task, task["contract"]), task["repo"], args.check) if args.check else command
        command_sha256 = command_identity(selected)
        with workflow._load_internal("direct_check_boundary").track(task["contract"], task["repo"], task["evidence_dir"],
                                                                    "task-run", workflow=workflow, slice_id=task.get("slice_id"),
                                                                    author_phase_id=task.get("slice_author_phase_id"),
                                                                    author_task_path=task["_task_path"], command_sha256=command_sha256) as boundary:
            run(task, args.name, command, args.check, args.deliverable_manifest, boundary=boundary)
    elif args.command == "record":
        record(task, args.name, args.claim, args.environment, args.data_scope)
    elif args.command == "matrix":
        matrix(task, args.rows, args.base)
    elif args.command == "applied":
        applied(task, args.result)
    elif args.command == "preflight":
        preflight(task, args.plan)
    elif args.command == "capsule":
        capsule(task, args.draft, args.agent_id, out=args.out, before_link=publication_guard)
    elif args.command == "since-capsule":
        since_capsule(task, args.capsule)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, KeyError) as error:
        print(f"refused: {error}", file=sys.stderr)
        sys.exit(2)

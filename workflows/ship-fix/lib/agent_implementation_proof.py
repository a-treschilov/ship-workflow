"""Bind an implementation transition to its observed author and handoff."""

import importlib.util
import os
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, NamedTuple


def load(name):
    spec = importlib.util.spec_from_file_location("ship_implementation_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_implementation_result")
capsule_rules = load("capsule_rules")
retry = load("agent_implementation_retry")


class Access(NamedTuple):
    agent_operation_seals: Any
    event_manifest: Any
    gate_failure_proof: Any
    gap_assessment_proof: Any
    guard_path: Any
    in_scope: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    repo_read_excludes: Any
    require: Any
    state: Any
    timestamp: Any


def git_recorded_source(contract_path, value, repo, previous, initial, inventory_sha, *, access):
    git_author = load("git_initial_author")
    path = previous.get("git_worktree_observation_path")
    access.require(isinstance(path, str) and previous.get("artifact_hashes", {}).get(path) == access.guarded_sha(path, value),
                   "Git ready-state observation changed")
    target = Path(path)
    access.guard_path(target, value)
    record, _ = agent.operation_journal.read(target)
    access.require(target.is_absolute() and target.parent == Path(contract_path).parent / repo / "git-inventory-observations"
                   and isinstance(record, dict)
                   and set(record) == {"schema_version", "run_id", "repo", "inventory_sha256", "source"}
                   and record.get("schema_version") == 1 and record.get("run_id") == value["run_id"]
                   and record.get("repo") == repo and record.get("inventory_sha256") == inventory_sha
                   and target.name == "source-" + access.state.digest(record) + ".json", "Invalid Git ready-state observation")
    source = record.get("source")
    scoped = access.event_manifest(value, repo, previous)
    visible, protected = git_author.inventory.classify_unowned(initial, source, previous.get("scope", []), scoped,
        state=access.state, read_excludes=access.repo_read_excludes(value, repo))
    access.require(not visible and previous.get("git_worktree_protected_paths", []) == protected,
                   "Git ready state contains unresolved visible work")
    return source, protected


def verify_git_protection(record, contract_path, value, repo, phase_id, protected, *, access):
    if not protected:
        access.require("protected_paths" not in record and "protection" not in record, "Unexpected protected Git baseline")
        return []
    access.require(record.get("protected_paths") == protected and isinstance(record.get("protection"), dict),
                   "Git author did not preserve protected work")
    def guarded_load(path, current):
        access.guard_path(path, current)
        return agent.operation_journal.read(Path(path))[0]
    facade = SimpleNamespace(state=access.state, require=access.require, guard_path=access.guard_path,
        guarded_sha=access.guarded_sha, guarded_resolve=access.guarded_resolve, guarded_load=guarded_load,
        read_policy=lambda current: current.get("_read_policy", access.state.read_policy_input(current)),
        repo_read_excludes=access.repo_read_excludes)
    load("git_protected_baselines").verify(record["protection"], contract_path, value, repo, phase_id,
                                             record["source"], protected, workflow=facade)
    return [record["protection"]["path"]]


def prior_retry_paths(contract_path, value, repo, previous_path, previous, identifier, final_start, metadata_hash, *,
                      access, handoff_workflow=None, handoff_reference=None):
    state_hash = access.guarded_sha(previous_path, value)
    base = "auto-implement-" + state_hash
    initial_source = access.event_manifest(value, repo, previous)
    if identifier == base:
        return [], initial_source
    if not identifier.startswith("auto-implement-"):
        return [], initial_source
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    access.require(match is not None, "Implementation retry ID does not bind the ready state")
    count = int(match.group(1))
    technical_limit = value.get("autonomy", {}).get("technical_retries", 0)
    scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
    recovery_limit = value.get("autonomy", {}).get("recovery_retries", 0)
    access.require(count <= technical_limit + scope_limit + recovery_limit, "Implementation retry budget exceeded")
    technical_used, scope_used = 0, 0
    root = Path(contract_path).parent
    operations = root / "operations"
    git_path = previous.get("git_worktree_inventory_path")
    git_initial = git_ref = expected_full = None
    prior_unowned = set()
    protected_paths = []
    if git_path is not None:
        git_author = load("git_initial_author")
        git_sha = previous.get("git_worktree_inventory_sha256")
        access.require(isinstance(git_path, str) and previous.get("artifact_hashes", {}).get(git_path) == git_sha
                       and access.guarded_sha(git_path, value) == git_sha, "Git author inventory changed")
        git_record, _ = agent.operation_journal.read(Path(git_path))
        access.require(isinstance(git_record, dict) and git_record.get("kind") == "git-worktree-v1",
                       "Invalid Git author inventory")
        git_initial = git_record.get("source")
        git_author.inventory.validate_manifest(git_initial, state=access.state)
        git_ref = {"path": git_path, "sha256": git_sha}
        expected_full, protected_paths = git_recorded_source(contract_path, value, repo, previous, git_initial, git_sha, access=access)
    sealed = []
    expected_source = initial_source
    expected_binding = None
    for number in range(count):
        prior = base if number == 0 else base + "-retry-" + str(number)
        start_path, end_path = (root / "telemetry" / (prior + suffix) for suffix in ("-start.json", "-end.json"))
        task_path = root / "tasks" / (prior + ".json")
        decision_path = root / repo / "author" / prior / "retry-decision.json"
        for path in (start_path, end_path, task_path, decision_path, operations):
            access.guard_path(path, value)
        preintent = load("author_preintent_retry")
        marker, *_ = preintent.paths(contract_path, prior)
        access.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            paths = preintent.validate(contract_path, value, repo, prior, previous_path, workflow=access,
                                       journal=agent.operation_journal, agent=agent, live=False)
            start, _ = agent.operation_journal.read(start_path)
            decision, _ = agent.operation_journal.read(marker)
            source = start.get("repair_source") if isinstance(start, dict) else None
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                        "phase_id": prior, "phase": "implement"}
            access.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                           and start.get("event") == "phase-start" and start.get("previous_state_path") == str(previous_path)
                           and start.get("previous_state_sha256") == state_hash and isinstance(source, dict)
                           and source.get("contract_sha256") == access.guarded_sha(contract_path, value)
                           and access.timestamp(previous["at"]) <= access.timestamp(start["at"])
                           <= access.timestamp(source.get("observed_at")) <= access.timestamp(final_start["at"]),
                           "Unstarted author phase is not bound to the ready state")
            captured = source.get("manifest")
            access.require(isinstance(captured, dict) and decision.get("source") == captured,
                           "Unstarted author source changed")
            access.state.match_source(captured, expected_source, access.repo_read_excludes(value, repo))
            actual_binding = source.get("implementation_retry")
            legacy = actual_binding is None and access.state.same_source(expected_source, initial_source,
                                                                        access.repo_read_excludes(value, repo))
            access.require(actual_binding == expected_binding or legacy, "Unstarted author retry binding changed")
            task = agent.load_task(operations, prior, check_live_role=False)
            access.require(task.get("session_id") is None and task.get("prompt", "").startswith(
                response.bound_prompt(value, repo, previous_path, previous, task_path, metadata_hash)),
                "Unstarted author task lacks its bound ready state")
            if handoff_reference is not None:
                binding = handoff_workflow.repo_handoffs.validate_capture({**value, "_contract_path": str(contract_path)}, repo,
                    previous_path, previous, workflow=handoff_workflow, journal=agent.operation_journal, as_of=start["at"])
                access.require({"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]} == handoff_reference
                               and task["prompt"].splitlines().count(handoff_workflow.repo_handoffs.reference_marker(handoff_reference)) == 1,
                               "Unstarted author task does not bind the producer handoff")
                sealed.extend(binding["sealed_paths"])
            artifact_task, _ = agent.operation_journal.read(task_path)
            normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                          ("scope_path", "source_scope_path", "baseline_dir")}
            expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                             "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                             "evidence_dir": str(root / repo / "author" / prior / "evidence"),
                             "scope_file": normalized["scope_path"], "source_scope": normalized["source_scope_path"]}
            access.require(artifact_task == expected_task, "Unstarted author artifact task differs from the ready state")
            if git_initial is not None:
                full = git_author.verify_binding(start.get("author_git_source"), value, repo, prior,
                    access.guarded_sha(contract_path, value), git_ref, git_initial, state=access.state, require=access.require)
                sealed += verify_git_protection(start["author_git_source"], contract_path, value, repo, prior,
                                                protected_paths, access=access)
                if number == 0:
                    git_author.require_protected_drift(expected_full, full, protected_paths, captured,
                        state=access.state, read_excludes=access.repo_read_excludes(value, repo), require=access.require)
                else:
                    access.require(access.state.same_source(full, expected_full, access.repo_read_excludes(value, repo)),
                                   "Unstarted Git author source differs from its predecessor")
                access.require(decision.get("git_source") == full, "Unstarted Git author snapshot changed")
                expected_full = full
            if technical_used < technical_limit:
                technical_used += 1
            else:
                access.guard_path(Path(__file__).with_name("author_recovery_proof.py"), value)
                recovered = load("author_recovery_proof").successful(contract_path, value, repo, state_hash, prior,
                                                                      live=False, guard_path=access.guard_path)
                access.require(recovered is not None and access.timestamp(recovered["finished_at"]) <= access.timestamp(final_start["at"]),
                               "Implementation host recovery is missing or not yet complete")
                sealed.extend(recovered["paths"])
            expected_source = captured
            expected_binding = {"path": str(marker), "sha256": access.guarded_sha(marker, value)}
            sealed.extend(paths)
            continue
        start, _ = agent.operation_journal.read(start_path)
        end, _ = agent.operation_journal.read(end_path)
        decision, _ = agent.operation_journal.read(decision_path)
        if git_initial is not None:
            full_start = git_author.verify_binding(start.get("author_git_source"), value, repo, prior,
                access.guarded_sha(contract_path, value), git_ref, git_initial, state=access.state, require=access.require)
            sealed += verify_git_protection(start["author_git_source"], contract_path, value, repo, prior,
                                            protected_paths, access=access)
            access.require(end.get("author_git_source") == start.get("author_git_source"), "Git author phase boundary changed")
            if number == 0:
                git_author.require_protected_drift(expected_full, full_start, protected_paths,
                    start.get("repair_source", {}).get("manifest"), state=access.state,
                    read_excludes=access.repo_read_excludes(value, repo), require=access.require)
            else:
                access.require(access.state.same_source(full_start, expected_full, access.repo_read_excludes(value, repo)),
                               "Git author retry source differs from its predecessor")
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": prior, "phase": "implement"}
        access.require(isinstance(start, dict) and isinstance(end, dict)
                       and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                       and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                       and end.get("status") in {"blocked", "failed", "interrupted"}
                       and end.get("start_sha256") == access.guarded_sha(start_path, value)
                       and start.get("previous_state_path") == str(previous_path)
                       and start.get("previous_state_sha256") == state_hash
                       and access.timestamp(previous["at"]) <= access.timestamp(start["at"])
                       <= access.timestamp(end["at"]) <= access.timestamp(final_start["at"]),
                       "Prior implementation attempt is not bound to the ready state")
        source = start.get("repair_source")
        access.require(isinstance(source, dict) and source.get("contract_sha256") == access.guarded_sha(contract_path, value)
                       and isinstance(source.get("manifest"), dict)
                       and access.timestamp(start["at"]) <= access.timestamp(source.get("observed_at")) <= access.timestamp(end["at"]),
                       "Prior implementation source observation is invalid")
        observed_source = source["manifest"]
        access.require(isinstance(observed_source.get("files"), dict)
                       and all(key in observed_source for key in ("repo_path", "head", "files"))
                       and observed_source.get("fingerprint") == access.state.digest(
                           {key: observed_source[key] for key in ("repo_path", "head", "files")}),
                       "Prior implementation source manifest is invalid")
        access.state.match_source(observed_source, expected_source, access.repo_read_excludes(value, repo))
        actual_binding = source.get("implementation_retry")
        legacy = actual_binding is None and access.state.same_source(expected_source, initial_source,
                                                                    access.repo_read_excludes(value, repo))
        access.require(actual_binding == expected_binding or legacy,
                       "Prior implementation attempt does not bind its retry decision")
        operation_paths = access.agent_operation_seals(str(contract_path), value, end)
        access.require(bool(operation_paths), "Prior implementation attempt lacks operation evidence")
        raw_path = operations / (prior + "-task.json")
        access.guard_path(raw_path, value)
        raw, _ = agent.operation_journal.read(raw_path)
        access.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid prior author task")
        guarded = [Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
                   raw.get("phase_start_path"), *(operations / (prior + suffix) for suffix in
                   (".lock", "-dispatch.json", "-task.json", "-role.json", "-intent.json", "-result.json",
                    "-process.json", "-process-end.json", "-stdout", "-stderr"))]
        for lock in raw["locks"]:
            access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid prior author lock")
            guarded.append(lock["path"])
        for path in guarded:
            access.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid prior author path")
            access.guard_path(path, value)
        task = agent.load_task(operations, prior, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (prior + "-dispatch.json"))
        agent.validate_dispatch(task, declaration, start)
        access.require(task.get("session_id") is None and task.get("prompt", "").startswith(
            response.bound_prompt(value, repo, previous_path, previous, task_path, metadata_hash)),
            "Prior author task does not bind the ready state")
        if handoff_reference is not None:
            binding = handoff_workflow.repo_handoffs.validate_capture({**value, "_contract_path": str(contract_path)}, repo, previous_path, previous,
                workflow=handoff_workflow, journal=agent.operation_journal, as_of=start["at"])
            access.require({"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]} == handoff_reference
                           and task["prompt"].splitlines().count(handoff_workflow.repo_handoffs.reference_marker(handoff_reference)) == 1,
                           "Prior author task does not bind the producer handoff")
            sealed.extend(binding["sealed_paths"])
        artifact_task, _ = agent.operation_journal.read(task_path)
        normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                      ("scope_path", "source_scope_path", "baseline_dir")}
        expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                         "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                         "evidence_dir": str(root / repo / "author" / prior / "evidence"),
                         "scope_file": normalized["scope_path"], "source_scope": normalized["source_scope_path"]}
        access.require(artifact_task == expected_task, "Prior author artifact task does not match the ready state")
        observed = agent.inspect(operations, prior, recorded_end=end,
                                 read_policy=lambda _: value.get("_read_policy", access.state.read_policy_input(value)))
        evidence = root / repo / "author" / prior / "evidence"
        failure = retry.failure_for_decision(observed, evidence, decision)
        if (failure is None and end.get("status") == "blocked" and retry.completed_handoff(observed)
                and isinstance(decision, dict) and decision.get("reconciliation") is not None):
            failure = "scope-reconciliation"
        if failure == "scope-reconciliation":
            scope_used += 1
        else:
            technical_used += 1
        access.require(technical_used <= technical_limit and scope_used <= scope_limit,
                       "Implementation retry category budget exceeded")
        access.require(failure is not None and isinstance(decision, dict)
                       and decision.get("schema_version") == 1 and decision.get("phase_id") == prior
                       and decision.get("state_path") == str(previous_path) and decision.get("state_sha256") == state_hash
                       and decision.get("phase_end_sha256") == access.guarded_sha(end_path, value)
                       and decision.get("task_sha256") == access.guarded_sha(task_path, value)
                       and decision.get("failure") == failure and isinstance(decision.get("scope"), list)
                       and set(previous.get("scope", [])) <= set(decision["scope"])
                       and isinstance(decision.get("source_scope"), list)
                       and set(previous.get("source_scope", [])) <= set(decision["source_scope"])
                       and isinstance(decision.get("source"), dict), "Invalid implementation retry decision")
        captured = decision["source"]
        access.require(isinstance(captured.get("files"), dict) and all(key in captured for key in ("repo_path", "head", "files"))
                       and captured.get("fingerprint") == access.state.digest(
                           {key: captured[key] for key in ("repo_path", "head", "files")}),
                       "Invalid implementation retry source")
        declared_scope = list(decision["scope"]) + list(decision["source_scope"])
        if git_initial is not None:
            declared_scope += list(initial_source["files"])
            report = decision.get("reconciliation")
            if isinstance(report, dict) and isinstance(report.get("unowned_paths"), list):
                declared_scope += report["unowned_paths"]
        access.require(captured.get("repo_path") == initial_source.get("repo_path")
                       and captured.get("head") == initial_source.get("head")
                       and all(access.in_scope(path, declared_scope,
                                               access.state.PathNames(initial_source["repo_path"], access.repo_read_excludes(value, repo)))
                               for path in captured["files"]),
                       "Implementation retry source differs from its declared scope or baseline")
        if git_initial is not None:
            git_source = decision.get("git_source")
            git_author.inventory.validate_manifest(git_source, state=access.state)
            git_author.inventory.require_scoped_projection(git_source, captured, state=access.state,
                                                            read_excludes=access.repo_read_excludes(value, repo))
            access.require(git_source["repo_path"] == git_initial["repo_path"] and git_source["head"] == git_initial["head"],
                           "Git retry source identity changed")
        reconciliation = decision.get("reconciliation")
        if git_initial is not None and reconciliation is None:
            access.require(not git_author.inventory.unowned_changes(git_initial, git_source, decision["scope"],
                           state=access.state, read_excludes=access.repo_read_excludes(value, repo)),
                           "Git retry has unregistered changes without reconciliation")
        if reconciliation is not None:
            access.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                           and isinstance(reconciliation, dict)
                           and set(reconciliation) == {"schema_version", "unowned_paths", "source", "inventory"}
                           and reconciliation.get("schema_version") == 1
                           and isinstance(reconciliation.get("inventory"), dict), "Invalid retry reconciliation")
            binding = reconciliation["inventory"]
            inventory_path = binding.get("path")
            access.require(set(binding) == {"path", "sha256"} and isinstance(inventory_path, str)
                           and previous.get("artifact_hashes", {}).get(inventory_path) == binding.get("sha256")
                           and access.guarded_sha(inventory_path, value) == binding.get("sha256"),
                           "Retry reconciliation inventory changed")
            inventory, _ = agent.operation_journal.read(Path(inventory_path))
            before, after = inventory.get("source"), reconciliation.get("source")
            access.require(isinstance(before, dict) and isinstance(after, dict)
                           and all(isinstance(item.get("files"), dict) and item.get("head") == (git_initial["head"] if git_initial else None)
                                   and item.get("repo_path") == initial_source.get("repo_path")
                                   and item.get("fingerprint") == access.state.digest(
                                       {key: item[key] for key in ("repo_path", "head", "files")})
                                   for item in (before, after)), "Invalid retry reconciliation source")
            names = access.state.PathNames(before["repo_path"], access.repo_read_excludes(value, repo))
            expected_unowned = sorted(names.changed(before, after, missing=access.state.MISSING)
                                      - names.keys(decision["scope"]))
            if git_initial is not None:
                started_files, after_files = names.files(full_start["files"]), names.files(after["files"])
                unchanged = {key for key in names.keys(protected_paths)
                             if started_files.get(key, access.state.MISSING) == after_files.get(key, access.state.MISSING)}
                expected_unowned = sorted(names.keys(expected_unowned) - unchanged)
            access.require(bool(expected_unowned) and reconciliation.get("unowned_paths") == expected_unowned,
                           "Retry reconciliation does not bind unregistered changes")
            if git_initial is not None:
                access.require(binding == git_ref and before == git_initial and after == git_source,
                               "Git retry reconciliation differs from its source")
                initial_files, start_files, after_files = (names.files(item["files"]) for item in (git_initial, full_start, after))
                access.require(all((key in prior_unowned or start_files.get(key, access.state.MISSING)
                                    == initial_files.get(key, access.state.MISSING))
                                   and (after_files.get(key, {}).get("kind") == "file"
                                        or (after_files.get(key, access.state.MISSING) == access.state.MISSING
                                            and initial_files.get(key, {}).get("kind") == "file"))
                                   for key in names.keys(expected_unowned)), "Git reconciliation lacks its initial phase state")
                prior_unowned.update(names.keys(expected_unowned))
            sealed.append(inventory_path)
        if git_initial is not None:
            expected_full = git_source
        expected_source = captured
        expected_binding = {"path": str(decision_path), "sha256": access.guarded_sha(decision_path, value)}
        sealed.extend((str(start_path), str(end_path), str(task_path), str(decision_path), *operation_paths))
    actual_binding = final_start.get("repair_source", {}).get("implementation_retry")
    if git_initial is not None:
        full = git_author.verify_binding(final_start.get("author_git_source"), value, repo, identifier,
            access.guarded_sha(contract_path, value), git_ref, git_initial, state=access.state, require=access.require)
        access.require(access.state.same_source(full, expected_full, access.repo_read_excludes(value, repo)),
                       "Git final author source differs from retry boundary")
    legacy = actual_binding is None and access.state.same_source(expected_source, initial_source,
                                                                access.repo_read_excludes(value, repo))
    access.require(actual_binding == expected_binding or legacy, "Implementation does not bind its retry decision")
    return sealed, expected_source


def validate(contract_path, value, repo, previous_path, previous, request, final, *, access, historical=False):
    def local_read(path):
        access.guard_path(path, value)
        return agent.operation_journal.read(Path(path))[0]

    def local_sha(path):
        access.guard_path(path, value)
        return agent.operation_journal.file_sha256(Path(path))

    identifier = request.get("implementation_phase_id")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                   "Invalid implementation phase ID")
    root = Path(contract_path).parent
    task_path = root / "tasks" / (identifier + ".json")
    evidence_dir = root / repo / "author" / identifier / "evidence"
    checkpoint_path = evidence_dir.parent / "checkpoint.json"
    capsule_path = evidence_dir / "capsules" / (identifier + ".json")
    sidecar_path = capsule_path.with_name(identifier + ".manifest.json")
    intent_path = capsule_path.with_name(identifier + ".intent.json")
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    for path in (task_path, evidence_dir, checkpoint_path, capsule_path, sidecar_path, intent_path, start_path, end_path):
        access.guard_path(path, value)
    access.require(request.get("implementation_task_path") == str(task_path)
                   and request.get("implementation_capsule_path") == str(capsule_path),
                   "Implementation task or capsule path does not match the phase")
    start = local_read(start_path)
    end = local_read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "implement"}
    access.require(isinstance(start, dict) and isinstance(end, dict)
                   and all(start.get(key) == expected and end.get(key) == expected for key, expected in identity.items())
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and end.get("status") == "passed" and end.get("start_sha256") == local_sha(start_path)
                   and start.get("slice_id") is None and end.get("slice_id") is None
                   and start.get("previous_state_path") == str(previous_path)
                   and start.get("previous_state_sha256") == access.guarded_sha(previous_path, value)
                   and end.get("checkpoint_path") == str(checkpoint_path)
                   and end.get("checkpoint_sha256") == local_sha(checkpoint_path)
                   and end.get("agent_id") == request.get("original_agent_id")
                   and isinstance(end.get("agent_id"), str) and end["agent_id"],
                   "Implementation phase or author binding mismatch")
    access.require(previous.get("status") == "ready"
                   and access.timestamp(previous["at"]) <= access.timestamp(start["at"]) <= access.timestamp(end["at"])
                   and (not request.get("at") or access.timestamp(end["at"]) <= access.timestamp(request["at"])),
                   "Implementation phase is outside the ready-state boundary")
    source = start.get("repair_source")
    access.require(isinstance(source, dict) and source.get("contract_sha256") == access.guarded_sha(contract_path, value)
                   and isinstance(source.get("manifest"), dict), "Implementation source observation is missing")
    observed_manifest = source["manifest"]
    access.require(isinstance(observed_manifest.get("files"), dict)
                   and all(key in observed_manifest for key in ("repo_path", "head", "files"))
                   and observed_manifest.get("fingerprint") == access.state.digest(
                       {key: observed_manifest[key] for key in ("repo_path", "head", "files")})
                   and access.timestamp(start["at"]) <= access.timestamp(source.get("observed_at")) <= access.timestamp(end["at"]),
                   "Implementation source observation is invalid")
    git_path = previous.get("git_worktree_inventory_path")
    git_protection_paths = []
    if git_path is not None:
        git_author = load("git_initial_author")
        git_sha = previous.get("git_worktree_inventory_sha256")
        access.require(previous.get("artifact_hashes", {}).get(git_path) == git_sha
                       and local_sha(git_path) == git_sha and start.get("author_git_source") == end.get("author_git_source"),
                       "Git author inventory or phase boundary changed")
        git_record = local_read(git_path)
        access.require(isinstance(git_record, dict) and git_record.get("kind") == "git-worktree-v1",
                       "Invalid Git author inventory")
        git_initial = git_record.get("source")
        git_source = git_author.verify_binding(start.get("author_git_source"), value, repo, identifier,
            access.guarded_sha(contract_path, value), {"path": git_path, "sha256": git_sha}, git_initial,
            state=access.state, require=access.require)
        git_author.inventory.require_scoped_projection(git_source, observed_manifest, state=access.state,
                                                        read_excludes=access.repo_read_excludes(value, repo))
        recorded, protected = git_recorded_source(contract_path, value, repo, previous, git_initial, git_sha, access=access)
        git_protection_paths = verify_git_protection(start["author_git_source"], contract_path, value, repo, identifier,
                                                     protected, access=access)
        if start.get("repair_source", {}).get("implementation_retry") is None:
            git_author.require_protected_drift(recorded, git_source, protected, observed_manifest, state=access.state,
                read_excludes=access.repo_read_excludes(value, repo), require=access.require)
    operation_paths = access.agent_operation_seals(str(contract_path), value, end)
    access.require(bool(operation_paths), "Implementation phase lacks operation evidence")
    operations = root / "operations"
    raw_task_path = operations / (identifier + "-task.json")
    raw_task = local_read(raw_task_path)
    access.require(isinstance(raw_task, dict) and isinstance(raw_task.get("locks"), list),
                   "Invalid recorded implementation task")
    guarded = [operations, Path("/tmp"), value["repo_paths"][repo], raw_task.get("cwd"),
               raw_task.get("role_snapshot_path"), raw_task.get("phase_start_path"),
               *(operations / (identifier + suffix) for suffix in
                 (".lock", "-dispatch.json", "-task.json", "-role.json", "-intent.json", "-result.json",
                  "-process.json", "-process-end.json", "-stdout", "-stderr"))]
    for lock in raw_task["locks"]:
        access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid implementer lock")
        guarded.append(lock["path"])
    for path in guarded:
        access.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid recorded implementer path")
        access.guard_path(path, value)
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    metadata = root / "run.json"
    metadata_record = local_read(metadata)
    metadata_hash = local_sha(metadata)
    started = response.validate_run_metadata(metadata_record, value, require=access.require, timestamp=access.timestamp)
    access.require(started <= access.timestamp(previous["at"]), "Implementation ready state predates the run")
    access.require(task["prompt"].startswith(response.bound_prompt(value, repo, previous_path, previous, task_path,
                                                                    metadata_hash)),
                   "Implementer task does not bind its ready state and artifact task")
    handoff_workflow = None
    handoff_reference = None
    handoff_paths = []
    if (value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
            and any(item.get("consumer") == repo for item in value.get("repo_handoffs", []))):
        path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
        spec = importlib.util.spec_from_file_location("ship_implementation_handoff_workflow", path)
        handoff_workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handoff_workflow)
        binding = handoff_workflow.repo_handoffs.validate_capture({**value, "_contract_path": str(contract_path)}, repo, previous_path, previous,
            workflow=handoff_workflow, journal=agent.operation_journal, current=not historical, as_of=start["at"])
        handoff_reference = {"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]}
        access.require(task["prompt"].splitlines().count(handoff_workflow.repo_handoffs.reference_marker(handoff_reference)) == 1,
                       "Implementer task does not bind the producer handoff")
        handoff_paths = binding["sealed_paths"]
    observation = agent.inspect(operations, identifier, recorded_end=end,
                                read_policy=lambda _: value.get("_read_policy", access.state.read_policy_input(value)))
    access.require(observation.get("status") in {"result", "recovered-result"}, "Implementer response is unavailable")
    author = observation["agent"]
    access.require(author.get("status") == "completed" and author.get("session_id") == end["agent_id"],
                   "Implementer response identity mismatch")
    handoff = response.decode(author["result"])
    access.require(handoff.get("status") == "done" and handoff.get("matrix") == request.get("matrix_path"),
                   "Implementation matrix differs from the recorded author handoff")
    matrix_path, draft_path = Path(handoff["matrix"]), Path(handoff["capsule"])
    access.require(response.valid_handoff_paths(handoff, evidence_dir) and draft_path != capsule_path,
                   "Implementation handoff paths must remain in the assigned evidence directory")
    for path in (matrix_path, draft_path):
        access.guard_path(path, value)
    checkpoint = local_read(checkpoint_path)
    expected_checkpoint = response.checkpoint(identifier, end["agent_id"], matrix_path, draft_path, task_path,
                                              hash_file=local_sha)
    access.require(checkpoint == expected_checkpoint, "Implementation checkpoint differs from the author handoff")
    artifact_task = local_read(task_path)
    normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                  ("scope_path", "source_scope_path", "baseline_dir")}
    access.require(isinstance(artifact_task, dict) and artifact_task.get("contract") == str(contract_path)
                   and artifact_task.get("repo") == repo and artifact_task.get("repo_path") == value["repo_paths"][repo]
                   and artifact_task.get("scope_file") == normalized["scope_path"]
                   and artifact_task.get("touched") == normalized["scope_path"]
                   and artifact_task.get("baseline_dir") == normalized["baseline_dir"]
                   and artifact_task.get("source_scope") == normalized["source_scope_path"]
                   and artifact_task.get("write_scope") == ["**"]
                   and artifact_task.get("evidence_dir") == str(evidence_dir),
                   "Implementation artifact task does not match its ready state")
    draft = local_read(draft_path)
    capsule = local_read(capsule_path)
    intent = local_read(intent_path)
    manifest = access.state.checked_manifest(sidecar_path, loader=local_read)
    access.require(isinstance(draft, dict) and isinstance(capsule, dict) and isinstance(intent, dict)
                   and isinstance(manifest, dict), "Invalid implementation capsule artifacts")
    capsule_rules.validate(draft, require=access.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
                       "target": str(capsule_path), "written_by": end["agent_id"],
                       "source_fingerprint": manifest.get("fingerprint"), "draft": draft}
    expected_capsule = {**draft, "schema_version": 2, "run_id": value["run_id"], "repo": repo,
                        "written_by": end["agent_id"], "source_fingerprint": manifest.get("fingerprint"),
                        "manifest_path": str(sidecar_path)}
    access.require(intent == expected_intent and capsule == expected_capsule,
                   "Implementation capsule does not match the observed author and draft")
    access.state.match_source(manifest, final, access.repo_read_excludes(value, repo))
    prior, expected_source = prior_retry_paths(contract_path, value, repo, previous_path, previous, identifier, start, metadata_hash,
                                               access=access, handoff_workflow=handoff_workflow, handoff_reference=handoff_reference)
    access.state.match_source(source["manifest"], expected_source, access.repo_read_excludes(value, repo))
    adoption_paths = []
    adoption_dir = evidence_dir / "adoptions"
    access.guard_path(adoption_dir, value)
    try:
        with access.state.open_directory(adoption_dir) as directory:
            names = sorted(os.listdir(directory))
    except FileNotFoundError:
        names = []
    for name in names:
        adoption_path = adoption_dir / name
        access.guard_path(adoption_path, value)
        adoption = local_read(adoption_path)
        path = access.state.relative_path(adoption.get("path")) if isinstance(adoption, dict) else None
        inventory_path = adoption.get("inventory_path") if isinstance(adoption, dict) else None
        access.require(path is not None and name == access.state.digest(path) + ".json"
                       and set(adoption) == {"schema_version", "repo", "path", "task_path", "task_sha256",
                                             "inventory_path", "inventory_sha256", "baseline"}
                       and adoption.get("schema_version") == 1 and adoption.get("repo") == repo
                       and adoption.get("task_path") == str(task_path) and adoption.get("task_sha256") == local_sha(task_path)
                       and isinstance(inventory_path, str) and previous.get("artifact_hashes", {}).get(inventory_path) == adoption.get("inventory_sha256")
                       and local_sha(inventory_path) == adoption.get("inventory_sha256")
                       and isinstance(final.get("files"), dict),
                       "Invalid implementation adoption evidence")
        inventory = local_read(inventory_path)
        initial = inventory.get("source", {}) if isinstance(inventory, dict) else {}
        access.require(isinstance(initial, dict) and isinstance(initial.get("files"), dict)
                       and initial.get("repo_path") == final.get("repo_path"), "Invalid adoption initial inventory")
        names = access.state.PathNames(initial["repo_path"], access.repo_read_excludes(value, repo))
        key = names.key(path)
        baseline = adoption.get("baseline")
        access.require(key in names.files(final["files"])
                       and isinstance(baseline, dict) and isinstance(baseline.get("path"), str)
                       and names.key(baseline["path"]) == key
                       and baseline.get("state") == names.files(initial["files"]).get(key, access.state.MISSING),
                       "Implementation adoption differs from its original baseline")
        if previous.get("git_worktree_inventory_path") == inventory_path:
            target = Path(inventory["baseline_dir"]) / path
            access.guard_path(target, value)
            access.require(access.state.file_state(target, pinned=True) == baseline["state"],
                           "Git author adoption baseline changed")
        adoption_paths.append(str(adoption_path))
    return [str(start_path), str(end_path), str(task_path), str(checkpoint_path), str(draft_path), str(capsule_path),
            str(sidecar_path), str(intent_path), str(metadata), *operation_paths, *prior, *handoff_paths, *adoption_paths,
            *git_protection_paths]

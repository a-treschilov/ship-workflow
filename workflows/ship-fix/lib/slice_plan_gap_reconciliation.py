"""Bind unregistered plan-gap changes to a real author attempt and initial inventory."""

import importlib.util
from contextlib import ExitStack
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_reconciliation_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_report(contract_path, value, repo, slice_id, identifier, report, *, workflow, recorded_end=None):
    """Verify historical observations without treating them as accepted work."""
    contract = Path(contract_path)
    root = contract.parent
    start_path, task_path = root / "telemetry" / (identifier + "-start.json"), root / "tasks" / (identifier + ".json")
    start, task = workflow.guarded_load(start_path, value), workflow.guarded_load(task_path, value)
    workflow.require(isinstance(start, dict) and isinstance(task, dict) and start.get("event") == "phase-start"
                     and start.get("phase_id") == identifier and start.get("repo") == repo and start.get("slice_id") == slice_id
                     and start.get("phase") == "review-fix" and start.get("action") == "integration-fix",
                     "Invalid plan-gap reconciliation phase")
    checkpoint_path, checkpoint_sha = start.get("integration_checkpoint_path"), start.get("integration_checkpoint_sha256")
    workflow.require(isinstance(checkpoint_path, str) and isinstance(checkpoint_sha, str)
                     and workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha,
                     "Plan-gap reconciliation checkpoint changed")
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    observation = {"path": checkpoint_path, "sha256": checkpoint_sha, "author_agent_id": checkpoint["author_agent_id"],
                   "previous_state_path": checkpoint["previous_state_path"], "previous_state_sha256": checkpoint["previous_state_sha256"],
                   "start_manifest": checkpoint["start_manifest"], "start_manifest_sha256": checkpoint["start_manifest_sha256"],
                   "authorization_path": checkpoint["authorization_path"], "authorization_sha256": checkpoint["authorization_sha256"],
                   "reservation_path": checkpoint["reservation_path"], "reservation_sha256": checkpoint["reservation_sha256"]}
    workflow.require(start.get("slice_integration_source") == observation, "Plan-gap reconciliation source binding changed")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, checkpoint["authorization_path"],
        checkpoint["authorization_sha256"], workflow=workflow)
    expected = load("slice_plan_gap_dispatch").task_for(contract, value, repo, slice_id, identifier, checkpoint_path,
                                                         checkpoint_sha, auth, workflow=workflow)
    workflow.require(task == expected and start.get("agent_id") == checkpoint["author_agent_id"],
                     "Plan-gap reconciliation task differs from its original author")
    reservation = load("slice_plan_gap_reservation").verify_historical(contract, repo, checkpoint["reservation_path"],
        checkpoint["reservation_sha256"], auth["previous_state_path"], workflow=workflow)
    workflow.require(reservation["record"]["authorization_path"] == checkpoint["authorization_path"]
                     and reservation["record"]["authorization_sha256"] == checkpoint["authorization_sha256"],
                     "Plan-gap reconciliation reservation changed")
    agent = load("agent_operation")
    operation = agent.load_task(root / "operations", identifier, check_live_role=False)
    declaration = workflow.guarded_load(root / "operations" / (identifier + "-dispatch.json"), value)
    agent.validate_dispatch(operation, declaration, start)
    workflow.require(operation.get("role") == "implementer" and operation.get("session_id") == checkpoint["author_agent_id"],
                     "Plan-gap reconciliation used another author")
    slice_history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(slice_history and isinstance(slice_history[0][2].get("implementation_phase_id"), str),
                     "Plan-gap reconciliation lacks the original author operation")
    original = agent.load_task(root / "operations", slice_history[0][2]["implementation_phase_id"], check_live_role=False)
    assessment = workflow.guarded_load(auth["assessment_path"], value)
    prefix = load("slice_plan_gap_dispatch").bound_prompt(value, repo, slice_id, task_path, checkpoint_path,
        checkpoint_sha, checkpoint, auth, assessment, workflow=workflow)
    workflow.require(original.get("role") == "implementer" and operation.get("host") == original.get("host")
                     and operation.get("role_sha256") == original.get("role_sha256")
                     and operation.get("prompt", "").startswith(prefix),
                     "Plan-gap reconciliation differs from the original author or assessment")
    observed = agent.inspect(root / "operations", identifier, recorded_end=recorded_end)
    workflow.require(observed.get("status") in {"running", "uncertain", "result", "recovered-result", "process-failed",
                                                 "invalid-result", "incomplete-result"},
                     "Plan-gap reconciliation lacks an observed operation")
    actual = observed.get("agent") if isinstance(observed.get("agent"), dict) else {}
    session = actual.get("session_id", observed.get("session_id"))
    workflow.require((session is None and observed.get("status") in {"running", "uncertain", "process-failed",
                                                                       "invalid-result", "incomplete-result"})
                     or session == checkpoint["author_agent_id"], "Plan-gap reconciliation observed another author")
    if recorded_end is not None:
        workflow.require(isinstance(recorded_end, dict) and recorded_end.get("phase_id") == identifier
                         and recorded_end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and recorded_end.get("slice_integration_source") == observation
                         and recorded_end.get("agent_id") == checkpoint["author_agent_id"],
                         "Plan-gap reconciliation end is not bound to the author")
    names = workflow.source_names(value, repo)
    scope = load("slice_repo_scope_reconciliation")
    schedule, _ = workflow.checked_slice_schedule(value, repo, auth["schedule_path"])
    owners = scope.accepted_owners(value, repo, auth, names, workflow=workflow)
    scoped = start.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(scoped, dict), "Plan-gap phase has no scoped source")
    non_git, git_observation = start.get("slice_integration_inventory"), start.get("slice_git_integration_inventory")
    workflow.require((non_git is None) != (git_observation is None), "Plan-gap phase needs one source inventory")
    if non_git is not None:
        before = scope.verify_observation(non_git, value, repo, slice_id, identifier, workflow.guarded_sha(contract, value),
                                           checkpoint_sha, workflow=workflow)
        events = workflow.history(root / repo, value)
        workflow.require(events and events[0][2].get("status") == "initialized", "Plan-gap initial inventory is missing")
        initial = events[0][2]
        inventory_path, inventory_sha = initial.get("non_git_inventory_path"), initial.get("non_git_inventory_sha256")
        workflow.require(isinstance(inventory_path, str) and isinstance(inventory_sha, str)
                         and initial.get("artifact_hashes", {}).get(inventory_path) == inventory_sha
                         and workflow.guarded_sha(inventory_path, value) == inventory_sha, "Plan-gap initial inventory changed")
        manifest = workflow.guarded_load(inventory_path, value)["source"]
        scope.match_scoped(before, scoped, names, workflow=workflow)
        paths = scope.validate_report(report, {"path": inventory_path, "sha256": inventory_sha}, before,
            non_git.get("registered", []), slice_id, schedule, owners, names, workflow=workflow, initial=manifest)
        genesis_sha = inventory_sha
    else:
        git = load("git_slice_inventory")
        initial = git.genesis(contract, value, repo, workflow=workflow)
        before = git.verify_observation(git_observation, value, repo, slice_id, identifier, contract, checkpoint_sha,
                                         workflow=workflow)
        scope.match_scoped(before, scoped, names, workflow=workflow)
        workflow.require(isinstance(report, dict) and set(report) == {"schema_version", "unowned_paths", "source", "inventory"}
                         and report.get("schema_version") == 1
                         and report.get("inventory") == {"path": initial["path"], "sha256": initial["sha256"]},
                         "Invalid Git plan-gap reconciliation report")
        preserved = workflow.guarded_load(initial["baselines"]["path"], value)["paths"] if initial.get("baselines") else ()
        paths = git.reconciled_paths(initial["source"], before, report["source"], report["unowned_paths"],
            git_observation.get("registered", []), slice_id, schedule, owners, names, workflow=workflow, value=value,
            excludes=initial["excludes"], preserved=preserved)
        genesis_sha = initial["sha256"]
    return {"paths": paths, "start_sha256": workflow.guarded_sha(start_path, value),
            "task_sha256": workflow.guarded_sha(task_path, value), "genesis_sha256": genesis_sha}


def publish_report(contract_path, repo, slice_id, identifier, report, *, workflow, journal):
    """Seal an observation only if the full source still matches under repository locks."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        value = workflow.contract(str(contract))
        checked = verify_report(contract, value, repo, slice_id, identifier, report, workflow=workflow)
        start = workflow.guarded_load(contract.parent / "telemetry" / (identifier + "-start.json"), value)
        is_git = start.get("slice_git_integration_inventory") is not None
        def fresh():
            return (load("git_slice_inventory").capture(value, repo, workflow=workflow) if is_git
                    else workflow.capture_non_git_inventory(value, repo))
        def require_source():
            workflow.require(workflow.state.same_source(report["source"], fresh(), workflow.repo_read_excludes(value, repo)),
                             "Plan-gap source changed before reconciliation was sealed")
        require_source()
        record = {"schema_version": 1, **({"kind": "git-scope-v1"} if is_git else {}),
                  "run_id": value["run_id"], "repo": repo, "slice_id": slice_id, "phase_id": identifier,
                  **checked, "report": report}
        directory = contract.parent / repo / "slices" / slice_id / "plan-gap-repair" / identifier
        path = directory / "reconciliation.json"
        workflow.guard_path(path, value)
        with workflow.state.open_directory(directory, create=True):
            pass
        try:
            journal.publish(path, record, policy_contract=str(contract))
        except FileExistsError:
            workflow.require(workflow.guarded_load(path, value) == record, "Plan-gap reconciliation changed")
        require_source()
        return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_partial(contract_path, value, repo, slice_id, identifier, end, unregistered, *, workflow,
                   recorded_end=None, require_current=True):
    """Require a sealed, source-bound reconciliation before closing an interrupted author."""
    contract = Path(contract_path)
    directory = contract.parent / repo / "slices" / slice_id / "plan-gap-repair" / identifier
    partial_path, report_path = directory / "partial-checkpoint.json", directory / "reconciliation.json"
    workflow.require(isinstance(end, dict) and end.get("event") == "phase-end"
                     and end.get("repo") == repo and end.get("slice_id") == slice_id and end.get("phase_id") == identifier
                     and end.get("status") in {"blocked", "failed", "interrupted"}
                     and end.get("checkpoint_path") == str(partial_path)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(partial_path, value),
                     "Unregistered plan-gap work needs its partial checkpoint")
    partial = workflow.guarded_load(partial_path, value)
    reference = partial.get("reconciliation") if isinstance(partial, dict) else None
    workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                     and reference["path"] == str(report_path)
                     and reference["sha256"] == workflow.guarded_sha(report_path, value),
                     "Plan-gap partial checkpoint lacks its reconciliation")
    saved = workflow.guarded_load(report_path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("report"), dict), "Invalid plan-gap reconciliation")
    checked = verify_report(contract, value, repo, slice_id, identifier, saved["report"], workflow=workflow,
                            recorded_end=recorded_end)
    start_path, task_path = contract.parent / "telemetry" / (identifier + "-start.json"), contract.parent / "tasks" / (identifier + ".json")
    start = workflow.guarded_load(start_path, value)
    is_git = start.get("slice_git_integration_inventory") is not None
    expected_report = {"schema_version": 1, **({"kind": "git-scope-v1"} if is_git else {}),
                       "run_id": value["run_id"], "repo": repo, "slice_id": slice_id, "phase_id": identifier,
                       **checked, "report": saved["report"]}
    names = workflow.source_names(value, repo)
    workflow.require(saved == expected_report and names.keys(checked["paths"]) == names.keys(unregistered),
                     "Plan-gap reconciliation differs from observed unregistered work")
    source = partial.get("source")
    workflow.require(isinstance(source, dict) and set(source) == {"repo_path", "head", "files", "fingerprint"}
                     and isinstance(source.get("files"), dict)
                     and source.get("fingerprint") == workflow.state.digest(
                         {key: source[key] for key in ("repo_path", "head", "files")}),
                     "Invalid plan-gap partial source")
    load("slice_repo_scope_reconciliation").match_scoped(saved["report"]["source"], source, names, workflow=workflow)
    expected = load("slice_repo_repair_retry").partial_checkpoint(value, repo, slice_id, identifier, start_path, task_path,
        source, None, workflow=workflow, reconciliation=reference)
    expected["at"] = partial.get("at")
    workflow.require(partial == expected and workflow.timestamp(start["at"]) <= workflow.timestamp(partial["at"])
                     <= workflow.timestamp(end["at"]) and end.get("agent_id") == start.get("agent_id"),
                     "Plan-gap partial checkpoint differs from its author operation")
    if require_current:
        current = (load("git_slice_inventory").capture(value, repo, workflow=workflow) if is_git
                   else workflow.capture_non_git_inventory(value, repo))
        workflow.require(workflow.state.same_source(saved["report"]["source"], current, workflow.repo_read_excludes(value, repo)),
                         "Plan-gap source changed after reconciliation")
    return {"partial_path": str(partial_path), "reconciliation_path": str(report_path), "paths": checked["paths"],
            "source": source, "report_source": saved["report"]["source"]}


def publish_partial(contract_path, repo, slice_id, identifier, reference, *, workflow, journal):
    """Preserve the exact partial source after an observed unregistered change."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        value = workflow.contract(str(contract))
        directory = contract.parent / repo / "slices" / slice_id / "plan-gap-repair" / identifier
        report_path = directory / "reconciliation.json"
        workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                         and reference["path"] == str(report_path)
                         and reference["sha256"] == workflow.guarded_sha(report_path, value),
                         "Plan-gap reconciliation reference changed")
        saved = workflow.guarded_load(report_path, value)
        checked = verify_report(contract, value, repo, slice_id, identifier, saved["report"], workflow=workflow)
        start_path, task_path = contract.parent / "telemetry" / (identifier + "-start.json"), contract.parent / "tasks" / (identifier + ".json")
        start, task = workflow.guarded_load(start_path, value), workflow.guarded_load(task_path, value)
        previous = workflow.guarded_load(start["previous_state_path"], value)
        scope = set(start["repair_source"]["manifest"]["files"]) | set(checked["paths"]) | set(workflow.scope_input(task["touched"], value))
        source = workflow.state.capture(value["repo_paths"][repo], sorted(scope), previous.get("excludes", []),
                                        workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        names = workflow.source_names(value, repo)
        load("slice_repo_scope_reconciliation").match_scoped(saved["report"]["source"], source, names, workflow=workflow)
        current = (load("git_slice_inventory").capture(value, repo, workflow=workflow)
                   if start.get("slice_git_integration_inventory") is not None else workflow.capture_non_git_inventory(value, repo))
        workflow.require(workflow.state.same_source(saved["report"]["source"], current, workflow.repo_read_excludes(value, repo)),
                         "Plan-gap source changed before its partial checkpoint")
        path = directory / "partial-checkpoint.json"
        workflow.guard_path(path, value)
        expected = load("slice_repo_repair_retry").partial_checkpoint(value, repo, slice_id, identifier, start_path, task_path,
            source, None, workflow=workflow, reconciliation=reference)
        if workflow.guarded_exists(path, value):
            existing = workflow.guarded_load(path, value)
            expected["at"] = existing.get("at") if isinstance(existing, dict) else None
        try:
            journal.publish(path, expected, policy_contract=str(contract))
        except FileExistsError:
            workflow.require(workflow.guarded_load(path, value) == expected, "Plan-gap partial checkpoint changed")
        return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "record": expected}


def publish_registered_partial(contract_path, repo, slice_id, identifier, scope_output, *, workflow, journal):
    """Preserve a failed author's registered edits without inventing a reconciliation."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        value = workflow.contract(str(contract))
        start_path, task_path = contract.parent / "telemetry" / (identifier + "-start.json"), contract.parent / "tasks" / (identifier + ".json")
        start, task = workflow.guarded_load(start_path, value), workflow.guarded_load(task_path, value)
        active = load("slice_plan_gap_phase").validate_active(contract, task_path, workflow=workflow)
        workflow.require(not active["unregistered"], "Registered plan-gap checkpoint has unregistered changes")
        before = start["repair_source"]["manifest"]
        previous = workflow.guarded_load(start["previous_state_path"], value)
        scope = sorted(set(before["files"]) | set(workflow.scope_input(task["touched"], value)))
        source = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                        workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        if workflow.state.same_source(before, source, workflow.repo_read_excludes(value, repo)):
            return None
        path = contract.parent / repo / "slices" / slice_id / "plan-gap-repair" / identifier / "partial-checkpoint.json"
        workflow.guard_path(path, value)
        expected = load("slice_repo_repair_retry").partial_checkpoint(value, repo, slice_id, identifier, start_path, task_path,
                                                                        source, scope_output, workflow=workflow)
        if workflow.guarded_exists(path, value):
            existing = workflow.guarded_load(path, value)
            expected["at"] = existing.get("at") if isinstance(existing, dict) else None
        try:
            journal.publish(path, expected, policy_contract=str(contract))
        except FileExistsError:
            workflow.require(workflow.guarded_load(path, value) == expected, "Registered plan-gap partial checkpoint changed")
        current = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        workflow.require(workflow.state.same_source(source, current, workflow.repo_read_excludes(value, repo)),
                         "Plan-gap source changed during partial checkpoint")
        return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "record": expected}

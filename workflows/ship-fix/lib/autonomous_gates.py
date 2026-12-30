"""Advance whole-repository pre-review checks and gates as journaled operations."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_gates_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
workflow = review.workflow
journal = review.journal
runtime = review.phase.agent_operation.runtime_access


def historical_static_argv(saved, expected, flag):
    """Recognize only the former exact command for an already declared operation."""
    return (isinstance(saved, list) and isinstance(expected, list) and expected.count(flag) == 1
            and saved == [item for item in expected if item != flag])


def historical_static_status(contract, task_path, task, flag):
    """Observe an old task without changing it or launching its old command again."""
    runtime.guard(contract, [task_path])
    if not review.phase.artifact_exists(task_path):
        return None
    saved, _ = journal.read(task_path)
    if (not isinstance(saved, dict) or not historical_static_argv(saved.get("argv"), task["argv"], flag)
            or saved != {**task, "argv": saved["argv"]}):
        return None
    identifier = task["id"]
    observed = journal.inspect(contract.parent / "operations", identifier)
    status = observed.get("status")
    if status == "running" or (status == "uncertain" and observed.get("process", {}).get("status") != "exited"):
        return {"status": status, "phase_id": identifier,
                "reason": "Observing an existing historical static check operation"}
    return {"status": "blocked", "phase_id": identifier,
            "reason": "Historical static check requires reconciliation before independent inspection"}


def historical_retirement(contract, identifier, flag):
    """Leave old retired tasks intact when their retry chain needs reconciliation."""
    path = contract.parent / "operations" / (identifier + "-gate-task.json")
    runtime.guard(contract, [path])
    if not review.phase.artifact_exists(path):
        return False
    task, _ = journal.read(path)
    return isinstance(task, dict) and isinstance(task.get("argv"), list) and flag not in task["argv"]


preintent_retry = load("preflight_preintent_retry")
gate_preintent_retry = load("gate_preintent_retry")
preflight_recovery = load("preflight_recovery")
RUNNER = ".agents/workflows/ship-fix/scripts/ship_run_checks.py"


def require_initial_scope(value, previous):
    if previous.get("autonomy_scope_descriptor_path"):
        if (workflow.scope_input(previous["scope_path"], value) != previous.get("scope")
                or workflow.scope_input(previous["source_scope_path"], value) != previous.get("source_scope")):
            raise ValueError("Initialized autonomous scope changed before preflight")


def deliverable_snapshot(project, contract, value, repo, previous, state_hash, *, create):
    """Select one immutable, current deliverable snapshot for a pre-review source state."""
    if not value.get("deliverables", {}).get(repo):
        return None
    directory = contract.parent / "deliverables" / repo / ("auto-" + state_hash)
    pointer = directory / "selection.json"
    runtime.guard(contract, [directory, pointer])
    policies = workflow.read_policy(value)
    workflow.state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    if not review.phase.artifact_exists(pointer):
        if not create:
            raise ValueError("Pre-review deliverable selection is missing")
        with workflow.state.open_directory(directory, create=True):
            pass
        snapshot_dir = directory / ("snapshot-" + secrets.token_hex(16))
        runtime.guard(contract, [snapshot_dir, snapshot_dir / "manifest.json"])
        output = review.helper(project, "snapshot-deliverables", "--contract", contract, "--repo", repo,
                               "--out-dir", snapshot_dir).strip().splitlines()
        manifest = snapshot_dir / "manifest.json"
        if output != [str(manifest), "OK: snapshot-deliverables"]:
            raise ValueError("Deliverable snapshot helper returned an unexpected manifest")
        workflow.deliverable_binding(value, repo, str(manifest))
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
        selection = {"schema_version": 1, "state_sha256": state_hash, "manifest_path": str(manifest),
                     "manifest_sha256": workflow.guarded_sha(manifest, value)}
        try:
            journal.publish(pointer, selection, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(pointer)
            if existing != selection:
                raise ValueError("Pre-review deliverable selection already differs")
    selection, _ = journal.read(pointer)
    if (not isinstance(selection, dict) or set(selection) != {"schema_version", "state_sha256", "manifest_path", "manifest_sha256"}
            or selection.get("schema_version") != 1 or selection.get("state_sha256") != state_hash
            or not isinstance(selection.get("manifest_path"), str)):
        raise ValueError("Invalid pre-review deliverable selection")
    manifest = Path(selection["manifest_path"])
    if (manifest.name != "manifest.json" or manifest.parent.parent != directory
            or not re.fullmatch(r"snapshot-[0-9a-f]{32}", manifest.parent.name)):
        raise ValueError("Invalid pre-review deliverable manifest path")
    runtime.guard(contract, [manifest])
    if workflow.guarded_sha(manifest, value) != selection["manifest_sha256"]:
        raise ValueError("Pre-review deliverable manifest changed")
    workflow.deliverable_binding(value, repo, str(manifest))
    return str(manifest)


def parameters(contract, value, repo, previous, state_hash, kind, attempt=0, delivery_manifest=None):
    if kind == "gates":
        identifier, group, statuses = "auto-gates-" + state_hash, "required_gates", {"reviewed", "reviewed-with-findings"}
    elif kind == "pre-review":
        identifier, group, statuses = "auto-pre-review-" + state_hash, "pre_review_checks", {"implemented", "edited-unverified"}
    elif kind == "preflight":
        identifier, group, statuses = "auto-preflight-" + state_hash, "preflight_checks", {"initialized"}
    else:
        raise ValueError("Invalid autonomous check kind")
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid autonomous check attempt")
    if attempt:
        identifier += "-retry-" + str(attempt)
    out_dir = contract.parent / ("gates" if kind == "gates" else kind) / repo / identifier
    argv = [sys.executable, "-I", "-B", RUNNER, "gates" if kind == "gates" else "checks",
            "--contract", str(contract), "--repo", repo, "--scope", previous["scope_path"], "--out-dir", str(out_dir)]
    if kind == "gates":
        argv += ["--phase-id", identifier]
        if value.get("autonomy") is not None and any(item.get("kind") == "static" for item in value[group][repo]):
            argv += ["--independent-static"]
    else:
        argv += ["--group", group]
        static_checks = any(item.get("kind") == "static" for item in value[group][repo])
        static_prerequisites = kind == "preflight" and any(item.get("repo") == repo and item.get("kind") == "static"
            and workflow.contract_rules.is_autonomous_prerequisite(item)
            for item in value.get("prerequisites", []))
        if kind in {"preflight", "pre-review"} and (static_checks or static_prerequisites):
            argv += ["--empirical-only"]
        manifest = delivery_manifest if kind == "pre-review" else previous.get("deliverable_manifest_path")
        if manifest:
            argv += ["--deliverable-manifest", manifest]
    argv += ["--format", "json"]
    return identifier, group, statuses, out_dir, argv


def preflight(contract_path, identifier, argv, cwd, stdin, locks):
    """Revalidate the reviewed source and frozen task after repository locking."""
    contract = Path(contract_path)
    task_path = contract.parent / "operations" / (identifier + "-gate-task.json")
    runtime.guard(contract, [task_path, Path(cwd), Path(cwd) / RUNNER])
    task, _ = journal.read(task_path)
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("id") != identifier
            or task.get("contract_path") != str(contract) or task.get("cwd") != cwd
            or task.get("argv") != argv or task.get("locks") != locks or stdin is not None):
        raise ValueError("Gate task differs from the locked operation")
    value = workflow.contract(str(contract))
    if workflow.guarded_sha(contract, value) != task.get("contract_sha256"):
        raise ValueError("Gate contract changed before execution")
    previous_path = Path(task.get("state_path", ""))
    if not previous_path.is_absolute() or previous_path.parent.parent != contract.parent:
        raise ValueError("Gate predecessor must be inside the run")
    repo = previous_path.parent.name
    if repo not in value["repos"]:
        raise ValueError("Unknown gate predecessor repository")
    runtime.guard(contract, [previous_path])
    events = workflow.history(previous_path.parent, value)
    if not events or events[-1][1] != previous_path or workflow.guarded_sha(previous_path, value) != task.get("state_sha256"):
        raise ValueError("Check predecessor state changed before execution")
    previous = events[-1][2]
    kind = ("gates" if identifier.startswith("auto-gates-") else
            "preflight" if identifier.startswith("auto-preflight-") else "pre-review")
    if kind == "preflight":
        require_initial_scope(value, previous)
    match = re.fullmatch(r"auto-(?:preflight|pre-review|gates)-[0-9a-f]{64}-retry-([1-9][0-9]*)", identifier)
    attempt = int(match.group(1)) if match else 0
    delivery = (deliverable_snapshot(Path(cwd), contract, value, repo, previous, task["state_sha256"], create=False)
                if kind == "pre-review" else None)
    expected_id, _, statuses, out_dir, expected_argv = parameters(contract, value, repo, previous,
                                                                   task["state_sha256"], kind, attempt, delivery)
    if previous.get("status") not in statuses:
        raise ValueError("Check predecessor has an invalid lifecycle status")
    runtime.guard(contract, [out_dir, Path(sys.executable), Path(value["repo_paths"][repo]), Path("/tmp"),
                             Path(previous["scope_path"]), Path(previous["source_manifest"])])
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [Path(item["path"]) for item in expected_locks])
    if identifier != expected_id or argv != expected_argv or locks != expected_locks:
        raise ValueError("Gate operation does not match the reviewed contract")
    if any(entry["consumer"] == repo for entry in value.get("repo_handoffs", [])):
        workflow.repo_handoffs.observe_producers(value, repo, workflow=workflow)
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))


def inspect_preflight_worker(contract, value, operations, identifier):
    """Keep old unbound launches usable only after checking their legacy format."""
    observed = journal.inspect_current(operations, identifier)
    if (runtime.state.controller_binding.current() is not None or observed.get("binding_status") != "unverified"
            or observed.get("binding_reason") != "Preflight dispatch requires its original controller binding or legacy verification"):
        return observed
    request, binding, anchor, identity = [operations / (identifier + suffix) for suffix in
        ("-worker-request.json", "-worker-binding.json", "-worker-lock", "-worker-lock.json")]
    runtime.guard(contract, [request, binding, anchor, identity])
    if any(workflow.guarded_exists(path, value) for path in (binding, anchor, identity)):
        return observed
    if workflow.guarded_exists(request, value):
        launch = workflow.guarded_load(request, value)
        if not isinstance(launch, dict) or "worker_binding_sha256" in launch or "worker_lock_sha256" in launch:
            return observed
    return journal.inspect(operations, identifier)


@contextmanager
def observe_bound_failed_preflight(project, contract, value, repo, identifier, saved):
    """Revalidate one sealed empirical preflight while holding its original locks."""
    binding = runtime.state.controller_binding.current()
    if binding is None or binding.get("contract_path") != str(contract) or binding.get("contract_sha256") is None:
        raise ValueError("Preflight observation requires the original controller binding")
    journal.guard_bound_worker_imports(journal.policy_access(require_cached=True), binding)
    required = {"at", "checks", "deadline_at", "evidence_paths", "lifecycle_status", "observation", "phase_id",
                "phase_status", "preflight_recovery_retries_limit", "preflight_recovery_retries_used", "reason",
                "repo", "stage", "status", "technical_retries_limit", "technical_retries_used"}
    if (set(saved) != required or saved.get("status") != "blocked" or saved.get("stage") != "preflight"
            or saved.get("repo") != repo or saved.get("phase_id") != identifier
            or saved.get("phase_status") != "failed" or saved.get("lifecycle_status") != "initialized"
            or saved.get("reason") != "Preflight checks did not all produce passing evidence"):
        raise ValueError("Saved preflight status does not identify a confirmed failure")
    if repo not in value["repos"]:
        raise ValueError("Saved preflight repository is unknown")
    prerequisites = [item for item in value.get("prerequisites", [])
                     if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item)]
    if any(item.get("kind") != "empirical" for item in [*value["preflight_checks"][repo], *prerequisites]):
        raise ValueError("Preflight status requires additional static evidence verification")
    operations = contract.parent / "operations"
    gate_path = operations / "gates-step.lock"
    launch_path = operations / (identifier + "-worker-request.json")
    recovery_path = operations / "same-run-recovery.lock"
    recovery_anchor = operations / "same-run-recovery.lock-anchor"
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [project, contract.parent, operations, gate_path, launch_path, recovery_path, recovery_anchor,
                             *(Path(item["path"]) for item in locks)])
    with ExitStack() as stack:
        directory = stack.enter_context(workflow.state.open_directory(operations))
        repository_fds = []
        for item in locks:
            descriptor = os.open(item["path"], os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, descriptor)
            fcntl.flock(descriptor, (fcntl.LOCK_EX if item["mode"] == "exclusive" else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("Preflight repository lock cannot be verified")
            repository_fds.append(descriptor)
        gate = os.open(gate_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, gate)
        fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
        launch, _ = journal.read_at(directory, launch_path.name)
        if not isinstance(launch, dict) or not isinstance(launch.get("worker_lock_sha256"), str):
            raise ValueError("Preflight operation lacks its original worker lock binding")
        journal.worker_lock_access(binding, operations, identifier)
        worker = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, worker)
        fcntl.flock(worker, fcntl.LOCK_SH | fcntl.LOCK_NB)
        recovery = None
        has_recovery = journal.exists_at(directory, recovery_path.name)
        has_anchor = journal.exists_at(directory, recovery_anchor.name)
        def verify_no_recovery_history():
            policies = workflow.read_policy(value)
            workflow.state.guard_excluded_paths(operations, policies, scope=True, pinned=bool(policies))
            if any(name.startswith("same-run-recovery-") or name.startswith("recovery-probe-")
                   for name in os.listdir(directory)):
                raise ValueError("Recovery history exists without its original lock")
        if has_recovery or has_anchor:
            if not has_recovery or not has_anchor:
                raise ValueError("Recovery history lock cannot be verified")
            recovery = os.open(recovery_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, recovery)
            fcntl.flock(recovery, fcntl.LOCK_SH | fcntl.LOCK_NB)
        else:
            verify_no_recovery_history()
        root = stack.enter_context(workflow.state.open_directory(contract.parent))
        fcntl.flock(root, fcntl.LOCK_SH | fcntl.LOCK_NB)

        def verify():
            runtime.guard(contract, [contract.parent, operations, gate_path, launch_path,
                                     *(Path(item["path"]) for item in locks)])
            if (not os.path.samestat(os.stat(contract.parent, follow_symlinks=False), os.fstat(root))
                    or not os.path.samestat(os.stat(operations.name, dir_fd=root, follow_symlinks=False), os.fstat(directory))
                    or not os.path.samestat(os.stat(gate_path.name, dir_fd=directory, follow_symlinks=False), os.fstat(gate))):
                raise ValueError("Preflight observation serialization changed")
            journal.validate_lock_fds(locks, repository_fds)
            journal.verify_worker_lock(directory, operations, identifier, worker, launch["worker_lock_sha256"], binding)
            if recovery is not None:
                named = os.stat(recovery_path.name, dir_fd=directory, follow_symlinks=False)
                anchor = os.stat(recovery_anchor.name, dir_fd=directory, follow_symlinks=False)
                if not os.path.samestat(named, os.fstat(recovery)) or not os.path.samestat(anchor, os.fstat(recovery)):
                    raise ValueError("Recovery history lock changed")
            elif journal.exists_at(directory, recovery_path.name) or journal.exists_at(directory, recovery_anchor.name):
                raise ValueError("Recovery history lock appeared during observation")
            else:
                verify_no_recovery_history()
            deadline = journal.autonomous_deadline(str(contract))
            if deadline is None or deadline.isoformat() != saved["deadline_at"] or datetime.now(timezone.utc) >= deadline:
                raise ValueError("Preflight observation deadline cannot be verified")
            events = workflow.history(contract.parent / repo, value)
            if not events or events[-1][2].get("status") != "initialized":
                raise ValueError("Preflight predecessor state changed")
            state_path, previous = events[-1][1:]
            state_hash = workflow.guarded_sha(state_path, value)
            technical = value.get("autonomy", {}).get("technical_retries", 0)
            recovery_limit = value.get("autonomy", {}).get("preflight_recovery_retries", 0)
            attempt = saved["technical_retries_used"] + saved["preflight_recovery_retries_used"]
            selected = preflight_attempt(contract, value, repo, state_hash)
            marker = None
            if selected == attempt + 1 and selected > technical:
                marker = preflight_recovery.marker_path(contract, state_hash, selected - technical)
                recovery_record, _ = journal.read(marker)
                if recovery_record.get("prior_phase") != identifier:
                    raise ValueError("Preflight recovery refers to another attempt")
                next_id = preflight_recovery.identifier(state_hash, selected)
                if inspect_preflight_worker(contract, value, operations, next_id).get("status") != "absent":
                    raise ValueError("Preflight recovery recheck is active or unconfirmed")
            elif selected != attempt:
                raise ValueError("Saved preflight is not the selected current attempt")
            if identifier != preflight_recovery.identifier(state_hash, attempt):
                raise ValueError("Saved preflight identifier changed")
            if (saved["technical_retries_limit"] != technical or saved["technical_retries_used"] != min(attempt, technical)
                    or saved["preflight_recovery_retries_limit"] != recovery_limit
                    or saved["preflight_recovery_retries_used"] != max(0, attempt - technical)
                    or selected < preflight_limit(contract, value, repo, state_path, state_hash)):
                raise ValueError("Preflight status budget or selected attempt changed")
            failure, _ = preflight_recovery.failure_artifacts(contract, value, repo, state_path, state_hash, attempt,
                                                              workflow=workflow, journal=journal, live=True)
            if failure != "failed-check":
                raise ValueError("Preflight observation is not a failed check")
            task_path = operations / (identifier + "-gate-task.json")
            runtime.guard(contract, [task_path])
            task, _ = journal.read(task_path)
            if task.get("cwd") != str(project):
                raise ValueError("Preflight task project differs from the original controller")
            preflight(str(contract), identifier, task["argv"], task["cwd"], None, task["locks"])
            current = journal.inspect_current(operations, identifier)
            if current != saved["observation"] or current.get("status") != "finished":
                raise ValueError("Preflight operation observation changed")
            output = operations / (identifier + "-stdout")
            runtime.guard(contract, [output])
            summary, _ = journal.read(output)
            checks = summary["repos"][repo]["checks"]
            if checks != saved["checks"]:
                raise ValueError("Preflight check summary changed")
            evidence = {}
            out_dir = contract.parent / "preflight" / repo / identifier
            for check_id, item in checks.items():
                if not isinstance(item, dict):
                    raise ValueError("Invalid preflight check observation")
                for field, suffix in (("log", ".log"), ("evidence", "-record.json")):
                    reference = item.get(field)
                    if reference is None:
                        continue
                    if not isinstance(reference, dict):
                        raise ValueError("Invalid preflight artifact reference")
                    path = workflow.check_paths.artifact(out_dir, check_id, suffix)
                    runtime.guard(contract, [path])
                    if reference.get("path") != str(path) or workflow.guarded_sha(path, value) != reference.get("sha256"):
                        raise ValueError("Preflight evidence changed")
                    if field == "evidence":
                        evidence[check_id] = str(path)
            if evidence != saved["evidence_paths"]:
                raise ValueError("Preflight evidence selection changed")
            if journal.read_at(directory, launch_path.name)[0] != launch:
                raise ValueError("Preflight worker launch changed")
            journal.verify_worker_lock(directory, operations, identifier, worker, launch["worker_lock_sha256"], binding)
            journal.validate_lock_fds(locks, repository_fds)
            if recovery is None and (journal.exists_at(directory, recovery_path.name)
                                     or journal.exists_at(directory, recovery_anchor.name)):
                raise ValueError("Recovery history lock appeared during observation")
            if recovery is None:
                verify_no_recovery_history()
            if datetime.now(timezone.utc) >= deadline:
                raise ValueError("Preflight observation deadline expired")
            return str(marker) if marker is not None else None

        verify()
        yield verify


def advance(project_root, contract_path, repo, *, kind="gates", matrix_refresh=None):
    """Start, observe, or seal gates for a reviewed source version.

    An incomplete observation never certifies a check. A caller must reconcile
    an interrupted operation and handle failed or unsupported gates separately.
    """
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Gate step requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown gate repository")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, project / RUNNER, project / review.HELPER, operations,
                             operations / "gates-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("gates-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            retry_budget = {}
            result = _advance(project, contract, value, repo, kind, matrix_refresh=matrix_refresh,
                              retry_budget=retry_budget)
            result = {**result, **retry_budget}
            return observe_failed_dependencies(contract, value, repo, kind, result)
        finally:
            os.close(fd)


def observe_failed_dependencies(contract, value, repo, kind, result):
    """Observe explicitly declared dependencies before dispatching a source repair."""
    if (kind not in {"pre-review", "gates"} or result.get("status") != "blocked"
            or result.get("phase_status") != "failed"
            or (value.get("autonomy") or {}).get("recovery_retries", 0) <= 0):
        return result
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    checks = result.get("checks" if kind == "pre-review" else "gate_results")
    if not isinstance(checks, dict):
        return result
    declared = {item["id"]: item for item in value[group][repo]}
    events = workflow.history(contract.parent / repo, value)
    if not events:
        raise ValueError("Failed check has no current repository state")
    for check_id in sorted(checks):
        check, declaration = checks[check_id], declared.get(check_id, {})
        if (not isinstance(check, dict) or check.get("status") != "failed"
                or "recovery_probe" not in declaration):
            continue
        observation = load("recovery_probe").observe(str(contract), repo, events[-1][1],
                                                       result["phase_id"], check_id, "before")
        if observation["status"] == "available":
            continue
        if observation["status"] in {"running", "uncertain"}:
            reconciliation = observation.get("reconciliation_required") is True
            return {**result, "status": observation["status"],
                    "reason": observation.get("reason", "Observing failed check dependency") if reconciliation
                              else "Observing failed check dependency",
                    **({"reconciliation_required": True} if reconciliation else {}),
                    "dependency_observation": observation, "check_id": check_id}
        reason = ("Declared check dependency is unavailable" if observation["status"] == "unavailable"
                  else "Declared check dependency could not be verified")
        return {**result, "phase_status": "blocked", "failed_phase_status": "failed", "reason": reason,
                "check_id": check_id, "blocker": observation.get("operation"),
                "dependency_observation": observation}
    return result


def finish_pre_review(project, contract, value, repo, previous, events, identifier, out_dir, observation, matrix_refresh=None):
    """Use actual check outputs and ordinary lifecycle validation to advance."""
    output = contract.parent / "operations" / (identifier + "-stdout")
    runtime.guard(contract, [output])
    try:
        with journal.open_regular(output) as handle:
            summary = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        summary = None
    result = observation.get("result", {})
    actual_exit = result.get("exit_code") if observation["status"] == "finished" else None
    repos = summary.get("repos") if isinstance(summary, dict) else None
    entry = repos.get(repo) if isinstance(repos, dict) else None
    checks = entry.get("checks") if isinstance(entry, dict) else None
    declared = {item["id"] for item in value["pre_review_checks"][repo]}
    static_ids = {item["id"] for item in value["pre_review_checks"][repo] if item.get("kind") == "static"}
    valid = (isinstance(summary, dict) and summary.get("command") == "checks"
             and summary.get("status") == ("incomplete" if static_ids else "passed") and summary.get("exit_code") == 0
             and (actual_exit == 0 or observation["status"] == "uncertain")
             and isinstance(repos, dict) and set(repos) == {repo} and isinstance(entry, dict)
             and entry.get("group") == "pre_review_checks"
             and isinstance(checks, dict) and set(checks) == declared
             and all(isinstance(item, dict) and item.get("selected") is True
                     and item.get("status") == ("unsupported" if cid in static_ids else "passed")
                     for cid, item in checks.items()))
    evidence = {}
    if isinstance(checks, dict):
        for identifier_key, check_entry in checks.items():
            if identifier_key not in declared or not isinstance(check_entry, dict):
                continue
            reference = check_entry.get("evidence")
            if not isinstance(reference, dict):
                continue
            path = workflow.check_paths.artifact(out_dir, identifier_key, "-record.json")
            runtime.guard(contract, [path])
            if reference.get("path") != str(path) or not review.phase.artifact_exists(path):
                valid = False
                continue
            if workflow.guarded_sha(path, value) != reference.get("sha256"):
                raise ValueError("Pre-review evidence changed after check execution")
            evidence[identifier_key] = str(path)
    static_phase = "auto-static-pre-review-" + workflow.guarded_sha(events[-1][1], value)
    for check_id in static_ids:
        path = contract.parent / "static-checks" / repo / static_phase / (workflow.state.digest(check_id) + "-evidence.json")
        runtime.guard(contract, [path])
        if not review.phase.artifact_exists(path):
            valid = False
        else:
            evidence[check_id] = str(path)
    valid = valid and set(evidence) == declared
    static_error = None
    if valid and static_ids:
        try:
            selected = deliverable_snapshot(project, contract, value, repo, previous,
                                            workflow.guarded_sha(events[-1][1], value), create=False)
            binding, _ = workflow.deliverable_binding(value, repo, selected)
            workflow.check_set(value, repo, "pre_review_checks", [evidence[item["id"]]
                               for item in value["pre_review_checks"][repo]],
                               workflow.event_manifest(value, repo, previous), delivery=binding)
        except (ValueError, OSError, KeyError) as error:
            valid = False
            static_error = str(error)
    phase_status = "passed" if valid else "failed" if isinstance(summary, dict) and summary.get("status") == "failed" else "blocked"
    review.phase.helper(project, contract, identifier, "phase-end", {"phase": "pre-review", "repo": repo,
                        "status": phase_status, "end_reason": "done" if phase_status != "blocked" else "unknown"})
    if not valid:
        failures = []
        # A failed runner status alone is not enough to dispatch a writer. Bind each
        # reported failed check to its actual command result and predecessor source.
        if (phase_status == "failed" and isinstance(summary, dict) and summary.get("command") == "checks"
                and summary.get("exit_code") == 1 and (actual_exit == 1 or observation["status"] == "uncertain")
                and isinstance(repos, dict) and set(repos) == {repo} and isinstance(entry, dict)
                and entry.get("group") == "pre_review_checks" and isinstance(checks, dict)
                and set(checks) == declared):
            for check_id in sorted(declared):
                item = checks[check_id]
                if not isinstance(item, dict) or item.get("status") != "failed":
                    continue
                exit_code = item.get("exit_code")
                path = evidence.get(check_id)
                if item.get("selected") is not True or type(exit_code) is not int or exit_code == 0 or not path:
                    failures = []
                    break
                record = workflow.guarded_load(path, value)
                if record.get("exit_code") != exit_code:
                    raise ValueError("Pre-review check exit code differs from its evidence")
                workflow.gate_failure_proof(value, repo, path, previous)
                failures.append({"id": check_id, "path": path, "sha256": workflow.guarded_sha(path, value)})
        return {"status": "blocked", "phase_id": identifier, "phase_status": phase_status,
                "reason": ("Pre-review evidence validation failed: " + static_error if static_error else
                           "Pre-review checks did not all produce passing evidence"), "checks": checks,
                "evidence_paths": evidence, "repairable_failures": failures, "observation": observation}
    request_path = out_dir / "transition-request.json"
    request = {"status": "pre-review-passed", "source_manifest": previous["source_manifest"],
               "pre_review_evidence_paths": [evidence[item["id"]] for item in value["pre_review_checks"][repo]]}
    state_hash = workflow.guarded_sha(events[-1][1], value)
    base = "auto-pre-review-" + state_hash
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    if match:
        request["pre_review_retry"] = check_retry_binding(contract, value, repo, state_hash, "pre-review",
                                                          identifier, int(match.group(1)))
    if matrix_refresh is not None:
        if (not isinstance(matrix_refresh, dict) or matrix_refresh.get("status") != "ready"
                or not isinstance(matrix_refresh.get("phase_id"), str) or not isinstance(matrix_refresh.get("matrix_path"), str)):
            raise ValueError("Invalid matrix refresh handoff")
        request.update(matrix_path=matrix_refresh["matrix_path"], matrix_refresh_phase_id=matrix_refresh["phase_id"])
    delivery = deliverable_snapshot(project, contract, value, repo, previous,
                                    workflow.guarded_sha(events[-1][1], value), create=False)
    if delivery is not None:
        request["deliverable_manifest_path"] = delivery
    if matrix_refresh is not None:
        # A later approved addition may require a fresh matrix while the
        # already-run checks remain bound to this same source state. Preserve
        # the prior immutable request and give the changed handoff its own ID.
        request_path = out_dir / ("transition-request-" + workflow.state.digest(request) + ".json")
    runtime.guard(contract, [request_path])
    review.review.publish_once(request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    return {"status": "pre-review-passed", "phase_id": identifier, "state_path": str(out),
            "evidence_paths": request["pre_review_evidence_paths"]}


def finish_preflight(project, contract, value, repo, previous, events, identifier, out_dir, observation):
    """Advance only after actual checks and declared prerequisites validate."""
    output = contract.parent / "operations" / (identifier + "-stdout")
    runtime.guard(contract, [output])
    try:
        with journal.open_regular(output) as handle:
            summary = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        summary = None
    result = observation.get("result", {})
    actual_exit = result.get("exit_code") if observation["status"] == "finished" else None
    repos = summary.get("repos") if isinstance(summary, dict) else None
    entry = repos.get(repo) if isinstance(repos, dict) else None
    checks = entry.get("checks") if isinstance(entry, dict) else None
    prerequisites = [item for item in value.get("prerequisites", [])
                     if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item)]
    declared = {item["id"] for item in value["preflight_checks"][repo]} | {item["id"] for item in prerequisites}
    static_ids = {item["id"] for item in [*value["preflight_checks"][repo], *prerequisites] if item.get("kind") == "static"}
    valid = (isinstance(summary, dict) and summary.get("command") == "checks"
             and summary.get("status") == ("incomplete" if static_ids else "passed") and summary.get("exit_code") == 0
             and (actual_exit == 0 or observation["status"] == "uncertain")
             and isinstance(repos, dict) and set(repos) == {repo} and isinstance(entry, dict)
             and entry.get("repo") == repo and entry.get("group") == "preflight_checks"
             and isinstance(checks, dict) and set(checks) == declared
             and all(isinstance(item, dict) and item.get("selected") is True
                     and item.get("status") == ("unsupported" if check_id in static_ids else "passed")
                     for check_id, item in checks.items()))
    evidence = {}
    if isinstance(checks, dict):
        for check_id, item in checks.items():
            if check_id not in declared or not isinstance(item, dict) or not isinstance(item.get("evidence"), dict):
                continue
            path = workflow.check_paths.artifact(out_dir, check_id, "-record.json")
            runtime.guard(contract, [path])
            reference = item["evidence"]
            if reference.get("path") != str(path) or not review.phase.artifact_exists(path):
                valid = False
                continue
            if workflow.guarded_sha(path, value) != reference.get("sha256"):
                raise ValueError("Preflight evidence changed after check execution")
            evidence[check_id] = str(path)
    static_phase = "auto-static-preflight-" + workflow.guarded_sha(events[-1][1], value)
    for check_id in static_ids:
        path = contract.parent / "static-checks" / repo / static_phase / (workflow.state.digest(check_id) + "-evidence.json")
        runtime.guard(contract, [path])
        if not review.phase.artifact_exists(path):
            valid = False
        else:
            evidence[check_id] = str(path)
    valid = valid and set(evidence) == declared
    candidate = out_dir / "preflight-candidate.json"
    runtime.guard(contract, [candidate])
    reason = "Preflight checks did not all produce passing evidence"
    if valid:
        report = {"schema_version": 2, "run_id": value["run_id"], "repo": repo, "status": "passed",
                  "evidence_paths": [evidence[item["id"]] for item in value["preflight_checks"][repo]]}
        if prerequisites:
            report["prerequisite_evidence_paths"] = {item["id"]: evidence[item["id"]] for item in prerequisites}
        state_hash = workflow.guarded_sha(events[-1][1], value)
        base = "auto-preflight-" + state_hash
        match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
        if match:
            recovery_used = max(0, int(match.group(1)) - value.get("autonomy", {}).get("technical_retries", 0))
            if recovery_used:
                report["recovery_retry"] = {"state_path": str(events[-1][1]), "state_sha256": state_hash,
                                            "successful_phase": identifier, "count": recovery_used}
            markers = []
            for number in range(int(match.group(1))):
                prior = base if number == 0 else base + "-retry-" + str(number)
                marker, *_ = preintent_retry.paths(contract, prior)
                runtime.guard(contract, [marker])
                if workflow.guarded_exists(marker, value):
                    markers.append(prior)
            if markers:
                report["preintent_retry"] = {"state_path": str(events[-1][1]), "state_sha256": state_hash,
                                             "successful_phase": identifier, "retired_phases": markers}
        review.review.publish_once(candidate, report)
        try:
            workflow.preflight(value, repo, str(candidate), workflow.event_manifest(value, repo, previous),
                               verify_autonomous_operation=False)
        except (ValueError, OSError, KeyError) as error:
            valid = False
            reason = "Preflight evidence or prerequisite validation failed: " + str(error)
    phase_status = "passed" if valid else "failed" if isinstance(summary, dict) and summary.get("status") == "failed" else "blocked"
    review.phase.helper(project, contract, identifier, "phase-end", {"phase": "preflight", "repo": repo,
                        "status": phase_status, "end_reason": "done" if phase_status == "passed" else "unknown"})
    if not valid:
        return {"status": "blocked", "phase_id": identifier, "phase_status": phase_status, "reason": reason,
                "checks": checks, "evidence_paths": evidence, "observation": observation}
    request_path = out_dir / "transition-request.json"
    request = {"status": "ready", "source_manifest": previous["source_manifest"], "preflight_path": str(candidate)}
    runtime.guard(contract, [request_path])
    review.review.publish_once(request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    return {"status": "ready", "phase_id": identifier, "state_path": str(out), "evidence_paths": report["evidence_paths"],
            **({"prerequisite_evidence_paths": report["prerequisite_evidence_paths"]} if prerequisites else {})}


def validate_prerequisite_operation(value, repo, report_path, report):
    """Bind autonomous prerequisite evidence to the completed preflight worker and current initial state."""
    contract = Path(value["_contract_path"])
    root = contract.parent
    events = workflow.history(root / repo, value)
    workflow.require(events and events[-1][2].get("status") == "initialized",
                     "Autonomous prerequisite requires the initialized state")
    previous_path, previous = events[-1][1:]
    state_hash = workflow.guarded_sha(previous_path, value)
    directory = Path(report_path).parent
    identifier = directory.name
    base = "auto-preflight-" + state_hash
    match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier)
    workflow.require(match is not None and Path(report_path).name == "preflight-candidate.json",
                     "Autonomous prerequisite report has an invalid attempt")
    attempt = int(match.group(1)) if match and match.group(1) else 0
    expected_id, _, _, expected_dir, _ = parameters(contract, value, repo, previous, state_hash, "preflight", attempt)
    workflow.require(identifier == expected_id and directory == expected_dir,
                     "Autonomous prerequisite report is outside its preflight attempt")
    workflow.require(preflight_attempt(contract, value, repo, state_hash, historical=True) == attempt,
                     "Autonomous prerequisite attempt does not follow the preflight retry history")
    operations = root / "operations"
    prior_paths = []
    recovery_count = max(0, attempt - value.get("autonomy", {}).get("technical_retries", 0))
    if recovery_count:
        workflow.require(report.get("recovery_retry") == {"state_path": str(previous_path), "state_sha256": state_hash,
                         "successful_phase": identifier, "count": recovery_count},
                         "Autonomous prerequisite lacks its recovery binding")
        for number in range(1, recovery_count + 1):
            prior_paths.extend(Path(path) for path in preflight_recovery.validate(
                contract, value, repo, previous_path, state_hash, number, workflow=workflow, journal=journal))
    for number in range(attempt):
        prior = base if number == 0 else base + "-retry-" + str(number)
        candidates = [root / "telemetry" / (prior + suffix) for suffix in ("-start.json", "-end.json")]
        candidates += [operations / (prior + suffix) for suffix in
                       ("-gate-task.json", "-intent.json", "-result.json", "-process.json",
                        "-process-end.json", "-stdout", "-stderr")]
        runtime.guard(contract, candidates)
        prior_paths.extend(path for path in candidates if workflow.guarded_exists(path, value))
        retired_marker, *_ = preintent_retry.paths(contract, prior)
        if workflow.guarded_exists(retired_marker, value):
            prior_paths.extend(Path(path) for path in preintent_retry.validate(contract, value, repo, prior, state_hash,
                workflow=workflow, journal=journal, live=False))
        prior_intent = operations / (prior + "-intent.json")
        if workflow.guarded_exists(prior_intent, value):
            prior_paths.extend(Path(path) for path in load("check_handoff_evidence").paths(contract, value, prior,
                                                                                           workflow=workflow))
        output = operations / (prior + "-stdout")
        if not workflow.guarded_exists(output, value):
            continue  # A retired pre-intent launch has no worker result.
        with journal.open_regular(output) as handle:
            prior_summary = json.load(handle)
        repos = prior_summary.get("repos") if isinstance(prior_summary, dict) else None
        checks = repos.get(repo, {}).get("checks") if isinstance(repos, dict) and isinstance(repos.get(repo), dict) else None
        workflow.require(isinstance(checks, dict), "Earlier preflight check summary is missing")
        initial = workflow.event_manifest(value, repo, previous)
        for check_id, entry in checks.items():
            workflow.require(isinstance(entry, dict), "Invalid earlier preflight check result")
            reference = entry.get("evidence")
            if reference is None:
                continue
            evidence_path = workflow.check_paths.artifact(root / "preflight" / repo / prior, check_id, "-record.json")
            runtime.guard(contract, [evidence_path])
            workflow.require(isinstance(reference, dict) and reference == {
                "path": str(evidence_path), "sha256": workflow.guarded_sha(evidence_path, value)},
                "Earlier preflight evidence changed")
            record = workflow.guarded_load(evidence_path, value)
            status = record.get("status") if isinstance(record, dict) else None
            workflow.require(status in {"passed", "failed"}, "Invalid earlier preflight evidence status")
            seals = record.get("artifact_hashes")
            workflow.require(isinstance(seals, dict), "Earlier preflight evidence lacks seals")
            workflow.check_seals(seals, value)
            prior_paths.extend(Path(item) for item in workflow.proof(value, repo, str(evidence_path), initial,
                                check_id, "orchestrator", expected_status=status, historical_seals=seals))
    task_path = operations / (identifier + "-gate-task.json")
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    paths = [task_path, start_path, end_path, *(operations / (identifier + suffix) for suffix in
             ("-intent.json", "-stdout", "-stderr"))]
    runtime.guard(contract, paths)
    task, _ = journal.read(task_path)
    start, start_hash = journal.read(start_path)
    end, _ = journal.read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "preflight"}
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and all(start.get(key) == expected and end.get(key) == expected for key, expected in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == start_hash
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]),
                     "Autonomous prerequisite preflight boundaries are invalid")
    workflow.require(isinstance(task, dict) and isinstance(task.get("cwd"), str)
                     and isinstance(task.get("argv"), list) and isinstance(task.get("locks"), list),
                     "Autonomous prerequisite worker task is invalid")
    bootstrap_path = previous.get("autonomy_bootstrap_path")
    if bootstrap_path:
        bootstrap = workflow.guarded_load(bootstrap_path, value)
        workflow.require(isinstance(bootstrap, dict) and task["cwd"] == bootstrap.get("project_root"),
                         "Autonomous prerequisite worker has the wrong project root")
    preflight(str(contract), identifier, task["argv"], task["cwd"], None, task["locks"])
    observation = journal.inspect(operations, identifier)
    intent = observation.get("intent", {})
    workflow.require(intent.get("argv") == task["argv"] and intent.get("cwd") == task["cwd"]
                     and intent.get("locks") == task["locks"] and intent.get("stdin_sha256") is None
                     and intent.get("policy_contract") == str(contract),
                     "Autonomous prerequisite worker differs from its task")
    paths.extend(Path(path) for path in load("check_handoff_evidence").paths(contract, value, identifier,
                                                                             workflow=workflow))
    if observation.get("status") == "finished":
        workflow.require(observation.get("result", {}).get("exit_code") == 0,
                         "Autonomous prerequisite worker did not pass")
        paths.append(operations / (identifier + "-result.json"))
    else:
        process = observation.get("process", {})
        workflow.require(observation.get("status") == "uncertain" and process.get("status") == "exited"
                         and all(journal.file_sha256(operations / (identifier + suffix)) == process.get(key)
                                 for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))),
                         "Autonomous prerequisite worker result is unavailable")
        paths.extend([operations / (identifier + "-process.json"), operations / (identifier + "-process-end.json")])
    runtime.guard(contract, paths)
    with journal.open_regular(operations / (identifier + "-stdout")) as handle:
        summary = json.load(handle)
    workflow.require(isinstance(summary, dict), "Autonomous prerequisite worker summary is invalid")
    repos = summary.get("repos")
    workflow.require(isinstance(repos, dict) and set(repos) == {repo} and isinstance(repos[repo], dict)
                     and repos[repo].get("repo") == repo and repos[repo].get("group") == "preflight_checks",
                     "Autonomous prerequisite worker summary has the wrong repository")
    checks = repos[repo].get("checks")
    autonomous_items = [item for item in value.get("prerequisites", [])
                        if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item)]
    static_ids = {item["id"] for item in [*value["preflight_checks"][repo], *autonomous_items]
                  if item.get("kind") == "static"}
    workflow.require(summary.get("command") == "checks"
                     and summary.get("status") == ("incomplete" if static_ids else "passed")
                     and summary.get("exit_code") == 0 and isinstance(checks, dict),
                     "Autonomous prerequisite worker summary is invalid")
    declared = {item["id"] for item in value["preflight_checks"][repo]} | {
        item["id"] for item in value.get("prerequisites", [])
        if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item)}
    workflow.require(set(checks) == declared and all(isinstance(item, dict) and item.get("selected") is True
                     and item.get("status") == ("unsupported" if check_id in static_ids else "passed")
                     for check_id, item in checks.items()),
                     "Autonomous prerequisite worker omitted a preflight check")
    for identifier_key, evidence_path in report["prerequisite_evidence_paths"].items():
        if identifier_key in static_ids:
            continue  # The independent checker operation is validated separately by preflight().
        entry = checks.get(identifier_key, {})
        workflow.require(isinstance(entry, dict) and entry.get("selected") is True and entry.get("status") == "passed"
                         and entry.get("evidence") == {"path": evidence_path,
                                                      "sha256": workflow.guarded_sha(evidence_path, value)},
                         "Autonomous prerequisite does not bind its worker result")
    return [str(path) for path in [*prior_paths, *paths]]


def preflight_limit(contract, value, repo, state_path, state_hash):
    technical = value.get("autonomy", {}).get("technical_retries", 0)
    maximum = value.get("autonomy", {}).get("preflight_recovery_retries", 0)
    operations = contract.parent / "operations"
    runtime.guard(contract, [operations])
    prefix = re.escape(preflight_recovery.identifier(state_hash, 0))
    names = workflow.guarded_names(operations, value) if workflow.guarded_exists(operations, value) else []
    matches = [re.fullmatch(prefix + r"-recovery-([1-9][0-9]*)\.json", name) for name in names]
    numbers = sorted(int(match.group(1)) for match in matches if match)
    if numbers != list(range(1, len(numbers) + 1)) or (numbers and numbers[-1] > maximum):
        raise ValueError("Preflight recovery history has a gap or exceeds its budget")
    for number in numbers:
        marker = preflight_recovery.marker_path(contract, state_hash, number)
        runtime.guard(contract, [marker])
        preflight_recovery.validate(contract, value, repo, state_path, state_hash, number,
                                   workflow=workflow, journal=journal)
    return technical + len(numbers)


def preflight_attempt(contract, value, repo, state_hash, *, historical=False):
    """Retry only a recorded failed probe, never an unsupported or unknown result."""
    events = workflow.history(contract.parent / repo, value)
    if not events or workflow.guarded_sha(events[-1][1], value) != state_hash:
        raise ValueError("Preflight retry state changed")
    limit = preflight_limit(contract, value, repo, events[-1][1], state_hash)
    technical = value.get("autonomy", {}).get("technical_retries", 0)
    # A validated legacy recovery record already seals and revalidates every
    # failed operation before its authorized retry. Observe those attempts as
    # history; they must never be relaunched or retroactively given a binding.
    legacy_recovery_through = limit if limit > technical else 0
    operations = contract.parent / "operations"
    base = "auto-preflight-" + state_hash
    for attempt in range(limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        task_path = operations / (identifier + "-gate-task.json")
        runtime.guard(contract, [task_path])
        if review.phase.artifact_exists(task_path):
            task, _ = journal.read(task_path)
            canonical = parameters(contract, value, repo, events[-1][2], state_hash, "preflight", attempt)[-1]
            if isinstance(task, dict) and historical_static_argv(task.get("argv"), canonical, "--empirical-only"):
                return attempt
        start_path = contract.parent / "telemetry" / (identifier + "-start.json")
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, *_ = preintent_retry.paths(contract, identifier)
        runtime.guard(contract, [start_path, end_path, operations, marker])
        if review.phase.artifact_exists(marker):
            recorded_marker = workflow.guarded_load(marker, value)
            bound_lock = isinstance(recorded_marker, dict) and "worker_lock_sha256" in recorded_marker
            preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal,
                                     live=not historical and (attempt >= legacy_recovery_through or bound_lock))
            if not historical and attempt < legacy_recovery_through and not bound_lock:
                # Historical validation preserves the original launch binding;
                # a live observation still has to rule out a late worker.
                status = journal.inspect(operations, identifier).get("status")
                if status == "running":
                    raise BlockingIOError("Preflight worker lock is busy")
                if status != "absent":
                    raise ValueError("Preflight worker is not confirmed absent")
            if attempt == limit:
                return attempt
            continue
        if not review.phase.artifact_exists(end_path):
            for directory in (contract.parent / "telemetry", operations):
                runtime.guard(contract, [directory])
                if workflow.guarded_exists(directory, value):
                    for name in workflow.guarded_names(directory, value):
                        match = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                        if match and int(match.group(1)) > attempt:
                            raise ValueError("Preflight attempt history has a missing earlier boundary")
            return attempt
        start, start_hash = journal.read(start_path)
        end, _ = journal.read(end_path)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": identifier, "phase": "preflight"}
        if (not isinstance(start, dict) or not isinstance(end, dict)
                or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
                or start.get("event") != "phase-start" or end.get("event") != "phase-end"
                or end.get("start_sha256") != start_hash):
            raise ValueError("Preflight attempt boundaries changed")
        if end.get("status") != "failed" or attempt == limit:
            return attempt
        runtime.guard(contract, [operations / (identifier + suffix) for suffix in
                                 (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr")])
        recorded_recovery = attempt < legacy_recovery_through
        observed = (journal.inspect(operations, identifier) if historical or recorded_recovery
                    else journal.inspect_current(operations, identifier))
        if (recorded_recovery and not historical and isinstance(observed.get("intent"), dict)
                and "worker_lock_sha256" in observed["intent"]):
            observed = journal.inspect_current(operations, identifier)
        if observed.get("status") == "running" or observed.get("binding_status") == "unverified":
            return attempt
        if (historical or recorded_recovery) and observed.get("intent"):
            load("check_handoff_evidence").paths(contract, value, identifier, workflow=workflow)
        intent = observed.get("intent")
        if (not isinstance(intent, dict) or intent.get("policy_contract") != str(contract)
                or intent.get("stdin_sha256") is not None or not isinstance(intent.get("argv"), list)
                or not isinstance(intent.get("cwd"), str) or not isinstance(intent.get("locks"), list)):
            raise ValueError("Preflight attempt lacks its recorded operation")
        preflight(str(contract), identifier, intent["argv"], intent["cwd"], None, intent["locks"])
        if observed.get("status") == "finished":
            if observed.get("result", {}).get("exit_code") != 1:
                return attempt
        elif observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
            process = observed["process"]
            if any(journal.file_sha256(operations / (identifier + suffix)) != process.get(key)
                   for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))):
                raise ValueError("Preflight attempt output changed")
        else:
            return attempt
        with journal.open_regular(operations / (identifier + "-stdout")) as handle:
            summary = json.load(handle)
        if (not isinstance(summary, dict) or summary.get("command") != "checks"
                or summary.get("status") != "failed" or summary.get("exit_code") != 1):
            return attempt
    raise ValueError("Preflight retry selection failed")


@contextmanager
def bound_preflight_recovery_boundary(contract, value, repo, state_path, state_hash, number, reason,
                                      decision, directory, gate_fd):
    """Retain every relevant worker lock and affected state until recovery is sealed."""
    operations = contract.parent / "operations"
    technical = value.get("autonomy", {}).get("technical_retries", 0)
    first = 0 if number == 1 else technical + number - 1
    attempts = [preflight_recovery.identifier(state_hash, index) for index in range(first, technical + number)]
    hashes = decision.get("artifact_hashes", {})
    identities = [identifier for identifier in attempts if str(operations / (identifier + "-worker-lock.json")) in hashes]
    binding = runtime.state.controller_binding.current()
    if identities and (binding is None or binding.get("contract_path") != str(contract)):
        raise ValueError("Preflight worker recovery requires the original controller binding")
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [contract.parent, *(Path(item["path"]) for item in expected_locks)])
    with ExitStack() as stack:
        repository_fds = []
        repository_root = journal.repository_locks.directory(create=True)
        runtime.guard(contract, [repository_root])
        repository_dir = stack.enter_context(journal.open_directory(repository_root))
        for item in expected_locks:
            path = Path(item["path"])
            descriptor = journal.descriptor_paths.open_shared_file(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                                   0o600, dir_fd=repository_dir)
            stack.callback(os.close, descriptor)
            mode = fcntl.LOCK_EX if item["mode"] == "exclusive" else fcntl.LOCK_SH
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("Preflight repository lock cannot be verified")
            repository_fds.append(descriptor)
        workers = []
        for identifier in attempts:
            launch = None
            if identifier in identities:
                launch_path = operations / (identifier + "-worker-request.json")
                runtime.guard(contract, [launch_path])
                launch, _ = journal.read(launch_path)
                if not isinstance(launch, dict) or not isinstance(launch.get("worker_lock_sha256"), str):
                    raise ValueError("Preflight worker lock binding is missing")
                journal.worker_lock_access(binding, operations, identifier)
            runtime.guard(contract, [operations / (identifier + ".lock")])
            descriptor = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if launch is not None:
                journal.verify_worker_lock(directory, operations, identifier, descriptor, launch["worker_lock_sha256"], binding)
            workers.append((identifier, descriptor, launch))
        root = stack.enter_context(workflow.state.open_directory(contract.parent))
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def verify():
            runtime.guard(contract, [contract.parent, operations, operations / "gates-step.lock",
                                     *(Path(item["path"]) for item in expected_locks)])
            if (not os.path.samestat(os.stat(contract.parent, follow_symlinks=False), os.fstat(root))
                    or not os.path.samestat(os.stat(operations.name, dir_fd=root, follow_symlinks=False), os.fstat(directory))
                    or not os.path.samestat(os.stat("gates-step.lock", dir_fd=directory, follow_symlinks=False),
                                            os.fstat(gate_fd))):
                raise ValueError("Preflight recovery serialization lock changed")
            journal.validate_lock_fds(expected_locks, repository_fds)
            for identifier, descriptor, launch in workers:
                info = os.fstat(descriptor)
                named = os.stat(identifier + ".lock", dir_fd=directory, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) & 0o077 or not os.path.samestat(info, named)):
                    raise ValueError("Preflight worker lock changed during recovery")
                if launch is not None:
                    journal.verify_worker_lock(directory, operations, identifier, descriptor,
                                               launch["worker_lock_sha256"], binding)
                    current, _ = journal.read(operations / (identifier + "-worker-request.json"))
                    if current != launch:
                        raise ValueError("Preflight worker launch changed during recovery")
            deadline = journal.autonomous_deadline(str(contract))
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise ValueError("Autonomous deadline reached before preflight recovery publication")
            events = workflow.history(contract.parent / repo, value)
            if not events or events[-1][1] != state_path or workflow.guarded_sha(state_path, value) != state_hash:
                raise ValueError("Preflight recovery state changed before publication")
            current = preflight_recovery.decision(contract, value, repo, state_path, state_hash, number, reason,
                                                  workflow=workflow, journal=journal)
            if current != decision:
                raise ValueError("Preflight recovery evidence changed before publication")
            for identifier in attempts:
                retired, *_ = preintent_retry.paths(contract, identifier)
                runtime.guard(contract, [retired])
                if review.phase.artifact_exists(retired):
                    preintent_retry.validate(contract, value, repo, identifier, state_hash,
                                             workflow=workflow, journal=journal, live=True)
                task_path = operations / (identifier + "-gate-task.json")
                runtime.guard(contract, [task_path])
                task, _ = journal.read(task_path)
                preflight(str(contract), identifier, task["argv"], task["cwd"], None, task["locks"])
            journal.validate_lock_fds(expected_locks, repository_fds)
            for identifier, descriptor, launch in workers:
                named = os.stat(identifier + ".lock", dir_fd=directory, follow_symlinks=False)
                if not os.path.samestat(named, os.fstat(descriptor)):
                    raise ValueError("Preflight worker lock changed during recovery")
                if launch is not None:
                    journal.verify_worker_lock(directory, operations, identifier, descriptor,
                                               launch["worker_lock_sha256"], binding)
            deadline = journal.autonomous_deadline(str(contract))
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise ValueError("Autonomous deadline reached before preflight recovery publication")

        verify()
        yield verify


def record_preflight_recovery(project_root, contract_path, repo, reason, *, inherited_policy=(),
                              expected_contract_sha256=None, host_verifier=None, host_gate=None, rejoin_only=False,
                              expected_prior_phase=None):
    """Authorize a bounded recheck under the caller's original controller binding."""
    policies = runtime.normalize_policy(inherited_policy)
    if policies and expected_contract_sha256 is None:
        raise ValueError("Inherited recovery policy requires the selected contract hash")
    if expected_contract_sha256 is not None and (not isinstance(expected_contract_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_contract_sha256) is None):
        raise ValueError("Invalid selected recovery contract hash")
    if policies or expected_contract_sha256 is not None:
        with runtime.state.controller_binding.scope(contract_path, policies, expected_contract_sha256):
            return _record_preflight_recovery(project_root, contract_path, repo, reason, host_verifier=host_verifier,
                                              host_gate=host_gate, rejoin_only=rejoin_only, expected_prior_phase=expected_prior_phase)
    return _record_preflight_recovery(project_root, contract_path, repo, reason, host_verifier=host_verifier,
                                      host_gate=host_gate, rejoin_only=rejoin_only, expected_prior_phase=expected_prior_phase)


def _record_preflight_recovery(project_root, contract_path, repo, reason, *, host_verifier=None, host_gate=None,
                               rejoin_only=False, expected_prior_phase=None):
    """Record or rejoin an existing preflight recovery without rewriting its history."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Preflight recovery requires absolute paths")
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown preflight recovery repository")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, operations, operations / "gates-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("gates-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            if host_verifier is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise BlockingIOError("Preflight gate is busy; observe the current operation") from error
            else:
                fcntl.flock(fd, fcntl.LOCK_EX)
            if host_verifier is not None:
                host_verifier()
            events = workflow.history(contract.parent / repo, value)
            if not events or events[-1][2].get("status") != "initialized":
                raise ValueError("Preflight recovery requires an initialized repository")
            workflow.validate_history(str(contract), repo)
            state_path, previous = events[-1][1:]
            state_hash = workflow.guarded_sha(state_path, value)
            require_initial_scope(value, previous)
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            limit = value.get("autonomy", {}).get("preflight_recovery_retries", 0)
            for number in range(1, limit + 1):
                marker = preflight_recovery.marker_path(contract, state_hash, number)
                runtime.guard(contract, [marker])
                if review.phase.artifact_exists(marker):
                    preflight_recovery.validate(contract, value, repo, state_path, state_hash, number,
                                               workflow=workflow, journal=journal)
                    attempt = value.get("autonomy", {}).get("technical_retries", 0) + number
                    end = contract.parent / "telemetry" / (preflight_recovery.identifier(state_hash, attempt) + "-end.json")
                    retirement, *_ = preintent_retry.paths(contract, preflight_recovery.identifier(state_hash, attempt))
                    runtime.guard(contract, [end, retirement])
                    if not review.phase.artifact_exists(end) and not review.phase.artifact_exists(retirement):
                        if expected_prior_phase is not None:
                            saved_marker, _ = journal.read(marker)
                            if not isinstance(saved_marker, dict) or saved_marker.get("prior_phase") != expected_prior_phase:
                                raise ValueError("Preflight recovery names a different failed operation")
                        with host_gate() if host_gate is not None else nullcontext():
                            identifier = preflight_recovery.identifier(state_hash, attempt)
                            observed = inspect_preflight_worker(contract, value, operations, identifier)
                            if observed.get("status") != "absent":
                                raise ValueError("Preflight recovery recheck is active or unconfirmed; observe its operation")
                            if host_verifier is not None:
                                host_verifier()
                        return {"status": "recorded", "recovery_path": str(marker), "recovery": number,
                                "limit": limit, "rejoined": True}
                    continue
                if rejoin_only:
                    raise ValueError("No recorded preflight recovery is available to resume")
                decision = preflight_recovery.decision(contract, value, repo, state_path, state_hash, number, reason,
                                                       workflow=workflow, journal=journal)
                if expected_prior_phase is not None and decision.get("prior_phase") != expected_prior_phase:
                    raise ValueError("Preflight recovery names a different failed operation")
                technical = value.get("autonomy", {}).get("technical_retries", 0)
                first = 0 if number == 1 else technical + number - 1
                for attempt in range(first, technical + number):
                    prior = preflight_recovery.identifier(state_hash, attempt)
                    retired, *_ = preintent_retry.paths(contract, prior)
                    runtime.guard(contract, [retired])
                    if review.phase.artifact_exists(retired):
                        preintent_retry.validate(contract, value, repo, prior, state_hash,
                                                 workflow=workflow, journal=journal, live=True)
                    task_path = operations / (prior + "-gate-task.json")
                    runtime.guard(contract, [task_path])
                    task, _ = journal.read(task_path)
                    preflight(str(contract), prior, task["argv"], task["cwd"], None, task["locks"])
                with bound_preflight_recovery_boundary(contract, value, repo, state_path, state_hash, number,
                                                       reason, decision, directory, fd) as verify:
                    def verify_publication():
                        verify()
                        if host_verifier is not None:
                            host_verifier()
                        deadline = journal.autonomous_deadline(str(contract))
                        if deadline is not None and datetime.now(timezone.utc) >= deadline:
                            raise ValueError("Autonomous deadline reached before preflight recovery publication")
                    with host_gate() if host_gate is not None else nullcontext():
                        journal.publish(marker, decision, policy_contract=str(contract), before_link=verify_publication)
                        # Detect changed lock identities while the descriptors remain held.
                        verify_publication()
                return {"status": "recorded", "recovery_path": str(marker), "recovery": number, "limit": limit}
            if rejoin_only:
                raise ValueError("No recorded preflight recovery is available to resume")
            raise ValueError("Preflight recovery budget exhausted")
        finally:
            os.close(fd)


def check_attempt(contract, value, repo, state_hash, *, kind, retry_budget=None):
    """Select a retry only after a retired launch or a verified correction."""
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    base = ("auto-pre-review-" if kind == "pre-review" else "auto-gates-") + state_hash
    retry = preintent_retry if kind == "pre-review" else gate_preintent_retry
    retired = 0
    def selected(attempt):
        if retry_budget is not None:
            retry_budget.update(technical_retries_used=retired, technical_retries_limit=limit)
        return attempt
    for attempt in range(limit + recovery_limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        marker, *_ = retry.paths(contract, identifier)
        runtime.guard(contract, [marker])
        flag = "--empirical-only" if kind == "pre-review" else "--independent-static"
        group = "pre_review_checks" if kind == "pre-review" else "required_gates"
        if (review.phase.artifact_exists(marker) and any(item.get("kind") == "static" for item in value[group][repo])
                and historical_retirement(contract, identifier, flag)):
            return attempt
        if review.phase.artifact_exists(marker):
            retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal)
            if retired == limit:
                return selected(attempt)
            retired += 1
            continue
        recovered = (load("recovery_ledger").successful(contract, value, repo, state_hash, identifier,
                        workflow=workflow, journal=journal, runtime=runtime, live=True) if recovery_limit else None)
        if not recovered:
            for directory in (contract.parent / "telemetry", contract.parent / "operations"):
                runtime.guard(contract, [directory])
                if workflow.guarded_exists(directory, value):
                    for name in workflow.guarded_names(directory, value):
                        match = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                        if match and int(match.group(1)) > attempt:
                            raise ValueError("Check attempt history has a missing earlier boundary")
            return selected(attempt)
    raise ValueError("Check retry selection failed")


def check_retry_binding(contract, value, repo, state_hash, kind, identifier, attempt):
    base = ("auto-pre-review-" if kind == "pre-review" else "auto-gates-") + state_hash
    prior = [base if number == 0 else base + "-retry-" + str(number) for number in range(attempt)]
    binding = {"successful_phase": identifier, "retired_phases": prior}
    if (value.get("autonomy") or {}).get("recovery_retries", 0):
        ledger = load("recovery_ledger")
        recovered = {}
        for phase in prior:
            item = ledger.successful(contract, value, repo, state_hash, phase, workflow=workflow,
                                     journal=journal, runtime=runtime, live=True)
            if item:
                recovered[phase] = item["request_path"]
        if recovered:
            binding["recovery_requests"] = recovered
    return binding


def pre_review_attempt(contract, value, repo, state_hash, *, retry_budget=None):
    return check_attempt(contract, value, repo, state_hash, kind="pre-review", retry_budget=retry_budget)


def gate_attempt(contract, value, repo, state_hash, *, retry_budget=None):
    return check_attempt(contract, value, repo, state_hash, kind="gates", retry_budget=retry_budget)


def _advance(project, contract, value, repo, kind, *, matrix_refresh=None, retry_budget=None):
    events = workflow.history(contract.parent / repo, value)
    if not events:
        raise ValueError("Check step requires a current repository state")
    previous_path, previous = events[-1][1:]
    if kind == "preflight":
        require_initial_scope(value, previous)
    state_hash = workflow.guarded_sha(previous_path, value)
    scope_path = previous.get("scope_path")
    if not scope_path or not previous.get("source_manifest"):
        raise ValueError("Check step is missing scope or source manifest")
    try:
        attempt = (preflight_attempt(contract, value, repo, state_hash) if kind == "preflight" else
                   pre_review_attempt(contract, value, repo, state_hash, retry_budget=retry_budget) if kind == "pre-review" else
                   gate_attempt(contract, value, repo, state_hash, retry_budget=retry_budget))
    except BlockingIOError:
        return {"status": "running", "reason": "Check worker lock is busy"}
    identifier, group, statuses, out_dir, _ = parameters(contract, value, repo, previous, state_hash, kind, attempt)
    def refresh_retry_budget():
        if kind == "preflight":
            return None, None
        current = retry_budget if retry_budget is not None else {}
        current.clear()
        try:
            selected = check_attempt(contract, value, repo, state_hash, kind=kind, retry_budget=current)
            if selected == attempt and current.get("technical_retries_used") != value.get("autonomy", {}).get("technical_retries", 0):
                raise ValueError("Check retirement changed during observation")
            return selected, None
        except BlockingIOError:
            current.clear()
            return None, {"status": "running", "phase_id": identifier,
                          "reason": "Check worker lock is busy"}
        except (OSError, ValueError, TypeError, KeyError) as error:
            current.clear()
            return None, {"status": "uncertain", "phase_id": identifier,
                          "reason": "Retry budget requires reconciliation: " + str(error),
                          "reconciliation_required": True, "next_action": "inspect-evidence"}
    if kind in {"preflight", "pre-review", "gates"}:
        retirement = gate_preintent_retry if kind == "gates" else preintent_retry
        marker, *_ = retirement.paths(contract, identifier)
        runtime.guard(contract, [marker])
        if review.phase.artifact_exists(marker):
            flag = "--independent-static" if kind == "gates" else "--empirical-only"
            static = (any(item.get("kind") == "static" for item in value[group][repo]) or
                      (kind == "preflight" and any(item.get("repo") == repo and item.get("kind") == "static"
                       and workflow.contract_rules.is_autonomous_prerequisite(item)
                       for item in value.get("prerequisites", []))))
            if static and historical_retirement(contract, identifier, flag):
                if retry_budget is not None:
                    retry_budget.clear()
                return {"status": "blocked", "phase_id": identifier,
                        "reason": "Historical static check retry requires reconciliation"}
            selected, error = refresh_retry_budget()
            if error is not None:
                return error
            if (selected is not None and selected > attempt) or (kind == "preflight" and
                    attempt < value.get("autonomy", {}).get("technical_retries", 0)):
                return {"status": "running", "phase_id": identifier}
            return {"status": "blocked", "phase_id": identifier,
                    "reason": {"preflight": "Preflight", "pre-review": "Pre-review", "gates": "Gate"}[kind] + " technical retries exhausted",
                    "technical_retries_used": min(attempt, value.get("autonomy", {}).get("technical_retries", 0)),
                    "technical_retries_limit": value.get("autonomy", {}).get("technical_retries", 0),
                    **({"preflight_recovery_retries_used": max(0, attempt - value.get("autonomy", {}).get("technical_retries", 0)),
                        "preflight_recovery_retries_limit": value.get("autonomy", {}).get("preflight_recovery_retries", 0)}
                       if kind == "preflight" else {})}
    if previous.get("status") not in statuses:
        raise ValueError("Check step requires a matching current lifecycle state")
    delivery = deliverable_snapshot(project, contract, value, repo, previous, state_hash, create=True) if kind == "pre-review" else None
    _, _, _, _, argv = parameters(contract, value, repo, previous, state_hash, kind, attempt, delivery)
    operations = contract.parent / "operations"
    declaration = operations / (identifier + "-gate-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [out_dir, declaration, end_path, Path(scope_path), Path(previous["source_manifest"])])
    capture_scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, previous["source_manifest"], capture_scope, previous.get("excludes", []))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [Path(item["path"]) for item in locks])
    runtime.guard(contract, [Path(sys.executable), Path(value["repo_paths"][repo]), Path("/tmp"),
                             *(operations / (identifier + suffix) for suffix in
                               (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                                "-stdout", "-stderr", "-worker-stderr"))])
    task = {"schema_version": 1, "id": identifier, "contract_path": str(contract),
            "contract_sha256": workflow.guarded_sha(contract, value), "state_path": str(previous_path),
            "state_sha256": state_hash, "cwd": str(project), "argv": argv, "locks": locks}
    old = historical_static_status(contract, declaration, task,
                                   "--independent-static" if kind == "gates" else "--empirical-only")
    if old is not None:
        if retry_budget is not None:
            retry_budget.clear()
        return old
    review.review.publish_once(declaration, task)
    observation = (inspect_preflight_worker(contract, value, operations, identifier) if kind == "preflight"
                   else journal.inspect_current(operations, identifier))
    if observation.get("binding_status") == "unverified":
        return {"status": ("blocked" if observation["status"] == "uncertain" else observation["status"]), "phase_id": identifier,
                "reason": observation["binding_reason"], "observation": observation}
    if observation["status"] == "absent":
        diagnostic = operations / (identifier + "-worker-stderr")
        runtime.guard(contract, [diagnostic])
        if review.phase.artifact_exists(diagnostic):
            with journal.open_regular(diagnostic) as handle:
                error = handle.read().decode("utf-8", errors="replace")
            if error:
                if kind in {"preflight", "pre-review", "gates"}:
                    recorded = retirement.record(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal)
                    if not recorded:
                        if retry_budget is not None:
                            retry_budget.clear()
                        return {"status": "running", "phase_id": identifier,
                                "reason": "Observing the check worker before retirement"}
                    # The previous selection predates the new retirement.
                    # Re-read its validated history before reporting a budget.
                    _, error = refresh_retry_budget()
                    if error is not None:
                        return error
                    return {"status": "running", "phase_id": identifier}
                return {"status": "blocked", "phase_id": identifier, "reason": "Gate worker failed before intent",
                        "diagnostic_path": str(diagnostic), "diagnostic": error}
        if kind in {"pre-review", "preflight"}:
            review.phase.helper(project, contract, identifier, "phase-start", {"phase": kind, "repo": repo})
        try:
            worker = journal.start_worker(operations, identifier, argv, project, locks=locks, policy_contract=str(contract))
        except ValueError:
            if kind in {"preflight", "pre-review", "gates"} and review.phase.artifact_exists(marker):
                _, error = refresh_retry_budget()
                if error is not None:
                    return error
                return {"status": "running", "phase_id": identifier}
            raise
        if worker is not None:
            threading.Thread(target=worker.wait, daemon=True).start()
        return {"status": "running", "phase_id": identifier, "worker_pid": worker.pid if worker else None}
    if observation["status"] == "running":
        return {"status": "running", "phase_id": identifier}
    intent = observation.get("intent", {})
    if (intent.get("argv") != argv or intent.get("cwd") != str(project) or intent.get("stdin_sha256") is not None
            or intent.get("locks") != locks or intent.get("policy_contract") != str(contract)):
        raise ValueError("Gate operation differs from its declared task")
    if observation["status"] == "uncertain" and observation.get("process", {}).get("status") != "exited":
        return {"status": "uncertain", "phase_id": identifier}
    if observation["status"] == "uncertain":
        process = observation["process"]
        for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256")):
            expected = process.get(key)
            if not isinstance(expected, str) or journal.file_sha256(operations / (identifier + suffix)) != expected:
                raise ValueError("Gate operation output changed after process-group exit")
    if kind == "pre-review":
        return finish_pre_review(project, contract, value, repo, previous, events, identifier, out_dir, observation,
                                 matrix_refresh=matrix_refresh)
    if kind == "preflight":
        handoffs = any(entry["consumer"] == repo for entry in value.get("repo_handoffs", []))
        descriptors = journal.acquire_repository_locks(locks) if handoffs else []
        try:
            if handoffs:
                workflow.repo_handoffs.observe_producers(value, repo, workflow=workflow)
                workflow.fresh(value, repo, previous["source_manifest"], capture_scope, previous.get("excludes", []))
            result = finish_preflight(project, contract, value, repo, previous, events, identifier, out_dir, observation)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
        technical_limit = value.get("autonomy", {}).get("technical_retries", 0)
        limit = preflight_limit(contract, value, repo, previous_path, state_hash)
        if result.get("status") == "blocked" and result.get("phase_status") == "failed" and attempt < limit:
            next_attempt = preflight_attempt(contract, value, repo, state_hash)
            if next_attempt > attempt:
                return {"status": "running", "phase_id": identifier, "reason": "Retrying failed preflight probe",
                        "technical_retries_used": min(next_attempt, technical_limit),
                        "technical_retries_limit": technical_limit,
                        "preflight_recovery_retries_used": max(0, next_attempt - technical_limit),
                        "preflight_recovery_retries_limit": value.get("autonomy", {}).get("preflight_recovery_retries", 0)}
        return {**result, "technical_retries_used": min(attempt, technical_limit), "technical_retries_limit": technical_limit,
                "preflight_recovery_retries_used": max(0, attempt - technical_limit),
                "preflight_recovery_retries_limit": value.get("autonomy", {}).get("preflight_recovery_retries", 0)}
    if not review.phase.artifact_exists(end_path):
        return {"status": "blocked", "phase_id": identifier, "reason": "Gate operation ended without a phase result",
                "observation": observation}
    end, _ = journal.read(end_path)
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    runtime.guard(contract, [start_path])
    start, start_hash = journal.read(start_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "gates"}
    if (not isinstance(start, dict) or not isinstance(end, dict) or start.get("event") != "phase-start"
            or end.get("event") != "phase-end" or end.get("start_sha256") != start_hash
            or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
            or workflow.timestamp(start["at"]) < workflow.timestamp(previous["at"])
            or workflow.timestamp(end["at"]) < workflow.timestamp(start["at"])):
        raise ValueError("Gate phase boundaries do not bind the reviewed state")
    if end.get("status") != "passed":
        evidence = {}
        for check in value["required_gates"][repo]:
            path = workflow.check_paths.artifact(out_dir, check["id"], "-record.json")
            runtime.guard(contract, [path])
            if review.phase.artifact_exists(path):
                evidence[check["id"]] = str(path)
        return {"status": "blocked", "phase_id": identifier, "phase_status": end.get("status"),
                "gate_results": end.get("gate_results"), "evidence_paths": evidence, "observation": observation}
    if observation["status"] == "finished" and observation["result"].get("exit_code") != 0:
        return {"status": "blocked", "phase_id": identifier, "phase_status": "passed",
                "reason": "Gate runner did not exit successfully", "observation": observation}
    static_phase = "auto-static-gates-" + state_hash
    evidence = [str(contract.parent / "static-checks" / repo / static_phase / (workflow.state.digest(check["id"]) + "-evidence.json"))
                if check.get("kind") == "static" and value.get("autonomy") is not None
                else str(workflow.check_paths.artifact(out_dir, check["id"], "-record.json"))
                for check in value["required_gates"][repo]]
    runtime.guard(contract, [*map(Path, evidence)])
    request_path = out_dir / "transition-request.json"
    request = {"status": "gates-passed", "source_manifest": previous["source_manifest"],
               "gate_evidence_paths": evidence}
    base = "auto-gates-" + state_hash
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    if match:
        request["gate_retry"] = check_retry_binding(contract, value, repo, state_hash, "gates",
                                                    identifier, int(match.group(1)))
    runtime.guard(contract, [request_path])
    review.review.publish_once(request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    return {"status": "gates-passed", "phase_id": identifier, "state_path": str(out), "evidence_paths": evidence}

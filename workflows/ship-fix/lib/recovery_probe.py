"""Validate the contract's explicit observation of a recoverable dependency."""

import importlib.util
import fcntl
import json
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import stat
import sys
import threading
import uuid

def validate(value):
    if not isinstance(value, dict) or set(value) != {"argv", "unavailable_exit_code"}:
        raise ValueError("Recovery probe needs argv and unavailable_exit_code")
    argv = value["argv"]
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(item, str) or not item or "\0" in item for item in argv)):
        raise ValueError("Recovery probe argv must contain nonempty strings")
    code = value["unavailable_exit_code"]
    if type(code) is not int or not 1 <= code <= 255:
        raise ValueError("Recovery probe unavailable_exit_code must be nonzero")
    return value


def identifier(state_sha256, phase_id, check_id, boundary, reason):
    """Name one observation by its failed operation and correction request."""
    import hashlib
    import json

    if (not isinstance(state_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", state_sha256)
            or not isinstance(phase_id, str) or not phase_id
            or not isinstance(check_id, str) or not check_id
            or boundary not in {"before", "after"} or not isinstance(reason, str)
            or (boundary == "before" and reason) or (boundary == "after" and not reason.strip())
            or len(reason) > 4000):
        raise ValueError("Invalid recovery probe identity")
    payload = json.dumps([state_sha256, phase_id, check_id, boundary, reason], ensure_ascii=True,
                         separators=(",", ":")).encode()
    return "recovery-probe-" + hashlib.sha256(payload).hexdigest()


def gates_module():
    spec = importlib.util.spec_from_file_location("ship_recovery_probe_gates", Path(__file__).with_name("autonomous_gates.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure_history_lock(contract, *, workflow, journal, runtime):
    """Prepare the recovery serialization lock while recording an observation."""
    operations = Path(contract).parent / "operations"
    lock = operations / "same-run-recovery.lock"
    anchor = operations / "same-run-recovery.lock-anchor"
    try:
        runtime.guard(contract, [operations, lock, anchor])
    except (OSError, ValueError) as error:
        raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required: " + str(error)) from error
    with workflow.state.open_directory(operations) as directory:
        try:
            fd = os.open(lock.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            # Never recreate a lock after an observation or reservation: a
            # process may still hold the old, unlinked inode.
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries]
            previous = False
            for name in names:
                if (name == anchor.name or name.startswith("same-run-recovery-")
                        or (name.startswith("recovery-probe-") and name.endswith("-recovery-probe-task.json"))):
                    try:
                        runtime.guard(contract, [operations / name])
                    except (OSError, ValueError) as error:
                        raise ValueError("Recovery serialization lock history cannot be verified; reconciliation is required: "
                                         + str(error)) from error
                    previous = True
                    break
            if previous:
                try:
                    fd = os.open(lock.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError as error:
                    raise ValueError("Recovery serialization lock is missing; reconciliation is required") from error
                except OSError as error:
                    raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
            else:
                temporary = ".same-run-recovery-init-" + uuid.uuid4().hex
                try:
                    runtime.guard(contract, [operations / temporary])
                except (OSError, ValueError) as error:
                    raise ValueError("Recovery serialization lock cannot be initialized; reconciliation is required: " + str(error)) from error
                fd = None
                try:
                    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 0o600, dir_fd=directory)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    try:
                        os.link(temporary, lock.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                    except FileExistsError:
                        os.close(fd)
                        fd = None
                        fd = os.open(lock.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    else:
                        os.link(temporary, anchor.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except OSError as error:
                    if fd is not None:
                        os.close(fd)
                        fd = None
                    raise ValueError("Recovery serialization lock cannot be initialized; reconciliation is required") from error
                finally:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        if fd is not None:
                            os.close(fd)
                            fd = None
                        raise ValueError("Recovery serialization lock initialization cleanup failed; reconciliation is required") from error
        except OSError as error:
            raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
        try:
            try:
                os.stat(anchor.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                # The initializer locks the inode before exposing its name.
                # A free unanchored lock instead needs reconciliation.
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return "initializing"
                try:
                    os.stat(anchor.name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                verify_history_lock(directory, fd)
                return True
            verify_history_lock(directory, fd)
            return True
        finally:
            os.close(fd)


def verify_history_lock(directory, fd):
    """Bind both lock names to the inode created for this recovery history."""
    descriptor = os.fstat(fd)
    try:
        named = os.stat("same-run-recovery.lock", dir_fd=directory, follow_symlinks=False)
        anchor = os.stat("same-run-recovery.lock-anchor", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError("Recovery serialization lock changed; reconciliation is required") from error
    if (not stat.S_ISREG(descriptor.st_mode) or descriptor.st_uid != os.getuid()
            or stat.S_IMODE(descriptor.st_mode) & 0o077 or not os.path.samestat(descriptor, named)
            or not os.path.samestat(descriptor, anchor)):
        raise ValueError("Recovery serialization lock changed; reconciliation is required")


def scenario_adapter(*, contract, value, workflow, runtime):
    source = Path(__file__).with_name("scenario_recovery_probe.py")
    runtime.guard(contract, [source])
    workflow.guard_path(source, value)
    spec = importlib.util.spec_from_file_location("ship_recovery_scenario_adapter", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def author_adapter(*, contract=None, runtime=None):
    source = Path(__file__).with_name("author_recovery_probe.py")
    if runtime is not None:
        runtime.guard(contract, [source])
    spec = importlib.util.spec_from_file_location("ship_recovery_author_adapter", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def host_adapter(phase_id, *, contract=None, runtime=None):
    if phase_id.startswith("auto-implement-"):
        return author_adapter(contract=contract, runtime=runtime)
    if phase_id.startswith("auto-review-"):
        source = Path(__file__).with_name("reviewer_recovery_probe.py")
        if runtime is not None:
            runtime.guard(contract, [source])
        spec = importlib.util.spec_from_file_location("ship_recovery_reviewer_adapter", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return None


def authorize_host_launch(contract, value, task, *, workflow, journal, runtime):
    """Bind execution to the current interpreter or the reserved before-observation."""
    if task["boundary"] == "before":
        if task["argv"][0] != sys.executable:
            raise ValueError("Unstarted host probe interpreter differs from the current interpreter")
        return
    before_id = identifier(task["state_sha256"], task["phase_id"], task["check_id"], "before", "")
    source = Path(__file__).with_name("recovery_ledger.py")
    runtime.guard(contract, [source, Path(__file__)])
    spec = importlib.util.spec_from_file_location("ship_recovery_before_ledger", source)
    ledger = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ledger)
    entries = ledger.history(contract, value, workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
    matching = [entry for entry in entries if entry[0]["blocker"] == before_id and entry[0]["reason"] == task["reason"]]
    if len(matching) != 1 or matching[0][3] is not None:
        raise ValueError("Host after-probe has no pending recovery request")
    before = matching[0][5]
    fields = ("contract_path", "contract_sha256", "repo", "state_path", "state_sha256", "phase_id", "check_id",
              "failure_path", "argv", "cwd", "locks")
    if any(task.get(key) != before.get(key) for key in fields):
        raise ValueError("Host probe interpreter differs from its sealed before observation")
    requested = journal.parse_deadline(matching[0][0]["created_at"])
    created = journal.parse_deadline(task.get("created_at"))
    if requested is None or created is None or created < requested:
        raise ValueError("Host after-probe predates its recovery request")


def preflight(contract_path, operation_id, argv, cwd, stdin, locks, deadline, *, context=None, execution=False):
    """Recheck a declared probe and its failed check while repository locks are held."""
    if context is None:
        gates = gates_module()
        workflow, journal, runtime = gates.workflow, gates.journal, gates.runtime
        inherited_value = None
    else:
        workflow, journal, runtime, inherited_value = context
    contract = Path(contract_path)
    task_path = contract.parent / "operations" / (operation_id + "-recovery-probe-task.json")
    runtime.guard(contract, [task_path, Path(cwd), *(Path(item["path"]) for item in locks)])
    if inherited_value is not None:
        workflow.guard_path(task_path, inherited_value)
    task, _ = journal.read(task_path)
    fields = {"schema_version", "id", "contract_path", "contract_sha256", "repo", "state_path", "state_sha256",
              "phase_id", "check_id", "boundary", "reason", "failure_path", "argv", "cwd", "locks",
              "created_at", "deadline"}
    if (not isinstance(task, dict) or set(task) != fields or task.get("schema_version") != 1
            or task.get("id") != operation_id or task.get("contract_path") != str(contract)
            or task.get("argv") != argv or task.get("cwd") != cwd or task.get("locks") != locks
            or task.get("deadline") != deadline or stdin is not None):
        raise ValueError("Recovery probe task differs from the locked operation")
    created = journal.parse_deadline(task["created_at"])
    expires = journal.parse_deadline(deadline)
    if (created is None or expires is None or created > datetime.now(timezone.utc)
            or not created < expires):
        raise ValueError("Recovery probe has an invalid observation deadline")
    original_deadline = journal.autonomous_deadline(str(contract))
    if (original_deadline is not None and expires > original_deadline
            or original_deadline is None and expires > created + timedelta(seconds=10)):
        raise ValueError("Recovery probe exceeds the original autonomous deadline")
    value = workflow.contract(str(contract)) if inherited_value is None else inherited_value
    if (workflow.guarded_sha(contract, value) != task["contract_sha256"]
            or (value.get("autonomy") or {}).get("recovery_retries", 0) <= 0 or task["repo"] not in value["repos"]):
        raise ValueError("Recovery probe has no current authorized contract")
    repo = task["repo"]
    state_path = Path(task["state_path"])
    if not state_path.is_absolute() or state_path.parent != contract.parent / repo:
        raise ValueError("Recovery probe state is outside its repository history")
    events = workflow.history(state_path.parent, value)
    if not events or events[-1][1] != state_path or workflow.guarded_sha(state_path, value) != task["state_sha256"]:
        raise ValueError("Recovery probe state changed before execution")
    state_hash, phase_id = task["state_sha256"], task["phase_id"]
    if not isinstance(state_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", state_hash) or not isinstance(phase_id, str):
        raise ValueError("Recovery probe has an invalid failed operation")
    if operation_id != identifier(state_hash, phase_id, task["check_id"], task["boundary"], task["reason"]):
        raise ValueError("Recovery probe does not bind its failed operation")
    adapter = host_adapter(phase_id, contract=contract, runtime=runtime)
    if adapter is not None:
        if execution:
            authorize_host_launch(contract, value, task, workflow=workflow, journal=journal, runtime=runtime)
        return adapter.preflight(contract, value, task, workflow=workflow, journal=journal, runtime=runtime)
    if phase_id.startswith("auto-scenario-"):
        scenario = scenario_adapter(contract=contract, value=value, workflow=workflow, runtime=runtime)
        declared, _, _, _ = scenario.declaration(contract, value, repo, state_path, phase_id,
                            task["check_id"], workflow=workflow, journal=journal, runtime=runtime)
        if validate(declared)["argv"] != argv or cwd != value["repo_paths"][repo]:
            raise ValueError("Recovery probe differs from its declared scenario")
        return scenario.preflight(contract, value, task, workflow=workflow, journal=journal, runtime=runtime)
    match = re.fullmatch(r"auto-(pre-review|gates)-" + re.escape(state_hash) + r"(?:-retry-[1-9][0-9]*)?", phase_id)
    if match is None:
        raise ValueError("Recovery probe does not bind its failed operation")
    kind = match.group(1)
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    check = next((item for item in value[group][repo] if item.get("id") == task["check_id"]), None)
    if not isinstance(check, dict) or check.get("kind") != "empirical":
        raise ValueError("Recovery probe does not name an empirical check")
    declared = validate(check.get("recovery_probe"))
    expected_failure = workflow.check_paths.artifact(contract.parent / kind / repo / phase_id,
                                                     task["check_id"], "-record.json")
    if (argv != declared["argv"] or task["failure_path"] != str(expected_failure)
            or cwd != value["repo_paths"][repo]):
        raise ValueError("Recovery probe differs from its declared check")
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    if locks != expected_locks:
        raise ValueError("Recovery probe repository locks changed")
    workflow.validate_history(str(contract), repo)
    previous = events[-1][2]
    telemetry = contract.parent / "telemetry"
    start_path, end_path = (telemetry / (phase_id + suffix) for suffix in ("-start.json", "-end.json"))
    operations = contract.parent / "operations"
    runtime.guard(contract, [start_path, end_path, expected_failure, operations,
                            *(operations / (phase_id + suffix) for suffix in
                              (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                               "-stdout", "-stderr"))])
    start, start_sha = journal.read(start_path)
    end, _ = journal.read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": phase_id, "phase": kind}
    if (not isinstance(start, dict) or not isinstance(end, dict)
            or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("start_sha256") != start_sha or end.get("status") != "failed"):
        raise ValueError("Recovery probe requires a recorded failed phase")
    if not (workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"])):
        raise ValueError("Recovery probe phase does not follow its predecessor")
    observed = journal.inspect_current(operations, phase_id)
    gate_task_path = operations / (phase_id + "-gate-task.json")
    runtime.guard(contract, [gate_task_path])
    gate_task, _ = journal.read(gate_task_path)
    if not isinstance(gate_task, dict) or not isinstance(gate_task.get("cwd"), str):
        raise ValueError("Recovery probe has no declared failed operation")
    project = Path(gate_task["cwd"])
    if not project.is_absolute():
        raise ValueError("Recovery probe failed operation has an invalid project")
    attempt_match = re.search(r"-retry-([1-9][0-9]*)$", phase_id)
    attempt = int(attempt_match.group(1)) if attempt_match else 0
    delivery = (gates.deliverable_snapshot(project, contract, value, repo, previous, state_hash, create=False)
                if kind == "pre-review" else None)
    expected_id, _, statuses, _, expected_argv = gates.parameters(contract, value, repo, previous,
                                                                      state_hash, kind, attempt, delivery)
    expected_task = {"schema_version": 1, "id": expected_id, "contract_path": str(contract),
                     "contract_sha256": task["contract_sha256"], "state_path": str(state_path),
                     "state_sha256": state_hash, "cwd": str(project), "argv": expected_argv, "locks": locks}
    if gate_task != expected_task or previous.get("status") not in statuses:
        raise ValueError("Recovery probe failed operation differs from its declared check")
    journal.require_same_request(observed.get("intent"), expected_argv, str(project), None, locks, str(contract))
    prior_paths = [gate_task_path, *(operations / (phase_id + suffix) for suffix in ("-intent.json", "-stdout", "-stderr"))]
    if observed.get("status") == "finished":
        if observed.get("result", {}).get("exit_code") != 1:
            raise ValueError("Recovery probe failed operation has no failure result")
        prior_paths.append(operations / (phase_id + "-result.json"))
    elif observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
        process = observed["process"]
        if process.get("deadline_expired") or any(
                not isinstance(process.get(key), str) or journal.file_sha256(operations / (phase_id + suffix)) != process[key]
                for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))):
            raise ValueError("Recovery probe failed operation output changed")
        prior_paths.extend(operations / (phase_id + suffix) for suffix in ("-process.json", "-process-end.json"))
    else:
        raise ValueError("Recovery probe requires a completed failed operation")
    proof_paths = workflow.gate_failure_proof(value, repo, str(expected_failure), previous)
    record = workflow.guarded_load(expected_failure, value)
    if task["check_id"] not in {claim.get("id") for claim in record.get("claims", []) if isinstance(claim, dict)}:
        raise ValueError("Recovery probe failure does not name its check")
    if kind == "pre-review":
        with journal.open_regular(operations / (phase_id + "-stdout")) as handle:
            summary = json.load(handle)
        repos = summary.get("repos") if isinstance(summary, dict) else None
        entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
        checks = entry.get("checks") if isinstance(entry, dict) else None
        item = checks.get(task["check_id"]) if isinstance(checks, dict) else None
        reference = item.get("evidence") if isinstance(item, dict) else None
        if (not isinstance(summary, dict) or summary.get("command") != "checks" or summary.get("status") != "failed"
                or summary.get("exit_code") != 1 or not isinstance(entry, dict) or entry.get("group") != group
                or not isinstance(checks, dict)
                or set(checks) != {item["id"] for item in value[group][repo]}
                or not isinstance(item, dict) or item.get("status") != "failed" or item.get("selected") is not True
                or type(item.get("exit_code")) is not int or item["exit_code"] == 0
                or record.get("exit_code") != item["exit_code"] or not isinstance(reference, dict)
                or reference.get("path") != str(expected_failure)
                or reference.get("sha256") != workflow.guarded_sha(expected_failure, value)):
            raise ValueError("Recovery probe does not bind the failed check output")
    else:
        checks = end.get("gate_results")
        item = checks.get(task["check_id"]) if isinstance(checks, dict) else None
        if (not isinstance(item, dict) or item.get("status") != "failed" or item.get("selected") is not True
                or type(item.get("exit_code")) is not int or item["exit_code"] == 0
                or record.get("exit_code") != item["exit_code"]):
            raise ValueError("Recovery probe does not bind the failed gate output")
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    return [start_path, end_path, *prior_paths, *map(Path, proof_paths)]


def observe(contract_path, repo, state_path, phase_id, check_id, boundary, reason="", *, host_gate=None):
    """Start or rejoin one declared observation and retain its authenticated result."""
    gates = gates_module()
    workflow, journal, runtime = gates.workflow, gates.journal, gates.runtime
    contract, state_path = Path(contract_path), Path(state_path)
    value = workflow.contract(str(contract))
    state_hash = workflow.guarded_sha(state_path, value)
    operation_id = identifier(state_hash, phase_id, check_id, boundary, reason)
    match = re.fullmatch(r"auto-(pre-review|gates)-" + state_hash + r"(?:-retry-[1-9][0-9]*)?", phase_id)
    if repo not in value["repos"]:
        raise ValueError("Recovery observation does not name a failed check")
    adapter = host_adapter(phase_id, contract=contract, runtime=runtime)
    if adapter is not None:
        operations = contract.parent / "operations"
        candidate = operations / (operation_id + "-recovery-probe-task.json")
        if boundary == "after" and not workflow.guarded_exists(candidate, value):
            before_id = identifier(state_hash, phase_id, check_id, "before", "")
            candidate = operations / (before_id + "-recovery-probe-task.json")
        runtime.guard(contract, [candidate])
        prior = workflow.guarded_load(candidate, value) if workflow.guarded_exists(candidate, value) else None
        declared, locks, failure, _ = adapter.declaration(contract, value, repo, state_path, phase_id,
                                        check_id, workflow=workflow, journal=journal, runtime=runtime, live=False,
                                        probe_argv=prior.get("argv") if isinstance(prior, dict) else None)
        declared = validate(declared)
    elif phase_id.startswith("auto-scenario-"):
        declared, locks, failure, _ = scenario_adapter(contract=contract, value=value, workflow=workflow, runtime=runtime).declaration(contract, value, repo, state_path, phase_id,
                                        check_id, workflow=workflow, journal=journal, runtime=runtime)
        declared = validate(declared)
    else:
        if match is None:
            raise ValueError("Recovery observation does not name a failed check")
        kind = match.group(1)
        group = "pre_review_checks" if kind == "pre-review" else "required_gates"
        check = next((item for item in value[group][repo] if item.get("id") == check_id), None)
        if not isinstance(check, dict) or check.get("kind") != "empirical":
            raise ValueError("Recovery observation needs a declared empirical check")
        declared = validate(check.get("recovery_probe"))
        locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
        failure = workflow.check_paths.artifact(contract.parent / kind / repo / phase_id, check_id, "-record.json")
    operations = contract.parent / "operations"
    task_path = operations / (operation_id + "-recovery-probe-task.json")
    observation_path = operations / (operation_id + "-observation.json")
    if boundary == "before":
        try:
            ready = ensure_history_lock(contract, workflow=workflow, journal=journal, runtime=runtime)
        except ValueError as error:
            if "Recovery serialization lock" not in str(error):
                raise
            return {"status": "uncertain", "operation": operation_id, "reason": str(error),
                    "possibly_live": True, "reconciliation_required": True}
        if ready == "initializing":
            return {"status": "uncertain", "operation": operation_id,
                    "reason": "Recovery serialization lock is being initialized"}
        if not ready:
            return {"status": "uncertain", "operation": operation_id,
                    "reason": "Recovery serialization lock anchor is not yet verifiable",
                    "possibly_live": True, "reconciliation_required": True}
    runtime.guard(contract, [operations, task_path, observation_path,
                            *(operations / (operation_id + suffix) for suffix in
                              (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                               "-stdout", "-stderr", "-worker-request.json", "-worker-stderr"))])
    common = {"schema_version": 1, "id": operation_id, "contract_path": str(contract),
              "contract_sha256": workflow.guarded_sha(contract, value), "repo": repo, "state_path": str(state_path),
              "state_sha256": state_hash, "phase_id": phase_id, "check_id": check_id, "boundary": boundary,
              "reason": reason, "failure_path": str(failure), "argv": declared["argv"],
              "cwd": value["repo_paths"][repo], "locks": locks}
    if not workflow.guarded_exists(task_path, value):
        created = datetime.now(timezone.utc)
        original_deadline = journal.autonomous_deadline(str(contract))
        # A scheduler-bound task remains launchable until the original run deadline.
        # The worker separately caps the actual probe execution at ten seconds.
        expires = original_deadline if original_deadline else created + timedelta(seconds=10)
        if expires <= created:
            return {"status": "blocked", "reason": "Autonomous deadline reached"}
        candidate_task = {**common, "created_at": created.isoformat(), "deadline": expires.isoformat()}
        if adapter is not None:
            authorize_host_launch(contract, value, candidate_task, workflow=workflow, journal=journal, runtime=runtime)
        try:
            with host_gate() if host_gate is not None else nullcontext():
                journal.publish(task_path, candidate_task, policy_contract=str(contract))
        except FileExistsError:
            pass
    task, _ = journal.read(task_path)
    if not isinstance(task, dict) or {key: task.get(key) for key in common} != common:
        raise ValueError("Recorded recovery observation differs from its request")
    if boundary == "after" and workflow.guarded_exists(observation_path, value):
        # A published after-observation already passed its locked preflight. Reuse
        # its sealed result to finish publication without rerunning that operation.
        observed = journal.inspect_current(operations, operation_id)
        if observed.get("binding_status") == "unverified":
            return {"status": observed["status"], "operation": operation_id,
                    "reason": observed.get("binding_reason", "Recovery probe binding requires reconciliation")}
        if observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
            return {"status": "blocked", "operation": operation_id,
                    "reason": "Recovery probe exited without a confirmed result"}
        if observed.get("status") == "uncertain":
            return {"status": "uncertain", "operation": operation_id,
                    "reason": "Recovery probe result is not confirmed"}
        if observed.get("status") == "absent":
            return {"status": "blocked", "operation": operation_id,
                    "reason": "Recorded recovery observation has no operation"}
        record = workflow.guarded_load(observation_path, value)
        status = record.get("status") if isinstance(record, dict) else None
        if status not in {"available", "unavailable", "unverified"}:
            raise ValueError("Invalid recorded recovery observation")
        source = Path(__file__).with_name("recovery_ledger.py")
        runtime.guard(contract, [source, Path(__file__)])
        spec = importlib.util.spec_from_file_location("ship_recovery_observation_ledger", source)
        ledger = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ledger)
        _, _, path, digest = ledger.observation(contract, value, operation_id, status,
                                                 workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
        return {"status": status, "operation": operation_id, "path": str(path), "sha256": digest}
    observed = journal.inspect_current(operations, operation_id)
    if observed.get("binding_status") == "unverified":
        return {"status": observed["status"], "operation": operation_id,
                "reason": observed.get("binding_reason", "Recovery probe binding requires reconciliation")}
    if observed["status"] == "absent":
        launch = operations / (operation_id + "-worker-request.json")
        runtime.guard(contract, [launch])
        if workflow.guarded_exists(launch, value):
            return {"status": "blocked", "operation": operation_id,
                    "reason": "Recovery probe launch lacks a confirmed operation"}
        if adapter is not None:
            authorize_host_launch(contract, value, task, workflow=workflow, journal=journal, runtime=runtime)
        if journal.parse_deadline(task["deadline"]) <= datetime.now(timezone.utc):
            return {"status": "blocked", "operation": operation_id,
                    "reason": "Recovery probe deadline expired before launch"}
        with host_gate() if host_gate is not None else nullcontext():
            worker = journal.start_worker(operations, operation_id, task["argv"], task["cwd"], locks=locks,
                                          policy_contract=str(contract), deadline=task["deadline"])
        if worker is not None:
            threading.Thread(target=worker.wait, daemon=True).start()
        return {"status": "running", "operation": operation_id}
    if observed["status"] == "uncertain" and observed.get("process", {}).get("status") == "exited":
        return {"status": "blocked", "operation": operation_id,
                "reason": "Recovery probe exited without a confirmed result"}
    if observed["status"] in {"running", "uncertain"}:
        return {"status": observed["status"], "operation": operation_id}
    intent, result = observed["intent"], observed["result"]
    journal.require_same_request(intent, task["argv"], task["cwd"], None, locks, str(contract), task["deadline"])
    exit_code = result.get("exit_code")
    if result.get("error") is not None or result.get("deadline_expired") or type(exit_code) is not int:
        classification = "unverified"
    elif exit_code == 0:
        classification = "available"
    elif exit_code == declared["unavailable_exit_code"]:
        classification = "unavailable"
    else:
        classification = "unverified"
    original_deadline = journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        wait_until = datetime.now(timezone.utc) + timedelta(seconds=1)
        if original_deadline is not None:
            wait_until = min(wait_until, original_deadline)
        try:
            descriptors = journal.acquire_repository_locks(locks, deadline=wait_until.isoformat())
        except TimeoutError:
            if original_deadline is not None and datetime.now(timezone.utc) >= original_deadline:
                return {"status": "blocked", "operation": operation_id, "reason": "Autonomous deadline reached"}
            return {"status": "running", "operation": operation_id, "reason": "Waiting for repository locks to collect observation"}
        for descriptor in descriptors:
            stack.callback(os.close, descriptor)
        proof_paths = preflight(str(contract), operation_id, task["argv"], task["cwd"], None, locks, task["deadline"])
        paths = [contract, state_path, failure, task_path, *proof_paths,
                 *(operations / (operation_id + suffix) for suffix in ("-intent.json", "-result.json", "-stdout", "-stderr"))]
        record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "operation": operation_id,
                  "phase_id": phase_id, "check_id": check_id, "boundary": boundary, "reason": reason,
                  "status": classification, "exit_code": exit_code,
                  "artifact_hashes": {str(path): workflow.guarded_sha(path, value) for path in paths}}
        try:
            with host_gate() if host_gate is not None else nullcontext():
                journal.publish(observation_path, record, policy_contract=str(contract))
        except FileExistsError:
            if workflow.guarded_load(observation_path, value) != record:
                raise ValueError("Recorded recovery observation changed")
    return {"status": classification, "operation": operation_id, "path": str(observation_path),
            "sha256": workflow.guarded_sha(observation_path, value)}

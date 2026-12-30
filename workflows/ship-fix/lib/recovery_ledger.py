"""Serialize and audit bounded same-run dependency recovery requests."""

import fcntl
import importlib.util
import os
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import stat


def load(name):
    spec = importlib.util.spec_from_file_location("ship_recovery_ledger_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = globals().get("_injected_probe") or load("recovery_probe")


class UnconfirmedFailedCheck(ValueError):
    """The failed repository operation has no verified terminal result."""


def paths(contract, number):
    root = Path(contract).parent / "operations"
    return (root / ("same-run-recovery-" + str(number) + "-request.json"),
            root / ("same-run-recovery-" + str(number) + "-result.json"))


def verify_serialization_lock(directory, fd, name):
    """Reject a lock that was unlinked or replaced while a request waited."""
    probe.verify_history_lock(directory, fd)
    descriptor = os.fstat(fd)
    try:
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError("Recovery serialization lock changed") from error
    if not stat.S_ISREG(descriptor.st_mode) or not os.path.samestat(descriptor, named):
        raise ValueError("Recovery serialization lock changed")


def observation(contract, value, identifier, expected_status, *, workflow, journal, runtime, verify_binding=False):
    """Verify sealed observation artifacts without assuming the source is still current."""
    if not isinstance(identifier, str) or not re.fullmatch(r"recovery-probe-[0-9a-f]{64}", identifier):
        raise ValueError("Invalid recovery observation identifier")
    operations = Path(contract).parent / "operations"
    task_path = operations / (identifier + "-recovery-probe-task.json")
    record_path = operations / (identifier + "-observation.json")
    runtime.guard(contract, [task_path, record_path])
    for path in (task_path, record_path):
        workflow.guard_path(path, value)
    task, _ = journal.read(task_path)
    record, digest = journal.read(record_path)
    if (not isinstance(task, dict) or not isinstance(record, dict) or record.get("schema_version") != 1
            or task.get("id") != identifier or record.get("operation") != identifier
            or task.get("contract_path") != str(contract) or record.get("run_id") != value["run_id"]
            or record.get("status") != expected_status
            or any(record.get(key) != task.get(key) for key in ("repo", "phase_id", "check_id", "boundary", "reason"))
            or identifier != probe.identifier(task.get("state_sha256"), task.get("phase_id"), task.get("check_id"),
                                               task.get("boundary"), task.get("reason"))):
        raise ValueError("Recovery observation does not match its task")
    hashes = record.get("artifact_hashes")
    required = {str(contract), task.get("state_path"), task.get("failure_path"), str(task_path),
                *(str(operations / (identifier + suffix)) for suffix in
                  ("-intent.json", "-result.json", "-stdout", "-stderr"))}
    if not isinstance(hashes, dict) or not required <= hashes.keys():
        raise ValueError("Recovery observation is missing artifact seals")
    for path, digest_value in hashes.items():
        if not isinstance(path, str) or not Path(path).is_absolute() or not isinstance(digest_value, str):
            raise ValueError("Invalid recovery observation artifact seal")
        runtime.guard(contract, [Path(path)])
        if workflow.guarded_sha(path, value) != digest_value:
            raise ValueError("Recovery observation artifact changed")
    repo, phase = task.get("repo"), task.get("phase_id")
    if repo not in value.get("repos", []) or not isinstance(phase, str):
        raise ValueError("Recovery observation names an unknown repository or phase")
    kind = "pre_review_checks" if phase.startswith("auto-pre-review-") else "required_gates" if phase.startswith("auto-gates-") else None
    declaration = next((item for item in value.get(kind, {}).get(repo, [])
                        if item.get("id") == task.get("check_id")), None) if kind else None
    host_module = ("author_recovery_probe.py" if phase.startswith("auto-implement-") else
                   "reviewer_recovery_probe.py" if phase.startswith("auto-review-") else None)
    if host_module:
        workflow.guard_path(Path(__file__).with_name(host_module), value)
    adapter = probe.host_adapter(phase, contract=contract, runtime=runtime)
    if adapter is not None:
        declared, _, _, _ = adapter.declaration(Path(contract), value, repo, Path(task["state_path"]),
                            phase, task.get("check_id"), workflow=workflow, journal=journal, runtime=runtime, live=False,
                            probe_argv=task.get("argv"))
    elif phase.startswith("auto-scenario-"):
        declared, _, _, _ = probe.scenario_adapter(contract=contract, value=value, workflow=workflow, runtime=runtime).declaration(Path(contract), value, repo, Path(task["state_path"]),
                            phase, task.get("check_id"), workflow=workflow, journal=journal, runtime=runtime)
    elif isinstance(declaration, dict) and declaration.get("kind") == "empirical":
        declared = declaration.get("recovery_probe")
    else:
        declared = None
    if declared is None or task.get("contract_sha256") != workflow.guarded_sha(contract, value):
        raise ValueError("Recovery observation does not name a declared check")
    declared = probe.validate(declared)
    for suffix in (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"):
        workflow.guard_path(operations / (identifier + suffix), value)
    observed = (journal.inspect_current(operations, identifier) if verify_binding else journal.inspect(operations, identifier))
    if observed.get("binding_status") == "unverified":
        raise ValueError("Recovery observation requires controller binding reconciliation")
    if observed.get("status") == "running":
        # A published observation already seals these exact completed-operation files.
        intent_path, result_path, stdout, stderr = (operations / (identifier + suffix) for suffix in
                                                    ("-intent.json", "-result.json", "-stdout", "-stderr"))
        runtime.guard(contract, [operations, intent_path, result_path, stdout, stderr])
        intent, intent_sha = journal.read(intent_path)
        result, result_sha = journal.read(result_path)
        if (verify_binding and runtime.state.controller_binding.current() is None and isinstance(intent, dict)
                and ("worker_binding_sha256" in intent or intent.get("binding_handoff_required") is True)):
            raise ValueError("Recovery observation requires controller binding reconciliation")
        binding = runtime.state.controller_binding.current() if verify_binding else None
        if (binding is not None and (not isinstance(intent, dict)
                or intent.get("worker_binding_sha256") != journal.worker_binding_record_hash(
                    journal.worker_binding_record(identifier, binding)))):
            raise ValueError("Recovery observation requires controller binding reconciliation")
        if (not isinstance(intent, dict) or not isinstance(result, dict) or result.get("schema_version") != 1
                or result.get("id") != identifier or result.get("intent_sha256") != intent_sha
                or intent_sha != hashes[str(intent_path)] or result_sha != hashes[str(result_path)]
                or any(workflow.guarded_sha(path, value) != hashes[str(path)] or result.get(key) != hashes[str(path)]
                       for path, key in ((stdout, "stdout_sha256"), (stderr, "stderr_sha256")))):
            raise ValueError("Recovery operation evidence changed during inspection")
        observed = {"status": "finished", "intent": intent, "result": result}
    if observed.get("status") != "finished":
        raise ValueError("Recovery observation operation is not confirmed complete")
    journal.require_same_request(observed.get("intent"), declared["argv"], task.get("cwd"), None,
                                 task.get("locks"), str(contract), task.get("deadline"))
    result = observed["result"]
    code = result.get("exit_code")
    actual = ("unverified" if result.get("error") is not None or result.get("deadline_expired") or type(code) is not int
              else "available" if code == 0 else "unavailable" if code == declared["unavailable_exit_code"]
              else "unverified")
    if (task.get("argv") != declared["argv"] or task.get("cwd") != value["repo_paths"][repo]
            or record.get("exit_code") != code or actual != expected_status):
        raise ValueError("Recovery observation does not match the operation result")
    return task, record, record_path, digest


def history(contract, value, *, workflow, journal, runtime, verify_binding=False):
    operations = Path(contract).parent / "operations"
    runtime.guard(contract, [operations])
    names = workflow.guarded_names(operations, value) if workflow.guarded_exists(operations, value) else []
    numbers = sorted(int(match.group(1)) for name in names
                     if (match := re.fullmatch(r"same-run-recovery-([1-9][0-9]*)-request\.json", name)))
    results = {int(match.group(1)) for name in names
               if (match := re.fullmatch(r"same-run-recovery-([1-9][0-9]*)-result\.json", name))}
    limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    if numbers != list(range(1, len(numbers) + 1)) or len(numbers) > limit or not results <= set(numbers):
        raise ValueError("Recovery history has a gap or exceeds its budget")
    result = []
    predecessor = None
    for number in numbers:
        request_path, result_path = paths(contract, number)
        runtime.guard(contract, [request_path, result_path])
        for path in (request_path, result_path):
            workflow.guard_path(path, value)
        request, request_sha = journal.read(request_path)
        fields = {"schema_version", "number", "run_id", "contract_sha256", "blocker", "reason",
                  "before_path", "before_sha256", "previous_request_sha256", "created_at"}
        if (not isinstance(request, dict) or set(request) != fields or request.get("schema_version") != 1
                or request.get("number") != number or request.get("run_id") != value["run_id"]
                or request.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or request.get("previous_request_sha256") != predecessor
                or not isinstance(request.get("reason"), str) or not request["reason"].strip()
                or len(request["reason"]) > 4000):
            raise ValueError("Invalid recovery request history")
        task, _, before_path, before_sha = observation(contract, value, request["blocker"], "unavailable",
                                                       workflow=workflow, journal=journal, runtime=runtime,
                                                       verify_binding=verify_binding)
        if (task.get("boundary") != "before" or task.get("reason") != ""
                or request["before_path"] != str(before_path) or request["before_sha256"] != before_sha):
            raise ValueError("Recovery request does not bind its blocker")
        before_result_path = operations / (request["blocker"] + "-result.json")
        workflow.guard_path(before_result_path, value)
        before_result, _ = journal.read(before_result_path)
        before_finished = journal.parse_deadline(before_result.get("finished_at"))
        requested = journal.parse_deadline(request.get("created_at"))
        if before_finished is None or requested is None or before_finished > requested:
            raise ValueError("Recovery request predates its blocker observation")
        outcome = None
        if workflow.guarded_exists(result_path, value):
            outcome, _ = journal.read(result_path)
            after_id = probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"],
                                        "after", request["reason"])
            if (not isinstance(outcome, dict) or set(outcome) != {"schema_version", "request_sha256", "status",
                                                                  "after_path", "after_sha256"}
                    or outcome.get("schema_version") != 1 or outcome.get("request_sha256") != request_sha
                    or outcome.get("status") not in {"available", "unavailable", "unverified"}):
                raise ValueError("Invalid recovery result")
            after_task, _, after_path, after_sha = observation(contract, value, after_id, outcome["status"],
                                                               workflow=workflow, journal=journal, runtime=runtime,
                                                               verify_binding=verify_binding)
            if (any(after_task.get(key) != task.get(key) for key in
                    ("contract_path", "contract_sha256", "repo", "state_path", "state_sha256", "phase_id", "check_id",
                     "failure_path", "argv", "cwd", "locks"))
                    or outcome["after_path"] != str(after_path) or outcome["after_sha256"] != after_sha):
                raise ValueError("Recovery result does not bind the same failed condition")
            after_created = journal.parse_deadline(after_task.get("created_at"))
            if after_created is None or after_created < requested:
                raise ValueError("Recovery observation predates its correction request")
        result.append((request, request_path, request_sha, outcome, result_path, task))
        predecessor = request_sha
    return result


def require_confirmed_check(contract, phase_id, *, journal, runtime):
    """Do not authorize a fresh empirical check while its failed worker is unconfirmed."""
    scenario = phase_id.startswith("auto-scenario-")
    if not scenario and not phase_id.startswith(("auto-pre-review-", "auto-gates-")):
        return
    operations = Path(contract).parent / "operations"
    journal.validate_identifier(phase_id)
    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                "-stdout", "-stderr", "-worker-binding.json", "-handoff-complete.json", "-handoff-failure.json")
    runtime.guard(contract, [operations, *(operations / (phase_id + suffix) for suffix in suffixes)])
    observed = journal.inspect_current(operations, phase_id)
    process = observed.get("process") if isinstance(observed, dict) else None
    exited_scenario = (scenario and isinstance(process, dict) and process.get("status") == "exited"
                       and not process.get("deadline_expired") and observed.get("status") == "uncertain")
    if (not isinstance(observed, dict) or observed.get("binding_status") == "unverified"
            or (observed.get("status") != "finished" and not exited_scenario)):
        raise UnconfirmedFailedCheck("Failed check operation requires a confirmed result before recovery")


def successful(contract, value, repo, state_hash, phase_id, *, workflow, journal, runtime, live, locks_held=False):
    """Find a completed correction for one exact failed phase and return its seals."""
    entries = history(contract, value, workflow=workflow, journal=journal, runtime=runtime, verify_binding=live)
    matches = [entry for entry in entries if entry[3] and entry[3]["status"] == "available"
               and entry[5].get("repo") == repo and entry[5].get("state_sha256") == state_hash
               and entry[5].get("phase_id") == phase_id]
    if len(matches) > 1:
        raise ValueError("Multiple recoveries claim the same failed phase")
    if not matches:
        return None
    request, request_path, request_sha, outcome, result_path, before = matches[0]
    after_id = probe.identifier(state_hash, phase_id, before["check_id"], "after", request["reason"])
    after, _, _, _ = observation(contract, value, after_id, "available",
                                  workflow=workflow, journal=journal, runtime=runtime, verify_binding=live)
    seals = []
    # Seal every earlier completed reservation and observation, not just its request.
    for prior, prior_path, _, prior_result, prior_result_path, prior_task in entries:
        if prior["number"] > request["number"]:
            break
        if prior_result is None:
            raise ValueError("An earlier recovery is still unresolved")
        seals.extend([str(prior_path), str(prior_result_path)])
        prior_after = probe.identifier(prior_task["state_sha256"], prior_task["phase_id"], prior_task["check_id"],
                                       "after", prior["reason"])
        for observed_id in (prior["blocker"], prior_after):
            record_path = Path(contract).parent / "operations" / (observed_id + "-observation.json")
            record = workflow.guarded_load(record_path, value)
            seals.extend([str(record_path), *record["artifact_hashes"].keys()])
    if live:
        require_confirmed_check(contract, phase_id, journal=journal, runtime=runtime)
        is_host = phase_id.startswith(("auto-implement-", "auto-review-"))
        with ExitStack() as stack:
            if is_host and not locks_held:
                original_deadline = journal.autonomous_deadline(str(contract))
                wait_until = datetime.now(timezone.utc) + timedelta(seconds=1)
                if original_deadline is not None:
                    wait_until = min(wait_until, original_deadline)
                for descriptor in journal.acquire_repository_locks(before["locks"], deadline=wait_until.isoformat()):
                    stack.callback(os.close, descriptor)
            for identifier, task in ((request["blocker"], before), (after_id, after)):
                context = (workflow, journal, runtime, value) if is_host or phase_id.startswith("auto-scenario-") else None
                probe.preflight(str(contract), identifier, task["argv"], task["cwd"], None, task["locks"], task["deadline"],
                                context=context)
    return {"request_path": str(request_path), "request_sha256": request_sha,
            "result_path": str(result_path), "paths": list(dict.fromkeys(seals))}


def recover(contract_path, blocker, reason, *, inherited_policy=(), expected_contract_sha256=None,
            host_verifier=None, host_gate=None, controller_contended=False, host_history_verifier=None):
    """Reserve or rejoin an observation under the caller's selected contract binding.

    The caller must guard this module and its transitive imports before loading it.
    """
    gates = probe.gates_module()
    policies = gates.runtime.normalize_policy(inherited_policy)
    if policies and expected_contract_sha256 is None:
        raise ValueError("Inherited recovery policy requires a selected contract hash")
    if expected_contract_sha256 is not None and (not isinstance(expected_contract_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_contract_sha256) is None):
        raise ValueError("Invalid selected contract hash")
    def run():
        try:
            return _recover(contract_path, blocker, reason, gates=gates, host_verifier=host_verifier,
                            host_gate=host_gate, controller_contended=controller_contended,
                            host_history_verifier=host_history_verifier)
        except ValueError as error:
            if "Recovery serialization lock changed" not in str(error):
                raise
            value = gates.workflow.contract(str(contract_path))
            return lock_uncertain(Path(contract_path), blocker, str(error), value, gates=gates)
    if policies or expected_contract_sha256 is not None:
        with gates.runtime.state.controller_binding.scope(contract_path, policies, expected_contract_sha256):
            return run()
    return run()


def lock_uncertain(contract, blocker, reason, value, *, gates):
    """Report possible pending probes without treating an unlocked scan as settled history."""
    workflow, journal, runtime = gates.workflow, gates.journal, gates.runtime
    operations = contract.parent / "operations"
    possible = []
    try:
        entries = history(contract, value, workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
        for request, request_path, _, outcome, _, _ in entries:
            if outcome is not None:
                continue
            task, _, _, _ = observation(contract, value, request["blocker"], "unavailable", workflow=workflow,
                                         journal=journal, runtime=runtime, verify_binding=True)
            identifier = probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"],
                                          "after", request["reason"])
            suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                        "-stdout", "-stderr", "-worker-request.json", "-worker-binding.json",
                        "-handoff-complete.json", "-handoff-failure.json", "-recovery-probe-task.json")
            runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in suffixes)])
            observed = journal.inspect_current(operations, identifier)
            possible.append({**observed, "operation": identifier, "possibly_live": True,
                             "recovery_path": str(request_path)})
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        # A concurrent publication or inaccessible evidence leaves the
        # inventory incomplete. Never use this scan to infer termination.
        pass
    return {"status": "uncertain", "reason": reason, "blocker": blocker, "reconciliation_required": True,
            "next_action": "observe", "observation": possible[0] if possible else
            {"status": "unavailable", "possibly_live": True}, "possible_operations": possible,
            "recovery_retries_used": None, "recovery_retries_remaining": None,
            "recovery_retries_limit": (value.get("autonomy") or {}).get("recovery_retries", 0)}


def _recover(contract_path, blocker, reason, *, gates, host_verifier=None, host_gate=None,
             controller_contended=False, host_history_verifier=None):
    workflow, journal, runtime = gates.workflow, gates.journal, gates.runtime
    contract = Path(contract_path)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Recovery requires an absolute contract.json path")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
        raise ValueError("Recovery requires a concrete correction reason")
    if not isinstance(blocker, str) or not re.fullmatch(r"recovery-probe-[0-9a-f]{64}", blocker):
        raise ValueError("Recovery requires a recorded blocker identifier")
    value = workflow.contract(str(contract))
    operations = contract.parent / "operations"
    lock_path = operations / "same-run-recovery.lock"
    try:
        runtime.guard(contract, [operations, lock_path, operations / "same-run-recovery.lock-anchor"])
    except (OSError, ValueError):
        return lock_uncertain(contract, blocker, "Recovery serialization lock cannot be verified; reconciliation is required",
                              value, gates=gates)
    with workflow.state.open_directory(operations) as directory:
        try:
            fd = os.open(lock_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return lock_uncertain(contract, blocker, "Recovery serialization lock is missing; reconciliation is required",
                                  value, gates=gates)
        except OSError:
            return lock_uncertain(contract, blocker, "Recovery serialization lock cannot be verified; reconciliation is required",
                                  value, gates=gates)
        try:
            verify_serialization_lock(directory, fd, lock_path.name)
            prior_results = None
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                try:
                    verify_serialization_lock(directory, fd, lock_path.name)
                    with os.scandir(directory) as entries:
                        prior_results = {entry.name for entry in entries
                                         if re.fullmatch(r"same-run-recovery-[1-9][0-9]*-result\.json", entry.name)}
                    for name in prior_results:
                        runtime.guard(contract, [operations / name])
                        if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                            raise ValueError("Recovery result is not a regular file")
                    verify_serialization_lock(directory, fd, lock_path.name)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                contended = False
            except BlockingIOError:
                contended = True
                if host_verifier is not None:
                    return lock_uncertain(contract, blocker, "Recovery request is busy; observe the existing operation",
                                          value, gates=gates)
                fcntl.flock(fd, fcntl.LOCK_EX)
            verify_serialization_lock(directory, fd, lock_path.name)
            if host_verifier is not None:
                host_verifier()
            def publish_record(path, record):
                """Publish through the locked directory and report ambiguous completion."""
                verify_serialization_lock(directory, fd, lock_path.name)
                def verify_publication():
                    verify_serialization_lock(directory, fd, lock_path.name)
                    if host_verifier is not None:
                        host_verifier()
                try:
                    with host_gate() if host_gate is not None else nullcontext():
                        journal.publish_at(directory, path.name, record,
                            guard=lambda name: runtime.guard(contract, [operations / name]),
                            before_link=verify_publication)
                        verify_publication()
                except (OSError, ValueError):
                    try:
                        present = journal.exists_at(directory, path.name)
                    except (OSError, ValueError):
                        return False
                    if present:
                        return False
                    raise
                try:
                    verify_publication()
                except (OSError, ValueError):
                    return False
                return True
            entries = history(contract, value, workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
            if host_history_verifier is not None:
                host_history_verifier(value, entries)
            limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
            def unconfirmed_probe(task, boundary, correction, error, *, request=None, request_path=None):
                identifier = probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"], boundary, correction)
                suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                            "-stdout", "-stderr", "-worker-request.json", "-worker-binding.json",
                            "-handoff-complete.json", "-handoff-failure.json", "-recovery-probe-task.json")
                try:
                    runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in suffixes)])
                    observed = journal.inspect_current(operations, identifier)
                    if not isinstance(observed, dict):
                        raise ValueError("Invalid recovery probe observation")
                except (OSError, ValueError, TypeError, KeyError) as observation_error:
                    observed = {"status": "unavailable", "reason": str(observation_error)}
                settled = observed.get("status") == "finished" and observed.get("binding_status") != "unverified"
                lower_bound = max(len(entries), request["number"] if request else 0)
                return {"status": "uncertain", "reason": "Recovery probe requires reconciliation: " + str(error),
                        "stage": "recovery-probe", "repo": task["repo"], "phase_id": identifier, "blocker": blocker,
                        **({"recovery": request["number"], "recovery_path": str(request_path)} if request else {}),
                        "observation": {**observed, "operation": identifier, "possibly_live": not settled}, "reconciliation_required": True,
                        "next_action": "inspect-evidence" if settled else "observe", "recovery_retries_used": None,
                        "recovery_retries_used_at_least": lower_bound, "recovery_retries_remaining": None,
                        "recovery_retries_limit": limit}
            existing = next((entry for entry in reversed(entries) if entry[0]["blocker"] == blocker), None)
            if controller_contended and existing is None:
                return lock_uncertain(contract, blocker, "Concurrent controller request has no recorded recovery; observe first",
                                      value, gates=gates)
            joined_completion = (existing is not None and existing[3] is not None and prior_results is not None
                                 and existing[4].name not in prior_results)
            ambiguous_completion = (existing is not None and (controller_contended or contended or prior_results is None)
                                    and existing[3] is not None
                                    and existing[3]["status"] != "available" and existing[0]["reason"] != reason
                                    and (prior_results is None or existing[4].name in prior_results))
            pending = next((entry for entry in entries if entry[3] is None), None)
            if pending and (existing is None or pending[0]["number"] != existing[0]["number"]):
                return {"status": "blocked", "reason": "Another recovery observation is unresolved",
                        "blocker": pending[0]["blocker"], "recovery": pending[0]["number"],
                        "recovery_path": str(pending[1]), "recovery_retries_used": len(entries),
                        "recovery_retries_limit": limit}
            if ambiguous_completion:
                request, request_path, _, outcome, result_path, _ = existing
                return {"status": "uncertain", "reason": "Recovery lock was busy; inspect the recorded result before retrying",
                        "blocker": blocker, "recovery": request["number"], "recovery_path": str(request_path),
                        "result_path": str(result_path), "recorded_reason": request["reason"],
                        "observation": {"status": outcome["status"], "path": outcome["after_path"],
                                        "sha256": outcome["after_sha256"]}, "next_action": "inspect-evidence",
                        "recovery_retries_used": len(entries), "recovery_retries_limit": limit}
            if existing and (joined_completion or existing[3] is None or existing[3]["status"] == "available"
                             or existing[0]["reason"] == reason):
                request, request_path, request_sha, outcome, result_path, task = existing
            else:
                if len(entries) >= limit:
                    raise ValueError("Recovery budget exhausted")
                deadline = journal.autonomous_deadline(str(contract))
                if deadline is not None and journal.parse_deadline(journal.now()) >= deadline:
                    raise ValueError("Original autonomous deadline reached")
                task, _, before_path, before_sha = observation(contract, value, blocker, "unavailable",
                                                               workflow=workflow, journal=journal, runtime=runtime,
                                                               verify_binding=True)
                require_confirmed_check(contract, task["phase_id"], journal=journal, runtime=runtime)
                try:
                    verify_serialization_lock(directory, fd, lock_path.name)
                    if host_verifier is not None:
                        host_verifier()
                    probe_options = {"host_gate": host_gate} if host_gate is not None else {}
                    live = probe.observe(str(contract), task["repo"], task["state_path"], task["phase_id"],
                                         task["check_id"], "before", **probe_options)
                    verify_serialization_lock(directory, fd, lock_path.name)
                    if host_verifier is not None:
                        host_verifier()
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
                    return unconfirmed_probe(task, "before", "", error)
                if live.get("status") in {"running", "uncertain", "blocked"}:
                    return {"status": live["status"], "reason": live.get("reason", "Waiting for blocker observation"),
                            "blocker": blocker, "observation": live, "recovery_retries_used": len(entries),
                            "recovery_retries_limit": limit}
                if live.get("status") != "unavailable" or live.get("sha256") != before_sha:
                    raise ValueError("Recovery blocker is no longer independently verified")
                after_id = probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"], "after", reason)
                after_task = operations / (after_id + "-recovery-probe-task.json")
                runtime.guard(contract, [after_task])
                if workflow.guarded_exists(after_task, value):
                    raise ValueError("Recovery observation already predates its request")
                request_path, result_path = paths(contract, len(entries) + 1)
                request = {"schema_version": 1, "number": len(entries) + 1, "run_id": value["run_id"],
                           "contract_sha256": workflow.guarded_sha(contract, value), "blocker": blocker,
                           "reason": reason, "before_path": str(before_path), "before_sha256": before_sha,
                           "previous_request_sha256": entries[-1][2] if entries else None, "created_at": journal.now()}
                if not publish_record(request_path, request):
                    return {"status": "uncertain", "reason": "Recovery request publication requires reconciliation",
                            "blocker": blocker, "recovery": request["number"], "recovery_path": str(request_path),
                            "publication_path": str(request_path), "reconciliation_required": True,
                            "next_action": "inspect-evidence", "recovery_retries_used": None,
                            "recovery_retries_used_at_least": len(entries), "recovery_retries_remaining": None,
                            "recovery_retries_limit": limit}
                request_sha = workflow.guarded_sha(request_path, value)
                outcome = None
            if outcome is None:
                try:
                    require_confirmed_check(contract, task["phase_id"], journal=journal, runtime=runtime)
                except UnconfirmedFailedCheck:
                    after_id = probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"], "after",
                                                request["reason"])
                    journal.validate_identifier(after_id)
                    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                                "-stdout", "-stderr", "-worker-binding.json", "-handoff-complete.json", "-handoff-failure.json")
                    runtime.guard(contract, [operations, *(operations / (after_id + suffix) for suffix in suffixes)])
                    existing = journal.inspect_current(operations, after_id)
                    if isinstance(existing, dict) and existing.get("status") in {"running", "uncertain"}:
                        return {"status": "uncertain", "reason": "Failed check and possible recovery operation require reconciliation",
                                "blocker": blocker, "recovery": request["number"], "recovery_path": str(request_path),
                                "result_path": None, "observation": {**existing, "operation": after_id},
                                "reconciliation_required": True,
                                "recovery_retries_used": max(len(entries), request["number"]),
                                "recovery_retries_limit": limit}
                    raise
                try:
                    verify_serialization_lock(directory, fd, lock_path.name)
                    if host_verifier is not None:
                        host_verifier()
                    probe_options = {"host_gate": host_gate} if host_gate is not None else {}
                    after = probe.observe(str(contract), task["repo"], task["state_path"], task["phase_id"],
                                          task["check_id"], "after", request["reason"], **probe_options)
                    verify_serialization_lock(directory, fd, lock_path.name)
                    if host_verifier is not None:
                        host_verifier()
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
                    return unconfirmed_probe(task, "after", request["reason"], error, request=request, request_path=request_path)
                if after.get("status") in {"available", "unavailable", "unverified"}:
                    outcome = {"schema_version": 1, "request_sha256": request_sha, "status": after["status"],
                               "after_path": after["path"], "after_sha256": after["sha256"]}
                    if not publish_record(result_path, outcome):
                        return {"status": "uncertain", "reason": "Recovery result publication requires reconciliation",
                                "blocker": blocker, "recovery": request["number"], "recovery_path": str(request_path),
                                "result_path": str(result_path), "publication_path": str(result_path),
                                "observation": after, "reconciliation_required": True, "next_action": "inspect-evidence",
                                "recovery_retries_used": None, "recovery_retries_remaining": None,
                                "recovery_retries_used_at_least": max(len(entries), request["number"]),
                                "recovery_retries_limit": limit}
            else:
                after = {"status": outcome["status"], "path": outcome["after_path"], "sha256": outcome["after_sha256"]}
            used = max(len(entries), request["number"])
            return {"status": ("recorded" if outcome and outcome["status"] == "available" else
                               "blocked" if outcome else after["status"]),
                    "reason": request["reason"], "blocker": blocker, "recovery": request["number"],
                    "recovery_path": str(request_path), "result_path": str(result_path) if outcome else None,
                    "observation": after, "recovery_retries_used": used, "recovery_retries_limit": limit}
        finally:
            os.close(fd)

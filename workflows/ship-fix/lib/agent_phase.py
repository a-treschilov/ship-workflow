"""Bind a journaled agent operation to the existing lifecycle phase records."""

import importlib.util
import errno
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading


_spec = importlib.util.spec_from_file_location("ship_agent_operation", Path(__file__).with_name("agent_operation.py"))
agent_operation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_operation)
journal = agent_operation.operation_journal

START_FIELDS = ("phase", "repo", "slice_id", "action", "previous_state_path", "previous_state_sha256",
                "gate_reservation_state_path", "gate_reservation_state_sha256",
                "integration_checkpoint_path", "integration_checkpoint_sha256",
                "round", "attempt", "capsule_path", "repair_recovery_path", "agent_id", "review_source_policy",
                "checker_evidence_paths")
HELPER = ".agents/workflows/ship-fix/scripts/ship_state.py"


def review_anchor(contract, repo, slice_id):
    """Select the current pre-review state when one already exists."""
    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
    spec = importlib.util.spec_from_file_location("ship_review_anchor_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown reviewer repository")
    directory = Path(contract).parent / repo
    if slice_id is not None:
        workflow.state.relative_path(slice_id)
        directory = directory / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events:
        return {}, ""
    path, latest = events[-1][1:]
    if latest.get("status") != "pre-review-passed":
        raise ValueError("Review requires the current pre-review-passed state")
    response = agent_operation.load("agent_review_response")
    prefix = response.bound_prompt_prefix(value, repo, slice_id, path, latest)
    return {"previous_state_path": str(path), "previous_state_sha256": workflow.guarded_sha(path, value)}, prefix


def implementation_anchor(contract, repo, slice_id=None):
    """Bind an autonomous initial author to the current ready source."""
    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
    spec = importlib.util.spec_from_file_location("ship_implementation_anchor_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown implementation repository")
    if value.get("from_review") or (value.get("slice_schedules", {}).get(repo) and slice_id is None):
        raise ValueError("Initial whole-repository implementation is not valid for this run")
    if slice_id is not None:
        if not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            raise ValueError("Slice author requires the operation-bound slice implementation policy")
        workflow.selected_slice(value, repo, slice_id, value.get("slice_schedules", {}).get(repo, {}).get("path"))
        if workflow.history(Path(contract).parent / repo / "slices" / slice_id, value):
            raise ValueError("Slice implementation has already started")
    events = workflow.history(Path(contract).parent / repo, value)
    if not events or events[-1][2].get("status") != "ready":
        raise ValueError("Initial implementation requires the current ready state")
    previous = events[-1][1]
    return {"previous_state_path": str(previous), "previous_state_sha256": workflow.guarded_sha(previous, value)}


def checker_anchor(contract, repo):
    """Bind an autonomous checker to the current gates-passed source."""
    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
    spec = importlib.util.spec_from_file_location("ship_checker_anchor_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown checker repository")
    events = workflow.history(Path(contract).parent / repo, value)
    if not events or events[-1][2].get("status") != "gates-passed":
        raise ValueError("Checker requires the current gates-passed state")
    previous_path, previous = events[-1][1:]
    result = agent_operation.load("agent_assessment_result")
    prefix = result.bound_prompt_prefix(value, repo, previous_path, previous)
    return {"previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
            "review_source_policy": "bound"}, prefix


def matrix_refresh_anchor(contract, repo):
    """Bind a read-only author mapping to the current pre-review source."""
    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
    spec = importlib.util.spec_from_file_location("ship_matrix_refresh_anchor_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    value = workflow.contract(str(contract))
    if value.get("workflow") != "fix" or value.get("autonomy") is None or repo not in value["repos"]:
        raise ValueError("Matrix refresh requires an autonomous fix repository")
    events = workflow.history(Path(contract).parent / repo, value)
    if not events or events[-1][2].get("status") not in {"implemented", "edited-unverified"}:
        raise ValueError("Matrix refresh requires current source before pre-review")
    previous_path = events[-1][1]
    return {"previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
            "review_source_policy": "bound"}


def static_check_prefix(value, repo, action, slice_id, previous_path, previous, checkpoint=None):
    identity = {"repo": repo, "slice_id": slice_id, "stage": action, "state_path": str(previous_path),
                "source_manifest": previous["source_manifest"]}
    if checkpoint is not None:
        identity["integration_checkpoint"] = checkpoint
    return "Bound static inspection inputs (JSON):\n" + json.dumps(identity, sort_keys=True, ensure_ascii=True) + "\n\n"


def static_check_anchor(contract, repo, action, slice_id=None, integration_path=None):
    """Bind a read-only static inspection to its exact lifecycle predecessor."""
    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
    spec = importlib.util.spec_from_file_location("ship_static_check_anchor_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    value = workflow.contract(str(contract))
    statuses = {"preflight": {"initialized"}, "pre-review": {"implemented", "edited-unverified"},
                "gates": {"reviewed", "reviewed-with-findings"}}
    if value.get("autonomy") is None or repo not in value["repos"] or action not in statuses:
        raise ValueError("Static inspection requires an autonomous repository and check stage")
    directory = Path(contract).parent / repo
    if slice_id is not None:
        if action != "pre-review":
            raise ValueError("Slice static inspection requires pre-review")
        workflow.state.relative_path(slice_id)
        workflow.selected_slice(value, repo, slice_id, value.get("slice_schedules", {}).get(repo, {}).get("path"))
        directory = directory / "slices" / slice_id
    events = workflow.history(directory, value)
    if integration_path is not None and (slice_id is None or action != "pre-review"):
        raise ValueError("Static integration inspection requires a slice pre-review")
    expected_status = {"accepted"} if integration_path is not None else statuses[action]
    if not events or events[-1][2].get("status") not in expected_status:
        raise ValueError("Static inspection requires the current check-stage source")
    previous_path, previous = events[-1][1:]
    anchor = {"previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
              "review_source_policy": "bound"}
    reference = None
    if integration_path is not None:
        checkpoint = Path(integration_path)
        workflow.guard_path(checkpoint, value)
        digest = workflow.guarded_sha(checkpoint, value)
        saved = agent_operation.load("autonomous_slice_checks").integration_checkpoint(contract, value, repo, slice_id,
                                                                                         str(checkpoint), digest)
        if (saved.get("mode") != "dependency-recheck" or saved.get("previous_state_path") != str(previous_path)
                or saved.get("previous_state_sha256") != anchor["previous_state_sha256"]):
            raise ValueError("Static integration checkpoint differs from the accepted slice")
        anchor.update(integration_checkpoint_path=str(checkpoint), integration_checkpoint_sha256=digest)
        reference = {"path": str(checkpoint), "sha256": digest}
    return anchor, static_check_prefix(value, repo, action, slice_id, previous_path, previous, reference)


def artifact_exists(path):
    try:
        with journal.open_directory(path.parent) as parent:
            return journal.exists_at(parent, path.name)
    except FileNotFoundError:
        return False


def helper(project_root, contract, identifier, event, fields, *, autonomous_deadline=False):
    """Record one boundary through the installed state helper and its run lock."""
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ValueError("Invalid operation ID")
    if event not in {"phase-start", "phase-end"}:
        raise ValueError("Invalid phase event")
    root = Path(project_root)
    if not root.is_absolute():
        raise ValueError("Project root must be absolute")
    contract = Path(contract)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Expected an absolute contract.json path")
    output = contract.parent / "telemetry" / (identifier + ("-start.json" if event == "phase-start" else "-end.json"))
    agent_operation.runtime_access.guard(contract, [root, root / HELPER, output])
    if not (root / HELPER).is_file():
        raise ValueError("Project root lacks the installed state helper")
    argv = [sys.executable, "-I", "-B", HELPER, "phase", "--contract", str(contract), "--phase-id", identifier,
            "--event", event, "--out", str(output)]
    if autonomous_deadline:
        argv.append("--autonomous-deadline")
    for key, value in fields.items():
        if value is not None:
            if key == "checker_evidence_paths":
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    raise ValueError("Invalid checker evidence paths")
                for item in value:
                    argv += ["--checker-evidence-path", item]
            else:
                argv += ["--" + key.replace("_", "-"), str(value)]
    env = os.environ.copy()
    env.pop("CODEX_SESSION_ID", None)
    env.pop("CODEX_THREAD_ID", None)
    options = {}
    active = agent_operation.runtime_access.state.controller_binding.current()
    if active is not None:
        if active["contract_sha256"] is None:
            raise ValueError("Phase helper needs a selected contract hash")
        argv.append("--access-binding-stdin")
        options["input"] = json.dumps(active)
    completed = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, errors="replace", **options)
    if completed.returncode:
        already_exists = (f"[Errno {errno.EEXIST}] {os.strerror(errno.EEXIST)}" in completed.stderr
                          and (" -> " + repr(output.name)) in completed.stderr)
        if not already_exists:
            raise ValueError("Phase helper failed: " + completed.stderr.strip())
    record, _ = journal.read(output)
    if (not isinstance(record, dict) or record.get("phase_id") != identifier or record.get("event") != event
            or any(record.get(key) != value for key, value in fields.items()
                   if value is not None and key != "checker_evidence_paths")
            or (fields.get("checker_evidence_paths") is not None and
                sorted(record.get("fix_checker_evidence_hashes", {})) != sorted(fields["checker_evidence_paths"]))):
        raise ValueError("Existing phase boundary differs from the requested boundary")
    return record


def start(project_root, contract, identifier, phase, repo, host, executable, prompt, *, session_id=None,
          phase_fields=None):
    """Record the phase start, prepare its task and start or rejoin its worker."""
    role = agent_operation.PHASE_ROLES.get(phase)
    if role is None:
        raise ValueError("Unsupported agent phase")
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ValueError("Invalid operation ID")
    fields = dict(phase_fields or {})
    if not set(fields) <= set(START_FIELDS) - {"phase", "repo"}:
        raise ValueError("Unexpected phase start field")
    contract = Path(contract)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Expected an absolute contract.json path")
    if not isinstance(prompt, str) or not prompt:
        raise ValueError("Agent task needs a prompt")
    if host not in {"codex", "claude"}:
        raise ValueError("Unsupported agent host")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError("Agent executable path must be absolute")
    if phase == "review":
        anchor, prefix = review_anchor(contract, repo, fields.get("slice_id"))
        if anchor:
            anchor["review_source_policy"] = "bound"
            prompt = prefix + prompt
        for key, value in anchor.items():
            if key in fields and fields[key] != value:
                raise ValueError("Reviewer state anchor differs from the current state")
            fields[key] = value
    elif phase == "checker" and repo is not None and fields.get("review_source_policy") == "bound":
        agent_operation.runtime_access.guard(contract, [contract])
        contract_record, _ = journal.read(contract)
        if isinstance(contract_record, dict) and contract_record.get("autonomy") is not None:
            anchor, prefix = checker_anchor(contract, repo)
            prompt = prefix + prompt
            for key, value in anchor.items():
                if key in fields and fields[key] != value:
                    raise ValueError("Checker state anchor differs from the current state")
                fields[key] = value
        else:
            raise ValueError("Bound autonomous checker requires an autonomy contract")
    elif phase == "matrix-refresh":
        for key, value in matrix_refresh_anchor(contract, repo).items():
            if key in fields and fields[key] != value:
                raise ValueError("Matrix refresh state anchor differs from the current state")
            fields[key] = value
    elif phase == "static-check":
        anchor, prefix = static_check_anchor(contract, repo, fields.get("action"), fields.get("slice_id"),
                                              fields.get("integration_checkpoint_path"))
        prompt = prefix + prompt
        for key, value in anchor.items():
            if key in fields and fields[key] != value:
                raise ValueError("Static inspection state anchor differs from the current state")
            fields[key] = value
    elif phase == "implement":
        agent_operation.runtime_access.guard(contract, [contract])
        contract_record, _ = journal.read(contract)
        if not isinstance(contract_record, dict):
            raise ValueError("Invalid implementation contract")
        if (contract_record.get("autonomy") is not None and
                (fields.get("slice_id") is None or
                 contract_record.get("telemetry_policy", {}).get("agent_slice_implementation_required"))):
            for key, value in implementation_anchor(contract, repo, fields.get("slice_id")).items():
                if key in fields and fields[key] != value:
                    raise ValueError("Implementer state anchor differs from the current state")
                fields[key] = value
    fields.update(phase=phase, repo=repo)
    role_path = (Path(project_root) / (".codex/agents" if host == "codex" else ".claude/agents")
                 / (role + (".toml" if host == "codex" else ".md")))
    operations = contract.parent / "operations"
    agent_operation.runtime_access.guard(contract, [Path(project_root), Path(executable), role_path, operations,
                                                    operations / (identifier + "-dispatch.json"),
                                                    contract.parent / "telemetry" / (identifier + "-start.json"),
                                                    contract.parent / "telemetry" / (identifier + "-end.json")])
    contract_record, _ = journal.read(contract)
    argv = agent_operation.agent_command.command(
        host, executable, project_root, role, session_id=session_id,
        writable_paths=agent_operation.writable_directories(contract, contract_record, fields, role),
        read_only=phase == "matrix-refresh")
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    if artifact_exists(end):
        raise ValueError("Agent phase already ended")
    directory = contract.parent / "operations"
    directory.mkdir(exist_ok=True)
    journal.operation_paths(directory, identifier)
    declaration = {"schema_version": 1, "id": identifier, "contract_path": str(contract),
                   "contract_sha256": journal.file_sha256(contract), "project_root": str(project_root),
                   "phase_fields": fields, "host": host, "argv": argv, "role_path": str(role_path),
                   "role_sha256": journal.file_sha256(role_path), "prompt": prompt, "session_id": session_id}
    declaration_path = directory / (identifier + "-dispatch.json")
    phase_path = contract.parent / "telemetry" / (identifier + "-start.json")
    existing_declaration = artifact_exists(declaration_path)
    if not existing_declaration and (not Path(executable).is_file() or not os.access(executable, os.X_OK)):
        error = FileNotFoundError(2, "Selected host executable is missing or not executable", executable)
        error.phase_id, error.repo, error.phase = identifier, repo, phase
        error.slice_id = fields.get("slice_id")
        raise error
    if not existing_declaration and artifact_exists(phase_path):
        raise ValueError("Phase was started without an agent dispatch declaration")
    try:
        journal.publish(declaration_path, declaration)
    except FileExistsError:
        existing, _ = journal.read(declaration_path)
        if existing != declaration:
            raise ValueError("Agent phase ID already belongs to a different dispatch")
        existing_declaration = True
    if existing_declaration and artifact_exists(phase_path):
        phase_record, _ = journal.read(phase_path)
        contract_record, _ = journal.read(contract)
        agent_operation.validate_phase(phase_record, contract_record, identifier, role)
        agent_operation.validate_dispatch(
            {**declaration, "cwd": declaration["project_root"]}, declaration, phase_record)
    else:
        helper(project_root, contract, identifier, "phase-start", fields)
    agent_operation.prepare(directory, identifier, host, executable, project_root, role, prompt, contract,
                            session_id=session_id, expected_contract_sha256=declaration["contract_sha256"],
                            expected_role_sha256=declaration["role_sha256"])
    task = agent_operation.load_task(directory, identifier)
    phase_record, _ = journal.read(phase_path)
    agent_operation.validate_dispatch(task, declaration, phase_record)
    worker = agent_operation.start(directory, identifier)
    if worker is not None:
        threading.Thread(target=worker.wait, daemon=True).start()
    return {"task": str(directory / (identifier + "-task.json")), "worker_pid": worker.pid if worker else None}


def finish(project_root, contract, identifier, *, status, checkpoint_path=None, autonomous_deadline=False,
           require_existing=False):
    """Close a phase only after its actual operation result can be observed."""
    if status not in {"passed", "failed", "blocked", "interrupted"}:
        raise ValueError("Invalid phase status")
    directory = Path(contract).parent / "operations"
    task = agent_operation.load_task(directory, identifier, check_live_role=False)
    agent_operation.runtime_access.guard(contract, [directory / (identifier + "-dispatch.json")])
    declaration, _ = journal.read(directory / (identifier + "-dispatch.json"))
    if str(project_root) != task.get("cwd"):
        raise ValueError("Agent phase project root differs from its task")
    output = Path(contract).parent / "telemetry" / (identifier + "-end.json")
    agent_operation.runtime_access.guard(contract, [output])
    if require_existing:
        recorded_end, recorded_hash = journal.read(output)
    else:
        recorded_end = journal.read(output)[0] if artifact_exists(output) else None
        recorded_hash = None
    observation = agent_operation.inspect(directory, identifier, recorded_end=recorded_end)
    if observation["status"] not in {"result", "recovered-result", "incomplete-result", "process-failed", "invalid-result"}:
        return observation
    agent = observation.get("agent")
    agent_operation.require_phase_status(observation, status)
    start_record, start_hash = journal.read(Path(task["phase_start_path"]))
    agent_operation.validate_dispatch(task, declaration, start_record)
    fields = {key: start_record.get(key) for key in START_FIELDS if key != "agent_id"}
    fields.update(status=status, end_reason="done" if status == "passed" else "unknown",
                  agent_id=agent.get("session_id") if agent else observation.get("session_id"),
                  session_id=start_record.get("session_id", ""), checkpoint_path=checkpoint_path,
                  agent_operation_path=str(directory / (identifier + "-task.json")))
    if require_existing or artifact_exists(output):
        end, end_hash = journal.read(output)
        if require_existing and end_hash != recorded_hash:
            raise ValueError("Existing phase end changed during observation")
        if (not isinstance(end, dict) or end.get("event") != "phase-end"
                or end.get("phase_id") != identifier or end.get("start_sha256") != start_hash
                or any(end.get(key) != value for key, value in fields.items() if value is not None)):
            raise ValueError("Existing phase end differs from the observed result")
        evidence = agent_operation.load("agent_operation_evidence")
        contract_record, _ = journal.read(Path(contract))
        state = agent_operation.runtime_access.state
        evidence.sealed_paths(contract, contract_record, end, state=state,
                              read_policy=state.read_policy_input, require=state.require)
        return {"status": "recorded", "phase": end, "observation": observation}
    options = {"autonomous_deadline": True} if autonomous_deadline else {}
    end = helper(project_root, contract, identifier, "phase-end", fields, **options)
    return {"status": "recorded", "phase": end, "observation": observation}

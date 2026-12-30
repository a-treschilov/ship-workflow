"""Run an identified host agent through the durable operation journal."""

import importlib.util
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace


# The helper must be shared even when this file is loaded through multiple aliases.
# Key it by installation path so independently installed snapshots stay isolated.
import _imp
import sys

_loader_path = Path(__file__).resolve().with_name("module_loader.py")
_loader_key = "ship_module_loader:" + str(_loader_path)
_imp.acquire_lock()
try:
    _loader = sys.modules.get(_loader_key)
    if _loader is None:
        _loader_spec = importlib.util.spec_from_file_location(_loader_key, _loader_path)
        _loader = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader)
        sys.modules[_loader_key] = _loader
finally:
    _imp.release_lock()


def load(name):
    path = Path(__file__).resolve().with_name(name + ".py")
    return _loader.load("ship_" + name, path)


agent_command = load("agent_command")
agent_result = load("agent_result")
operation_journal = load("operation_journal")
runtime_access = load("runtime_access")
PHASE_ROLES = {"implement": "implementer", "review-fix": "implementer", "gate-fix": "implementer", "matrix-refresh": "implementer",
               "review": "reviewer", "checker": "plan-checker", "static-check": "plan-checker"}


def validate_phase(phase, contract, identifier, role):
    if (not isinstance(contract, dict) or not isinstance(phase, dict)
            or contract.get("schema_version") != 2 or phase.get("schema_version") != 2
            or phase.get("event") != "phase-start" or phase.get("phase_id") != identifier
            or phase.get("run_id") != contract.get("run_id")
            or phase.get("workflow") != contract.get("workflow")
            or PHASE_ROLES.get(phase.get("phase")) != role
            or (phase.get("repo") not in contract.get("repos", [])
                and not (phase.get("phase") == "checker" and phase.get("repo") is None))):
        raise ValueError("Agent task requires a matching recorded phase start")
    runtime_access.state.timestamp(phase.get("at"))
    if (contract.get("autonomy") is not None and phase.get("phase") == "implement"
            and phase.get("slice_id") is None
            and (not isinstance(phase.get("repair_source"), dict) or not phase.get("previous_state_path")
                 or not phase.get("previous_state_sha256"))):
        raise ValueError("Autonomous implementation requires a bound ready-state source observation")


def phase_locks(contract_path, contract, phase, role):
    repos = contract["repos"] if phase.get("repo") is None else [phase["repo"]]
    if (role == "plan-checker" and phase.get("phase") == "checker" and phase.get("repo") is not None
            and contract.get("telemetry_policy", {}).get("cross_repo_checker_binding_required")):
        owner = phase["repo"]
        dependencies = {participant for criterion in contract.get("criteria", [])
                        if criterion.get("mandatory") is True and criterion.get("assessment_repo") == owner
                        for participant in criterion.get("repos", [])}
        if owner not in contract["repos"] or not dependencies <= set(contract["repos"]):
            raise ValueError("Cross-repository checker has unknown dependencies")
        repos = [repo for repo in contract["repos"] if repo == owner or repo in dependencies]
    if (role == "plan-checker" and phase.get("phase") == "checker" and phase.get("repo") is not None
            and contract.get("workflow") == "fix" and contract.get("acceptance", {}).get("mode") == "scenario-probe"
            and phase["repo"] in contract["acceptance"]["scenario_probes"]):
        participants = set(contract["acceptance"]["scenario_probes"])
        if not participants <= set(contract["repos"]):
            raise ValueError("Scenario checker has unknown participants")
        repos = [repo for repo in contract["repos"] if repo in set(repos) | participants]
    paths = contract.get("repo_paths")
    if not isinstance(paths, dict) or any(repo not in paths for repo in repos):
        raise ValueError("Agent phase has no repository roots")
    state_hash = phase.get("previous_state_sha256")
    identifier = phase.get("phase_id")
    reviewer_retry = (re.fullmatch(re.escape("auto-review-" + state_hash) + r"-retry-([1-9][0-9]*)", identifier)
                      if isinstance(state_hash, str) and isinstance(identifier, str) else None)
    recovered_reviewer = (role == "reviewer" and phase.get("phase") == "review" and phase.get("slice_id") is None
                          and reviewer_retry and int(reviewer_retry.group(1)) > (contract.get("autonomy") or {}).get("technical_retries", 0))
    handoff_author = (role == "implementer" and phase.get("phase") != "matrix-refresh" and phase.get("repo") is not None
                      and contract.get("telemetry_policy", {}).get("agent_handoff_binding_required")
                      and any(item.get("consumer") == phase["repo"] for item in contract.get("repo_handoffs", [])))
    if recovered_reviewer or handoff_author:
        runtime_access.guard(contract_path, [Path(__file__).with_name("repo_handoffs.py")])
        handoffs = load("repo_handoffs")
        adapter = SimpleNamespace(state=runtime_access.state, read_policy=runtime_access.state.read_policy_input)
        runtime_access.guard(contract_path, [Path("/tmp")])
        locks = handoffs.consumer_locks(contract, phase["repo"], workflow=adapter, journal=operation_journal)
        runtime_access.guard(contract_path, [Path(item["path"]) for item in locks])
        return locks
    runtime_access.guard(contract_path, [paths[repo] for repo in repos] + [Path("/tmp")])
    return operation_journal.repository_locks.paths([paths[repo] for repo in repos],
                                                    write=role == "implementer" and phase.get("phase") != "matrix-refresh")


def writable_directories(contract_path, contract, phase, role):
    """Derive write access from the phase's assigned repository only."""
    if role != "implementer" or phase.get("phase") == "matrix-refresh":
        return []
    repo = phase.get("repo")
    paths = contract.get("repo_paths")
    if not isinstance(paths, dict) or repo not in contract.get("repos", []) or repo not in paths:
        raise ValueError("Implementer phase has no assigned repository root")
    root = paths[repo]
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise ValueError("Implementer repository root must be absolute")
    runtime_access.guard(contract_path, [Path(root)])
    return [root]


def prepare(directory, identifier, host, executable, project_root, role, prompt, contract_path, *, session_id=None,
            expected_contract_sha256=None, expected_role_sha256=None):
    """Publish the exact task and its contract and role bindings before dispatch."""
    operation_journal.validate_identifier(identifier)
    if not isinstance(prompt, str) or not prompt:
        raise ValueError("Agent task needs a prompt")
    directory = Path(directory)
    contract = Path(contract_path)
    if not contract.is_absolute() or contract.name != "contract.json" or directory.parent != contract.parent:
        raise ValueError("Agent task and contract must belong to the same run")
    if directory.name != "operations":
        raise ValueError("Agent tasks must be stored in the run operations directory")
    phase_path = contract.parent / "telemetry" / (identifier + "-start.json")
    if host not in {"codex", "claude"} or role not in agent_command.ROLES:
        raise ValueError("Unsupported host or workflow role")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError("Agent executable path must be absolute")
    role_path = (Path(project_root) / (".codex/agents" if host == "codex" else ".claude/agents")
                 / (role + (".toml" if host == "codex" else ".md")))
    snapshot_path = directory / (identifier + "-role.json")
    runtime_access.guard(contract, [directory, directory / (identifier + "-task.json"), snapshot_path, phase_path,
                                    Path(project_root), role_path, Path(executable)])
    operation_journal.operation_paths(directory, identifier)
    phase, phase_sha256 = operation_journal.read(phase_path)
    contract_data, contract_sha256 = operation_journal.read(contract)
    validate_phase(phase, contract_data, identifier, role)
    with operation_journal.open_regular(role_path) as handle:
        role_bytes = handle.read()
    role_text = role_bytes.decode("utf-8")
    role_hash = hashlib.sha256(role_bytes).hexdigest()
    if expected_contract_sha256 is not None and contract_sha256 != expected_contract_sha256:
        raise ValueError("Agent contract changed before task preparation")
    if expected_role_sha256 is not None and role_hash != expected_role_sha256:
        raise ValueError("Agent role changed before task preparation")
    argv = agent_command.command(host, executable, project_root, role, session_id=session_id,
                                 role_content=role_text,
                                 writable_paths=writable_directories(contract, contract_data, phase, role),
                                 read_only=phase.get("phase") == "matrix-refresh")
    snapshot = {"schema_version": 1, "sha256": role_hash, "content": role_text}
    try:
        operation_journal.publish(snapshot_path, snapshot)
    except FileExistsError:
        existing, _ = operation_journal.read(snapshot_path)
        if existing != snapshot:
            raise ValueError("Agent role snapshot already belongs to a different task")
    task = {"schema_version": 1, "id": identifier, "host": host, "role": role,
            "argv": argv, "cwd": str(Path(project_root)), "prompt": prompt,
            "contract_path": str(contract), "contract_sha256": contract_sha256,
            "role_path": str(role_path), "role_sha256": role_hash, "role_snapshot_path": str(snapshot_path),
            "phase_start_path": str(phase_path), "phase_start_sha256": phase_sha256,
            "session_id": session_id, "locks": phase_locks(contract, contract_data, phase, role)}
    path = directory / (identifier + "-task.json")
    try:
        operation_journal.publish(path, task)
    except FileExistsError:
        existing, _ = operation_journal.read(path)
        if existing != task:
            raise ValueError("Agent task ID already belongs to a different task")
    return str(path)


def load_task(directory, identifier, *, check_live_role=True, expected_task=None):
    """Read a task and verify its frozen inputs and, for dispatch, the live role."""
    operation_journal.validate_identifier(identifier)
    contract_path = Path(directory).parent / "contract.json"
    runtime_access.guard(contract_path, [Path(directory), Path(directory) / (identifier + "-task.json")])
    operation_journal.operation_paths(directory, identifier)
    task, _ = operation_journal.read(Path(directory) / (identifier + "-task.json"))
    if expected_task is not None and task != expected_task:
        raise ValueError("Agent task changed before its inputs were inspected")
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("id") != identifier
            or task.get("host") not in {"codex", "claude"}):
        raise ValueError("Invalid agent task")
    contract = Path(task.get("contract_path", ""))
    root = Path(task.get("cwd", ""))
    if (contract != Path(directory).parent / "contract.json" or Path(directory).name != "operations"
            or not isinstance(task.get("prompt"), str) or not task["prompt"]
            or not isinstance(task.get("argv"), list) or not task["argv"]):
        raise ValueError("Invalid agent task inputs")
    expected_role = (root / (".codex/agents" if task["host"] == "codex" else ".claude/agents")
                     / (str(task.get("role")) + (".toml" if task["host"] == "codex" else ".md")))
    if task.get("role_path") != str(expected_role):
        raise ValueError("Agent task role path mismatch")
    snapshot_path = Path(directory) / (identifier + "-role.json")
    if task.get("role_snapshot_path") != str(snapshot_path):
        raise ValueError("Agent task role snapshot path mismatch")
    if task.get("phase_start_path") != str(contract.parent / "telemetry" / (identifier + "-start.json")):
        raise ValueError("Agent task phase start path mismatch")
    if not isinstance(task["argv"][0], str) or not Path(task["argv"][0]).is_absolute():
        raise ValueError("Agent executable path must be absolute")
    paths = [root, snapshot_path, Path(task["phase_start_path"])]
    if check_live_role:
        paths += [expected_role, Path(task["argv"][0])]
    runtime_access.guard(contract, paths)
    contract_data, contract_hash = operation_journal.read(contract)
    phase, phase_hash = operation_journal.read(Path(task["phase_start_path"]))
    snapshot, _ = operation_journal.read(snapshot_path)
    if (not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1
            or not isinstance(snapshot.get("content"), str)
            or snapshot.get("sha256") != hashlib.sha256(snapshot["content"].encode()).hexdigest()
            or snapshot["sha256"] != task.get("role_sha256")):
        raise ValueError("Agent role snapshot changed after preparation")
    if (contract_hash != task.get("contract_sha256") or phase_hash != task.get("phase_start_sha256")
            or (check_live_role and operation_journal.file_sha256(expected_role) != task.get("role_sha256"))):
        raise ValueError("Agent task input changed after preparation")
    validate_phase(phase, contract_data, identifier, task.get("role"))
    if (task.get("session_id") is not None and phase.get("slice_id") is None
            and phase.get("phase") in {"review-fix", "gate-fix"}
            and contract_data.get("telemetry_policy", {}).get(
                "agent_plan_gap_required" if phase.get("action") == "plan-gap" else
                "agent_repair_required" if phase.get("phase") == "review-fix" else "agent_gate_repair_required")):
        previous_path = Path(phase.get("previous_state_path", ""))
        runtime_access.guard(contract, [previous_path])
        previous, _ = operation_journal.read(previous_path)
        original_id = previous.get("implementation_phase_id") if isinstance(previous, dict) else None
        if (not isinstance(original_id, str) or original_id == identifier
                or previous.get("original_agent_id") != task["session_id"]
                or (previous.get("current_author_agent_id") or previous.get("original_agent_id")) != task["session_id"]):
            raise ValueError("Resumed repair lacks the original bound author session")
        operation_journal.validate_identifier(original_id)
        original_phase_path = contract.parent / "telemetry" / (original_id + "-start.json")
        runtime_access.guard(contract, [original_phase_path])
        original_phase, _ = operation_journal.read(original_phase_path)
        if (not isinstance(original_phase, dict) or original_phase.get("phase") != "implement"
                or original_phase.get("event") != "phase-start" or original_phase.get("phase_id") != original_id
                or original_phase.get("repo") != phase.get("repo")):
            raise ValueError("Original author operation is not an implementation phase")
        original = load_task(directory, original_id, check_live_role=False)
        if (original.get("role") != "implementer" or original.get("host") != task["host"]
                or original.get("role_sha256") != task.get("role_sha256")):
            raise ValueError("Resumed repair role differs from the original author session")
    if (task.get("session_id") is not None and phase.get("slice_id") is not None
            and (phase.get("phase") == "gate-fix" or
                 phase.get("phase") == "review-fix" and phase.get("action") == "integration-fix")
            and contract_data.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True):
        repo, slice_id = phase.get("repo"), phase["slice_id"]
        runtime_access.state.relative_path(repo)
        runtime_access.state.relative_path(slice_id)
        previous_path = Path(phase.get("previous_state_path", ""))
        first_path = contract.parent / repo / "slices" / slice_id / "state-1.json"
        runtime_access.guard(contract, [previous_path, first_path])
        previous, _ = operation_journal.read(previous_path)
        first, _ = operation_journal.read(first_path)
        original_id = first.get("implementation_phase_id") if isinstance(first, dict) else None
        if (not isinstance(previous, dict) or not isinstance(first, dict)
                or previous.get("repo") != repo or previous.get("slice_id") != slice_id
                or previous.get("author_agent_id") != task["session_id"] or first.get("author_agent_id") != task["session_id"]
                or not isinstance(original_id, str) or original_id == identifier):
            raise ValueError("Resumed slice repair lacks the original bound author session")
        operation_journal.validate_identifier(original_id)
        original_phase_path = contract.parent / "telemetry" / (original_id + "-start.json")
        runtime_access.guard(contract, [original_phase_path])
        original_phase, _ = operation_journal.read(original_phase_path)
        if (not isinstance(original_phase, dict) or original_phase.get("phase") != "implement"
                or original_phase.get("event") != "phase-start" or original_phase.get("phase_id") != original_id
                or original_phase.get("repo") != repo or original_phase.get("slice_id") != slice_id):
            raise ValueError("Original slice author operation is not an implementation phase")
        original = load_task(directory, original_id, check_live_role=False)
        if (original.get("role") != "implementer" or original.get("host") != task["host"]
                or original.get("role_sha256") != task.get("role_sha256")):
            raise ValueError("Resumed slice repair role differs from the original author session")
    if task.get("locks") != phase_locks(contract, contract_data, phase, task.get("role")):
        raise ValueError("Agent task repository locks changed")
    expected = agent_command.command(task["host"], task["argv"][0], root, task.get("role"),
                                     session_id=task.get("session_id"), role_content=snapshot["content"],
                                     writable_paths=writable_directories(contract, contract_data, phase, task.get("role")),
                                     read_only=phase.get("phase") == "matrix-refresh")
    if task["argv"] != expected:
        raise ValueError("Agent task command does not match its role")
    return task


def start(directory, identifier):
    """Launch a prepared role task in a detached worker."""
    task = load_task(directory, identifier)
    executable = task["argv"][0]
    if (not Path(executable).is_file() or not os.access(executable, os.X_OK)):
        observed = operation_journal.inspect(directory, identifier)
        if observed.get("status") == "absent":
            error = FileNotFoundError(2, "Selected host executable is missing or not executable", executable)
            error.phase_id = identifier
            phase, _ = operation_journal.read(Path(task["phase_start_path"]))
            error.repo, error.phase = phase.get("repo"), phase.get("phase")
            error.slice_id = phase.get("slice_id")
            raise error
    return operation_journal.start_worker(directory, identifier, task["argv"], task["cwd"], task["prompt"],
                                          task["locks"], policy_contract=task["contract_path"])


def verified_output(path, expected_sha256):
    with operation_journal.open_regular(path) as handle:
        content = handle.read()
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise ValueError("Agent output changed after process observation")
    return content


def incomplete_response(text):
    """Identify an explicit incomplete result using the phase-status format."""
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        response = json.loads(text)
    except (ValueError, TypeError):
        return None
    if (isinstance(response, dict) and isinstance(response.get("status"), str)
            and response["status"] in {"blocked", "interrupted", "failed"}):
        return response
    return None


def reported_blocker_reason(observation):
    """Return a reason only from an observed completed agent's explicit blocker."""
    if (not isinstance(observation, dict) or not isinstance(observation.get("status"), str)
            or observation["status"] not in {"result", "recovered-result"}):
        return None
    agent = observation.get("agent")
    if not isinstance(agent, dict) or agent.get("status") != "completed" or not isinstance(agent.get("result"), str):
        return None
    try:
        response = incomplete_response(agent["result"])
    except RecursionError:
        return None
    if response and isinstance(response.get("reason"), str) and response["reason"].strip():
        return response["reason"]
    return None


def require_phase_status(observation, status):
    """Check that a claimed phase success has an actual completed agent response."""
    if observation.get("status") == "incomplete-result" and status != "blocked":
        raise ValueError("An incomplete agent response can only close a phase as blocked")
    agent = observation.get("agent")
    if status != "passed":
        return
    if not agent or agent.get("status") != "completed":
        raise ValueError("A successful phase requires a completed identified agent result")
    if incomplete_response(agent["result"]) is not None:
        raise ValueError("Agent reported an incomplete phase")


def artifact_paths(directory, identifier, observation):
    """Return the run-local files that bind a finished or recovered operation."""
    directory = Path(directory)
    names = ["-dispatch.json", "-task.json", "-role.json", "-intent.json", "-stdout", "-stderr"]
    if observation.get("status") in {"recovered-result", "incomplete-result"}:
        names += ["-process.json", "-process-end.json"]
    else:
        names.append("-result.json")
    intent, _ = operation_journal.read(directory / (identifier + "-intent.json"))
    if isinstance(intent, dict) and "worker_binding_sha256" in intent:
        names += ["-worker-request.json", "-worker-binding.json"]
    paths = [directory / (identifier + name) for name in names]
    return [str(path) for path in paths]


def validate_dispatch(task, declaration, start):
    for key in ("id", "host", "argv", "prompt", "session_id", "contract_path", "contract_sha256",
                "role_path", "role_sha256"):
        if not isinstance(declaration, dict) or declaration.get(key) != task.get(key):
            raise ValueError("Agent task differs from its phase dispatch")
    if declaration.get("project_root") != task.get("cwd"):
        raise ValueError("Agent phase project root differs from its task")
    fields = declaration.get("phase_fields")
    if (not isinstance(fields, dict)
            or any(start.get(key) != value for key, value in fields.items()
                   if value is not None and key != "checker_evidence_paths")
            or (fields.get("checker_evidence_paths") is not None and
                (not isinstance(fields["checker_evidence_paths"], list)
                 or sorted(start.get("fix_checker_evidence_hashes", {})) != sorted(fields["checker_evidence_paths"])) )):
        raise ValueError("Agent phase start differs from its dispatch")


def verify_repair_source(task, *, inherited_value=None):
    """Recheck a recorded repair or review source after acquiring repository locks."""
    def contract_value(workflow, path):
        return workflow.contract(str(path)) if inherited_value is None else inherited_value

    def read_policies(contract_path):
        return (runtime_access.state.contract_read_policy(contract_path) if inherited_value is None else
                inherited_value.get("_read_policy", runtime_access.state.read_policy_input(inherited_value)))

    contract_path = Path(task["contract_path"])
    policies = read_policies(contract_path)
    for path in (contract_path, Path(task["phase_start_path"])):
        runtime_access.state.guard_excluded_paths(path, policies, pinned=bool(policies))
    phase, phase_hash = operation_journal.read(Path(task["phase_start_path"]))
    if phase_hash != task["phase_start_sha256"]:
        raise ValueError("Repair phase start changed before dispatch")
    if inherited_value is not None and not (phase.get("slice_id") is None and isinstance(phase.get("repo"), str)
            and (task.get("role"), phase.get("phase")) in {("implementer", "implement"), ("reviewer", "review")}):
        raise ValueError("Inherited source verification requires an initial author or repository reviewer")
    if (task.get("role") == "implementer" and phase.get("phase") == "implement" and phase.get("slice_id") is None
            and isinstance(phase.get("repo"), str) and isinstance(task.get("contract_path"), str)):
        contract_path = Path(task["contract_path"])
        repo = runtime_access.state.relative_path(phase["repo"])
        initial_path = contract_path.parent / repo / "state-1.json"
        runtime_access.guard(contract_path, [initial_path])
        policies = read_policies(contract_path)
        if runtime_access.state.guarded_exists(initial_path, policies):
            initial = operation_journal.read(initial_path)[0]
            if isinstance(initial, dict) and initial.get("git_worktree_inventory_path") is not None:
                if not isinstance(phase.get("author_git_source"), dict):
                    raise ValueError("Git author source observation is missing")
    if (task.get("role") == "implementer" and phase.get("phase") == "implement"
            and phase.get("slice_id") is None and phase.get("author_git_source") is not None):
        contract_path = Path(task["contract_path"])
        spec = importlib.util.spec_from_file_location("ship_git_initial_author_dispatch_workflow",
                                                      Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
        workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workflow)
        value = contract_value(workflow, contract_path)
        workflow.require(workflow.guarded_sha(contract_path, value) == task["contract_sha256"], "Git author contract changed")
        git_author = load("git_initial_author")
        initial = git_author.genesis(contract_path, value, phase["repo"], workflow=workflow)
        workflow.validate_git_worktree_inventory(initial["path"], value, phase["repo"], verify_contents=True)
        git_author.require_current(phase["author_git_source"], contract_path, value, phase["repo"], phase["phase_id"],
                                   workflow=workflow, deadline=operation_journal.autonomous_deadline(str(contract_path)))
        git_author.verify_retry_chain(contract_path, value, phase["repo"], phase, workflow=workflow)
    if task.get("role") == "implementer" and phase.get("repo") is not None:
        contract_path = Path(task["contract_path"])
        repo = runtime_access.state.relative_path(phase["repo"])
        initial_path = contract_path.parent / repo / "state-1.json"
        runtime_access.guard(contract_path, [initial_path])
        policies = read_policies(contract_path)
        initial = (operation_journal.read(initial_path)[0]
                   if runtime_access.state.guarded_exists(initial_path, policies) else None)
        if isinstance(initial, dict) and initial.get("git_slice_baselines_path") is not None:
            spec = importlib.util.spec_from_file_location("ship_git_baseline_dispatch_workflow",
                                                          Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            value = contract_value(workflow, contract_path)
            workflow.require(workflow.guarded_sha(contract_path, value) == task["contract_sha256"],
                             "Author contract changed before baseline validation")
            events = workflow.history(contract_path.parent / repo, value)
            workflow.require(events and events[0][2] == initial, "Git baseline initialization changed")
            path, digest = initial["git_slice_baselines_path"], initial.get("git_slice_baselines_sha256")
            workflow.require(initial.get("artifact_hashes", {}).get(path) == digest, "Git baseline is not sealed")
            descriptor = workflow.guarded_load(initial["autonomy_scope_descriptor_path"], value)
            verify_scope = None
            if phase.get("slice_id") is not None:
                item = workflow.selected_slice(value, repo, phase["slice_id"], value["slice_schedules"][repo]["path"])
                verify_scope = item["write_scope"]
            workflow.validate_git_slice_baselines(contract_path, value, repo, descriptor, initial["slice_source_scope_path"],
                initial["slice_source_scope_sha256"], path, digest, verify_scope=verify_scope,
                deadline=operation_journal.autonomous_deadline(str(contract_path)))
    if task.get("role") == "implementer" and phase.get("phase") == "implement" and phase.get("slice_id") is not None:
        contract_path = Path(task["contract_path"])
        contract, digest = operation_journal.read(contract_path)
        if digest != task["contract_sha256"]:
            raise ValueError("Slice author contract changed before dispatch")
        if contract.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            observation = phase.get("slice_author_source")
            if not isinstance(observation, dict):
                raise ValueError("Slice author source observation is missing")
            spec = importlib.util.spec_from_file_location("ship_slice_author_dispatch_workflow",
                                                          Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            value = workflow.contract(str(contract_path))
            git_record = phase.get("slice_author_git_source")
            if git_record is not None:
                git_author = load("git_initial_slice_author")
                git_author.require_current(git_record, contract_path, value, phase["repo"], phase["slice_id"],
                                           phase["phase_id"], workflow=workflow)
            binding = load("slice_author_binding")
            retry = load("slice_author_retry")
            base = retry.base_identifier(value, phase["repo"], phase["slice_id"], observation["ready_state"],
                                         observation["schedule_sha256"], state=workflow.state)
            match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase["phase_id"])
            allowed = ()
            if match:
                _, prior, reference, _ = retry.validate_chain(contract_path, value, phase["repo"], phase["slice_id"],
                    base, int(match.group(1)), phase["at"], workflow=workflow)
                if phase.get("slice_author_retry") != reference or observation != prior["observation"]:
                    raise ValueError("Slice author retry binding changed")
                allowed = retry.allowed_paths(prior)
                if prior.get("reconciliation") is not None:
                    events = workflow.history(contract_path.parent / phase["repo"], value)
                    ref = prior["reconciliation"]["inventory"]["path"]
                    if events and events[0][2].get("slice_source_scope_path") == ref:
                        current_inventory = load("git_initial_slice_author").inventory.capture(value, phase["repo"], workflow=workflow)
                    else:
                        current_inventory = workflow.capture_non_git_inventory(value, phase["repo"])
                    workflow.state.match_source(current_inventory, prior["reconciliation"]["source"],
                                                workflow.repo_read_excludes(value, phase["repo"]))
            elif phase.get("slice_author_retry") is not None:
                raise ValueError("Unexpected slice author retry binding")
            current = binding.observe(contract_path, value, phase["repo"], phase["slice_id"], workflow=workflow,
                                      allowed_touched=allowed)
            if current != observation:
                raise ValueError("Slice author source changed after phase start")
            return
    if (task.get("role") == "implementer" and phase.get("phase") == "review-fix"
            and phase.get("slice_id") is not None and phase.get("action") == "integration-fix"):
        contract_path = Path(task["contract_path"])
        contract, digest = operation_journal.read(contract_path)
        if digest != task["contract_sha256"]:
            raise ValueError("Slice integration contract changed before dispatch")
        if contract.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            spec = importlib.util.spec_from_file_location("ship_integration_dispatch_workflow",
                Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            value = workflow.contract(str(contract_path))
            checkpoint = workflow.guarded_load(phase["integration_checkpoint_path"], value)
            authority = workflow.guarded_load(checkpoint["authorization_path"], value)
            if authority.get("kind") == "autonomous-slice-plan-gap-v1":
                observation = load("slice_plan_gap_phase").validate_start(contract_path, phase, workflow=workflow)
                retry = load("slice_plan_gap_retry")
                checkpoint_sha = phase["integration_checkpoint_sha256"]
                attempt = retry.attempt_number(phase["phase_id"], checkpoint_sha)
                if attempt:
                    result = load("slice_plan_gap_checkpoint").verify_retry(contract_path, phase["repo"], phase["slice_id"],
                        phase["integration_checkpoint_path"], checkpoint_sha, attempt, phase["at"], workflow=workflow)
                    prior = retry.boundary_path(contract_path, retry.identifier(checkpoint_sha, attempt - 1), value, workflow=workflow)
                    marker = load("agent_repair_retry").reference_marker({"path": str(prior), "sha256": workflow.guarded_sha(prior, value)})
                    if task.get("prompt", "").splitlines().count(marker) != 1:
                        raise ValueError("Slice plan-gap retry lacks its recorded predecessor")
                    names = workflow.source_names(value, phase["repo"])
                    pending = sorted(names.keys(result["chain"]["reconciled"]) - names.keys(result["chain"]["recognized"]))
                    if pending and task["prompt"].splitlines().count(retry.reconciliation_marker(pending)) != 1:
                        raise ValueError("Slice plan-gap retry lacks its reconciliation")
            elif authority.get("kind") == "autonomous-slice-failed-check-v2":
                observation = load("slice_failed_check_phase").validate_start(contract_path, phase, workflow=workflow)
                retry = load("slice_failed_check_retry")
                checkpoint_sha = phase["integration_checkpoint_sha256"]
                attempt = retry.attempt_number(phase["phase_id"], checkpoint_sha)
                if attempt:
                    prior = retry.validate_prior(contract_path, value, phase["repo"], phase["slice_id"],
                        Path(phase["integration_checkpoint_path"]), checkpoint_sha, checkpoint, attempt,
                        workflow=workflow, journal=operation_journal, agent=load("agent_operation"))
                    retry.verify_retry_start(contract_path, value, phase["repo"], phase["slice_id"], phase["phase_id"],
                                             checkpoint_sha, phase, prior, workflow=workflow, live=True)
                    marker, *_ = load("slice_plan_gap_preintent").paths(contract_path, retry.identifier(checkpoint_sha, attempt - 1))
                    reference = load("agent_repair_retry").reference_marker(
                        {"path": str(marker), "sha256": workflow.guarded_sha(marker, value)})
                    if task.get("prompt", "").splitlines().count(reference) != 1:
                        raise ValueError("Failed-check retry lacks its recorded predecessor")
                attribution = workflow.guarded_load(authority["attribution_path"], value)
                task_path = contract_path.parent / "tasks" / (phase["phase_id"] + ".json")
                prefix = load("slice_failed_check_dispatch").bound_prompt(value, phase["repo"], phase["slice_id"],
                    task_path, phase["integration_checkpoint_path"], phase["integration_checkpoint_sha256"],
                    checkpoint, authority, attribution, workflow=workflow)
                history = workflow.history(contract_path.parent / phase["repo"] / "slices" / phase["slice_id"], value)
                if not history or not isinstance(history[0][2].get("implementation_phase_id"), str):
                    raise ValueError("Failed-check original author operation is missing")
                original = load_task(contract_path.parent / "operations", history[0][2]["implementation_phase_id"],
                                     check_live_role=False)
                if (task.get("role") != original.get("role") or task.get("host") != original.get("host")
                        or task.get("role_sha256") != original.get("role_sha256")
                        or task.get("session_id") != checkpoint["author_agent_id"]
                        or not task.get("prompt", "").startswith(prefix)):
                    raise ValueError("Failed-check task differs from the original author or attribution")
            else:
                observation = load("slice_repo_repair_phase").validate(contract_path, phase, workflow=workflow)
            if observation != phase.get("slice_integration_source"):
                raise ValueError("Slice integration source changed after phase start")
    if (task.get("role") == "implementer" and phase.get("phase") == "review-fix"
            and phase.get("slice_id") is not None and phase.get("action") != "integration-fix"):
        contract_path = Path(task["contract_path"])
        contract, digest = operation_journal.read(contract_path)
        if digest != task["contract_sha256"]:
            raise ValueError("Slice repair contract changed before dispatch")
        if contract.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            observation = phase.get("slice_repair_source")
            if not isinstance(observation, dict):
                raise ValueError("Slice repair source observation is missing")
            spec = importlib.util.spec_from_file_location("ship_slice_repair_dispatch_workflow",
                                                          Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            value = workflow.contract(str(contract_path))
            retry = load("slice_repair_retry")
            previous_path = phase.get("previous_state_path")
            previous = workflow.guarded_load(previous_path, value)
            base = retry.base_identifier(previous_path, value, workflow=workflow)
            matched = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase["phase_id"])
            partial = None
            if matched:
                _, _, partial, recovery = retry.validate_chain(contract_path, value, phase["repo"], phase["slice_id"],
                    previous_path, previous, int(matched.group(1)), phase["at"], workflow=workflow)
                if phase.get("repair_recovery_path") != recovery:
                    raise ValueError("Slice repair recovery changed before dispatch")
            current = load("slice_author_binding").observe(contract_path, value, phase["repo"], phase["slice_id"],
                workflow=workflow, repair_state=previous_path, partial_source=partial)
            if current != observation:
                raise ValueError("Slice repair source changed after phase start")
    if task.get("role") == "implementer" and phase.get("phase") == "gate-fix" and phase.get("slice_id") is not None:
        contract_path = Path(task["contract_path"])
        contract, digest = operation_journal.read(contract_path)
        if digest != task["contract_sha256"]:
            raise ValueError("Slice gate repair contract changed before dispatch")
        if contract.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            observation = phase.get("slice_repair_source")
            if not isinstance(observation, dict) or not isinstance(observation.get("gate_failure"), dict):
                raise ValueError("Slice gate repair source observation is missing")
            spec = importlib.util.spec_from_file_location("ship_slice_gate_dispatch_workflow",
                Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            value = workflow.contract(str(contract_path))
            workflow.validate_history(str(contract_path), phase["repo"])
            events = workflow.history(contract_path.parent / phase["repo"], value)
            if (not events or str(events[-1][1]) != phase.get("gate_reservation_state_path")
                    or workflow.guarded_sha(events[-1][1], value) != phase.get("gate_reservation_state_sha256")):
                raise ValueError("Slice gate reservation changed before dispatch")
            base = "auto-slice-gate-fix-" + phase["gate_reservation_state_sha256"]
            match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase["phase_id"])
            if phase["phase_id"] != base and match is None:
                raise ValueError("Slice gate repair phase differs from its reservation")
            partial, recovery, allowed = None, None, ()
            if match:
                previous = workflow.guarded_load(phase["previous_state_path"], value)
                _, _, partial, recovery, allowed, _, report = load("slice_gate_retry").validate_chain(contract_path, value, phase["repo"], phase["slice_id"],
                    phase["previous_state_path"], previous, phase["gate_reservation_state_path"],
                    int(match.group(1)), phase["at"], workflow=workflow)
                if report is not None:
                    current_inventory = workflow.capture_non_git_inventory(value, phase["repo"])
                    workflow.state.match_source(current_inventory, report["report"]["source"], workflow.repo_read_excludes(value, phase["repo"]))
            if phase.get("repair_recovery_path") != recovery:
                raise ValueError("Slice gate repair recovery changed before dispatch")
            current = load("slice_author_binding").observe(contract_path, value, phase["repo"], phase["slice_id"],
                workflow=workflow, repair_state=phase.get("previous_state_path"), gate_failure=observation["gate_failure"],
                partial_source=partial, allowed_touched=allowed)
            if current != observation:
                raise ValueError("Slice gate repair source changed after phase start")
    review = phase.get("review_source_policy") == "bound"
    source = phase.get("review_source") if review else phase.get("repair_source")
    if source is None:
        if review:
            raise ValueError("Review phase has no source observation")
        if task.get("role") == "implementer" and phase.get("repo") is not None:
            contract, digest = operation_journal.read(Path(task["contract_path"]))
            if digest != task["contract_sha256"]:
                raise ValueError("Repair contract changed before dispatch")
            if (contract.get("telemetry_policy", {}).get("agent_handoff_binding_required")
                    and any(item.get("consumer") == phase["repo"] for item in contract.get("repo_handoffs", []))):
                raise ValueError("Consumer implementer phase has no source observation")
        return
    if not isinstance(source, dict):
        raise ValueError("Invalid repair source observation")
    contract_path = Path(task["contract_path"])
    contract, contract_hash = operation_journal.read(contract_path)
    if contract_hash != task["contract_sha256"] or source.get("contract_sha256") != contract_hash:
        raise ValueError("Repair contract changed before dispatch")
    previous_path = Path(phase.get("previous_state_path", ""))
    if not previous_path.is_absolute() or not previous_path.is_relative_to(contract_path.parent):
        raise ValueError("Repair predecessor must be inside the run")
    runtime_access.guard(contract_path, [previous_path])
    policies = read_policies(contract_path)
    runtime_access.state.guard_excluded_paths(previous_path, policies, pinned=bool(policies))
    previous, previous_hash = operation_journal.read(previous_path)
    if not isinstance(previous, dict) or previous_hash != phase.get("previous_state_sha256"):
        raise ValueError("Repair predecessor changed before dispatch")
    reviewer_retry = (re.fullmatch(re.escape("auto-review-" + previous_hash) + r"-retry-([1-9][0-9]*)", phase.get("phase_id", ""))
                      if task.get("role") == "reviewer" and phase.get("phase") == "review" and phase.get("slice_id") is None
                      else None)
    if reviewer_retry and int(reviewer_retry.group(1)) > (contract.get("autonomy") or {}).get("technical_retries", 0):
        value = contract if inherited_value is None else inherited_value
        def guard_recovery(path, _value):
            runtime_access.guard(contract_path, [path])
            policies = read_policies(contract_path)
            runtime_access.state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
        guard_recovery(Path(__file__).with_name("reviewer_recovery_proof.py"), value)
        load("reviewer_recovery_proof").require_chain(contract_path, value, phase["repo"], previous_hash,
            phase["phase_id"], phase["at"], timestamp=runtime_access.state.timestamp, require=runtime_access.state.require,
            guard_path=guard_recovery, live=True)
    if review and source.get("state_sha256") != previous_hash:
        raise ValueError("Review source does not bind its predecessor")
    manifest = source.get("manifest")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError("Repair phase has no source observation")
    scope = set(manifest["files"]) | set(previous.get("scope", previous.get("touched", [])))
    scope.update(previous.get("source_scope", []))
    repo = phase["repo"]
    root = contract["repo_paths"][repo]
    state = runtime_access.state
    policies = state.read_policy_input(contract) if inherited_value is None else read_policies(contract_path)
    slice_id = phase.get("slice_id")
    marker = Path(root) / ".git"
    state.guard_excluded_paths(marker, policies, pinned=bool(policies))
    if slice_id is not None and not review and not state.guarded_exists(marker, policies):
        spec = importlib.util.spec_from_file_location("ship_repair_workflow",
                                                      Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
        workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workflow)
        scope.update(workflow.slice_capture_paths(contract, repo, source["scope_coverage"]))
    current = state.capture(root, sorted(scope), previous.get("excludes", []),
                            contract.get("read_excludes", {}).get(repo, []), policies=policies)
    if not state.same_source(current, manifest, contract.get("read_excludes", {}).get(repo, [])):
        label = "Review" if review else "Implementation" if phase.get("phase") == "implement" else "Repair"
        raise ValueError(label + " source changed after phase start")
    if task.get("role") == "implementer" and phase.get("phase") in {"review-fix", "gate-fix"} and slice_id is None:
        initial_path = contract_path.parent / repo / "state-1.json"
        runtime_access.guard(contract_path, [initial_path])
        if state.guarded_exists(initial_path, policies):
            initial = operation_journal.read(initial_path)[0]
            if isinstance(initial, dict) and initial.get("git_worktree_inventory_path") is not None:
                spec = importlib.util.spec_from_file_location("ship_git_repair_dispatch_workflow",
                    Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
                workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(workflow)
                value = workflow.contract(str(contract_path))
                git_author = load("git_initial_author")
                recorded = git_author.last_recorded_source(contract_path, value, repo, workflow=workflow)
                full = git_author.inventory.capture(root, contract_path.parent, value, repo, workflow=workflow,
                                                    deadline=operation_journal.autonomous_deadline(str(contract_path)))
                decision = None
                reference = source.get("review_repair_retry")
                if reference is not None:
                    if (not isinstance(reference, dict) or set(reference) != {"path", "sha256"}
                            or workflow.guarded_sha(reference["path"], value) != reference["sha256"]):
                        raise ValueError("Git repair retry reference changed")
                    decision = workflow.guarded_load(reference["path"], value)
                git_author.require_repair_predecessor(recorded, full, state=state,
                    read_excludes=workflow.repo_read_excludes(value, repo), require=workflow.require, decision=decision)
                if phase.get("writer_git_source") is not None:
                    expected = git_author.verify(phase["writer_git_source"], contract_path, value, repo, phase["phase_id"],
                                                 workflow=workflow, deadline=operation_journal.autonomous_deadline(str(contract_path)))
                    workflow.require(state.same_source(expected, full, workflow.repo_read_excludes(value, repo)),
                                     "Git repair source changed after phase start")
    static_dependency = (phase.get("phase") == "static-check" and slice_id is not None
                         and phase.get("integration_checkpoint_path") is not None)
    if (review and phase.get("phase") != "static-check" and slice_id is not None
            and previous.get("pre_review_source_manifest")):
        spec = importlib.util.spec_from_file_location("ship_slice_review_source_workflow",
                                                      Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
        slice_workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(slice_workflow)
        value = slice_workflow.contract(str(contract_path))
        path = previous["pre_review_source_manifest"]
        if previous.get("artifact_hashes", {}).get(path) != slice_workflow.guarded_sha(path, value):
            raise ValueError("Slice pre-review source seal changed")
        events = slice_workflow.history(contract_path.parent / repo, value)
        if not events or events[0][2].get("status") != "initialized":
            raise ValueError("Slice review requires initialized repository scope")
        initial = events[0][2]
        slice_workflow.fresh(value, repo, path, sorted(set(previous.get("touched", [])) | set(initial.get("source_scope", []))),
                             initial.get("excludes", []))
    if (task.get("role") == "plan-checker" and phase.get("phase") == "checker"
            and contract.get("telemetry_policy", {}).get("cross_repo_checker_binding_required")):
        cross = load("cross_repo_observation")
        if cross.required(contract, repo):
            spec = importlib.util.spec_from_file_location("ship_cross_checker_source_workflow",
                                                          Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
            cross_workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cross_workflow)
            value = cross_workflow.contract(str(contract_path))
            observed = cross.observe(contract_path, value, repo, workflow=cross_workflow)
        else:
            observed = {"schema_version": 1, "owner": repo, "dependencies": []}
        if observed != phase.get("cross_repo_observation"):
            raise ValueError("Cross-repository checker source changed after phase start")
    handoff_repair = (task.get("role") == "implementer" and phase.get("phase") in {"review-fix", "gate-fix"}
                      and slice_id is None and contract.get("telemetry_policy", {}).get("agent_handoff_binding_required")
                      and any(item.get("consumer") == repo for item in contract.get("repo_handoffs", [])))
    gate_author = (task.get("role") == "implementer" and phase.get("phase") == "gate-fix" and slice_id is None
                   and phase.get("phase_id", "").startswith("auto-gate-repair-"))
    if review or (phase.get("phase") == "implement" and slice_id is None) or handoff_repair or gate_author:
        spec = importlib.util.spec_from_file_location("ship_review_state_workflow",
                                                      Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py")
        workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workflow)
        value = contract_value(workflow, contract_path)
        directory = contract_path.parent / repo
        if slice_id is not None:
            directory = directory / "slices" / slice_id
        events = workflow.history(directory, value)
        if (not events or str(events[-1][1]) != str(previous_path)
                or workflow.guarded_sha(events[-1][1], value) != previous_hash):
            raise ValueError(("Review" if review else "Implementation") + " state changed after phase start")
        if static_dependency:
            checkpoint = phase["integration_checkpoint_path"]
            digest = phase.get("integration_checkpoint_sha256")
            runtime_access.guard(contract_path, [Path(checkpoint)])
            saved = load("autonomous_slice_checks").integration_checkpoint(contract_path, value, repo, slice_id,
                                                                             checkpoint, digest)
            if (saved.get("mode") != "dependency-recheck" or saved.get("previous_state_path") != str(previous_path)
                    or saved.get("previous_state_sha256") != previous_hash):
                raise ValueError("Static dependency checkpoint changed before dispatch")
            prefix = load("agent_phase").static_check_prefix(value, repo, "pre-review", slice_id, previous_path, previous,
                                                              {"path": checkpoint, "sha256": digest})
            if not task.get("prompt", "").startswith(prefix):
                raise ValueError("Static dependency task does not bind its checkpoint")
        if gate_author:
            identifier = phase["phase_id"]
            base = "auto-gate-repair-" + previous_hash
            matched = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier)
            if matched is None:
                raise ValueError("Gate author does not bind its predecessor")
            attempt = int(matched.group(1)) if matched.group(1) else 0
            if attempt > value.get("autonomy", {}).get("technical_retries", 0):
                raise ValueError("Gate author retry budget exceeded")
            plan_path = contract_path.parent / repo / "author" / identifier / "gate-repair-plan.json"
            runtime_access.guard(contract_path, [plan_path])
            plan = workflow.guarded_load(plan_path, value)
            failures = plan.get("failures") if isinstance(plan, dict) else None
            if (not isinstance(failures, list) or not failures
                    or plan.get("state_path") != str(previous_path) or plan.get("state_sha256") != previous_hash):
                raise ValueError("Gate author plan does not bind the predecessor")
            task_path = contract_path.parent / "tasks" / (identifier + ".json")
            prefix = load("agent_repair_result").bound_gate_prompt(value, repo, previous_path, previous, task_path,
                                                                    phase.get("capsule_path"), failures)
            if not task.get("prompt", "").startswith(prefix):
                raise ValueError("Gate author prompt does not bind its failures")
            gate_repair = load("autonomous_gate_repair")
            author_ids = [base if number == 0 else base + "-retry-" + str(number)
                          for number in range(attempt)]
            prior_dispatched = any(gate_repair.gate_author_dispatched(
                contract_path, value, repo, previous_path, previous, plan, plan.get("prior_capsule"), author_id)
                for author_id in author_ids)
            for failure in failures:
                path = failure.get("path") if isinstance(failure, dict) else None
                if not isinstance(path, str) or workflow.guarded_sha(path, value) != failure.get("sha256"):
                    raise ValueError("Gate author failure evidence changed")
                (workflow.sealed_gate_failure_proof if prior_dispatched else workflow.gate_failure_proof)(
                    value, repo, path, previous)
        if (phase.get("phase") == "implement" and slice_id is None
                and value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
                and any(item.get("consumer") == repo for item in value.get("repo_handoffs", []))):
            binding = workflow.repo_handoffs.validate_capture(value, repo, previous_path, previous,
                workflow=workflow, journal=operation_journal, current=True, as_of=phase["at"])
            reference = {"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]}
            marker = workflow.repo_handoffs.reference_marker(reference)
            if task["prompt"].splitlines().count(marker) != 1:
                raise ValueError("Implementer task does not bind the recorded producer handoff")
        if handoff_repair:
            reference = workflow.repo_handoffs.repair_reference(value, repo, workflow=workflow, journal=operation_journal)
            marker = workflow.repo_handoffs.reference_marker(reference)
            if task["prompt"].splitlines().count(marker) != 1:
                raise ValueError("Repair task does not bind the recorded producer handoff")


def inspect(directory, identifier, *, recorded_end=None, read_policy=None, expected_task=None, evidence_loader=None):
    """Return the identified result; sealed history may be read during observer contention."""
    if read_policy is not None:
        operation_journal.validate_identifier(identifier)
        policies = read_policy({})
        root = Path(directory).parent
        paths = [root / "contract.json", root / "telemetry" / (identifier + "-start.json"),
                 root / "telemetry" / (identifier + "-end.json"),
                 *(Path(directory) / (identifier + suffix) for suffix in
                   (".lock", "-task.json", "-role.json", "-dispatch.json", "-intent.json", "-result.json",
                    "-process.json", "-process-end.json", "-stdout", "-stderr"))]
        for path in paths:
            runtime_access.state.guard_excluded_paths(path, policies, pinned=bool(policies))
    task = load_task(directory, identifier, check_live_role=False, expected_task=expected_task)
    runtime_access.guard(task["contract_path"], [*operation_journal.operation_paths(directory, identifier),
                         Path(directory) / (identifier + "-process.json"),
                         Path(directory) / (identifier + "-process-end.json")])
    record = (operation_journal.inspect(directory, identifier) if recorded_end is not None
              else operation_journal.inspect_current(directory, identifier))
    if record.get("binding_status") == "unverified":
        return record
    if record.get("status") == "running" and recorded_end is not None:
        contract_path = Path(task["contract_path"])
        end_path = contract_path.parent / "telemetry" / (identifier + "-end.json")
        runtime_access.guard(contract_path, [end_path])
        stored_end, _ = operation_journal.read(end_path)
        if (not isinstance(recorded_end, dict) or stored_end != recorded_end
                or recorded_end.get("event") != "phase-end" or recorded_end.get("phase_id") != identifier
                or recorded_end.get("status") not in {"passed", "failed", "blocked", "interrupted"}
                or recorded_end.get("start_sha256") != task["phase_start_sha256"]):
            raise ValueError("Recorded agent phase end does not bind its task")
        contract_data, _ = operation_journal.read(contract_path)
        evidence = evidence_loader() if evidence_loader is not None else load("agent_operation_evidence")
        sealed = evidence.sealed_paths(contract_path, contract_data, recorded_end, state=runtime_access.state,
                                       read_policy=read_policy or runtime_access.state.read_policy_input,
                                       require=runtime_access.state.require)
        if not sealed:
            raise ValueError("Recorded agent phase has no sealed operation evidence")
        with operation_journal.open_directory(directory) as parent:
            record = operation_journal._inspect_at(parent, identifier)
        if not (record.get("status") == "finished" or
                (record.get("status") == "uncertain" and record.get("process", {}).get("status") == "exited")):
            raise ValueError("Recorded agent phase lacks a completed operation")
        hashes = recorded_end["agent_operation_artifact_hashes"]
        def sealed_hash(suffix):
            return hashes[str(Path(directory) / (identifier + suffix))]
        task_bytes = (json.dumps(task, sort_keys=True, ensure_ascii=True) + "\n").encode()
        if hashlib.sha256(task_bytes).hexdigest() != sealed_hash("-task.json"):
            raise ValueError("Recorded agent task changed during inspection")
        intent_bytes = (json.dumps(record["intent"], sort_keys=True, ensure_ascii=True) + "\n").encode()
        if hashlib.sha256(intent_bytes).hexdigest() != sealed_hash("-intent.json"):
            raise ValueError("Recorded agent intent changed during inspection")
        if record["status"] == "finished":
            result = record["result"]
            result_bytes = (json.dumps(result, sort_keys=True, ensure_ascii=True) + "\n").encode()
            if (hashlib.sha256(result_bytes).hexdigest() != sealed_hash("-result.json")
                    or result.get("intent_sha256") != sealed_hash("-intent.json")
                    or result.get("stdout_sha256") != sealed_hash("-stdout")
                    or result.get("stderr_sha256") != sealed_hash("-stderr")):
                raise ValueError("Recorded agent result changed during inspection")
        else:
            process, process_sha = operation_journal.read(Path(directory) / (identifier + "-process.json"))
            process_end, end_sha = operation_journal.read(Path(directory) / (identifier + "-process-end.json"))
            observed = record["process"]
            if (process_sha != sealed_hash("-process.json") or end_sha != sealed_hash("-process-end.json")
                    or process.get("intent_sha256") != sealed_hash("-intent.json")
                    or process_end.get("start_sha256") != process_sha
                    or observed.get("group") != process.get("group") or process_end.get("group") != process.get("group")
                    or process_end.get("stdout_sha256") != sealed_hash("-stdout")
                    or process_end.get("stderr_sha256") != sealed_hash("-stderr")
                    or observed.get("stdout_sha256") != sealed_hash("-stdout")
                    or observed.get("stderr_sha256") != sealed_hash("-stderr")
                    or any(observed.get(key) != process_end.get(key)
                           for key in ("deadline_expired", "forced_kill"))):
                raise ValueError("Recorded agent process changed during inspection")
    if record.get("intent"):
        intent = record["intent"]
        prompt_sha256 = hashlib.sha256(task["prompt"].encode()).hexdigest()
        if (intent.get("argv") != task["argv"] or intent.get("cwd") != task["cwd"]
                or intent.get("stdin_sha256") != prompt_sha256 or intent.get("locks") != task["locks"]
                or intent.get("policy_contract") != task["contract_path"]):
            raise ValueError("Agent operation differs from its prepared task")
    if record["status"] == "uncertain" and record.get("process", {}).get("status") == "exited":
        process = record["process"]
        if not process.get("stdout_sha256") or not process.get("stderr_sha256"):
            return record
        _, _, stdout, stderr = operation_journal.operation_paths(directory, identifier)
        parser = agent_result.codex_result if task["host"] == "codex" else agent_result.claude_result
        observed_session = None
        try:
            output = verified_output(stdout, process["stdout_sha256"]).decode("utf-8")
            verified_output(stderr, process["stderr_sha256"])
            observed_session = agent_result.observed_session(task["host"], output)
            if task["session_id"] is not None and observed_session is not None and observed_session != task["session_id"]:
                raise ValueError("Agent output belongs to a different resumed session")
        except (ValueError, UnicodeError, OSError) as error:
            return {**record, "session_id": observed_session, "recovery_error": str(error)}
        try:
            agent = parser(output)
            if task["session_id"] is not None and agent["session_id"] != task["session_id"]:
                raise ValueError("Agent result belongs to a different resumed session")
        except (ValueError, UnicodeError, OSError) as error:
            return {"status": "incomplete-result", "process": {**process, "exit_code": None},
                    "session_id": observed_session, "error": str(error)}
        return {"status": "recovered-result", "agent": agent, "process": {**process, "exit_code": None}}
    if record["status"] != "finished":
        return record
    process = record["result"]
    _, _, stdout, _ = operation_journal.operation_paths(directory, identifier)
    parser = agent_result.codex_result if task["host"] == "codex" else agent_result.claude_result
    observed_session = None
    try:
        output = verified_output(stdout, process["stdout_sha256"]).decode("utf-8")
        observed_session = agent_result.observed_session(task["host"], output)
        if task["session_id"] is not None and observed_session is not None and observed_session != task["session_id"]:
            raise ValueError("Agent output belongs to a different resumed session")
        if process["exit_code"] != 0:
            return {"status": "process-failed", "process": process, "session_id": observed_session}
        result = parser(output)
        if task["session_id"] is not None and result["session_id"] != task["session_id"]:
            raise ValueError("Agent result belongs to a different resumed session")
    except (ValueError, UnicodeError, OSError) as error:
        return {"status": "invalid-result", "error": str(error), "process": process,
                "session_id": observed_session}
    return {"status": "result", "agent": result, "process": process}

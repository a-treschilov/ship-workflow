"""Retire check workers that failed before publishing an operation intent."""

import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_preintent_retirement", Path(__file__).with_name("preintent_retirement.py"))
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)


def paths(contract, identifier):
    root = Path(contract).parent
    operations = root / "operations"
    return (operations / (identifier + "-gate-retry.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-gate-task.json"), operations / (identifier + "-worker-request.json"),
            root / "telemetry" / (identifier + "-start.json"))


def guard_inspection(contract, value, identifier, *, workflow):
    operations = Path(contract).parent / "operations"
    for suffix in (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"):
        workflow.guard_path(operations / (identifier + suffix), value)


def decision(contract, value, repo, identifier, state_hash, *, workflow, journal, slice_id=None, live=True):
    phase = "pre-review" if identifier.startswith(("auto-pre-review-", "auto-slice-pre-review-")) else "preflight"
    return decision_for(contract, value, repo, identifier, state_hash, paths(contract, identifier), phase,
                        workflow=workflow, journal=journal, slice_id=slice_id, live=live)


def decision_for(contract, value, repo, identifier, state_hash, artifact_paths, phase, *, workflow, journal, slice_id=None, live=True):
    marker, diagnostic, task_path, launch_path, *start_paths = artifact_paths
    for path in artifact_paths:
        workflow.guard_path(path, value)
    task, _ = journal.read(task_path)
    launch, _ = journal.read(launch_path)
    if (not isinstance(task, dict) or task.get("id") != identifier or task.get("contract_path") != str(contract)
            or task.get("state_sha256") != state_hash or task.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(task.get("state_path"), str)):
        raise ValueError("Check retry does not bind its source state")
    if phase is not None:
        if len(start_paths) != 1:
            raise ValueError("Check retry has no phase start")
        start, _ = journal.read(start_paths[0])
        if (not isinstance(start, dict) or start.get("phase_id") != identifier or start.get("phase") != phase
                or start.get("event") != "phase-start" or start.get("repo") != repo
                or start.get("slice_id") != slice_id
                or start.get("run_id") != value["run_id"] or start.get("workflow") != value["workflow"]):
            raise ValueError("Check retry does not bind its phase")
    elif start_paths:
        raise ValueError("Unexpected check retry phase start")
    state_path = Path(task["state_path"])
    expected_dir = Path(contract).parent / repo
    if slice_id is not None:
        expected_dir = expected_dir / "slices" / slice_id
        if task.get("repo") != repo or task.get("slice_id") != slice_id:
            raise ValueError("Slice check retry task identifies a different slice")
    if not state_path.is_absolute() or state_path.parent != expected_dir:
        raise ValueError("Check retry state is outside its repository history")
    workflow.guard_path(state_path, value)
    if workflow.guarded_sha(state_path, value) != state_hash:
        raise ValueError("Check retry state changed")
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": None, "locks": task["locks"], "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()),
                                         expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Check worker launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Check worker has no failure diagnostic")
    result = {"schema_version": 1, "phase_id": identifier, "state_sha256": state_hash,
            "task_sha256": journal.file_sha256(task_path), "launch_sha256": journal.file_sha256(launch_path),
            "diagnostic_sha256": journal.file_sha256(diagnostic)}
    if "worker_lock_sha256" in launch:
        result["worker_lock_sha256"] = launch["worker_lock_sha256"]
    if start_paths:
        result["start_sha256"] = journal.file_sha256(start_paths[0])
    return result


def record(contract, value, repo, identifier, state_hash, *, workflow, journal, slice_id=None):
    marker, *_ = paths(contract, identifier)
    if identifier.startswith("auto-preflight-"):
        launch_path = paths(contract, identifier)[3]
        launch = workflow.guarded_load(launch_path, value)
        has_identity = isinstance(launch, dict) and "worker_lock_sha256" in launch
        def verify_locked(parent, descriptor):
            if workflow.guarded_load(launch_path, value) != launch:
                raise ValueError("Preflight worker launch changed during retirement")
            if has_identity:
                binding = workflow.state.controller_binding.current()
                journal.verify_worker_lock(parent, launch_path.parent, identifier, descriptor,
                                           launch["worker_lock_sha256"], binding)
        return retirement.record(contract, value, identifier, marker,
            lambda: decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal,
                             slice_id=slice_id),
            workflow=workflow, journal=journal, verify_locked=verify_locked, require_existing_lock=has_identity)
    return retirement.record(contract, value, identifier, marker,
        lambda: decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal,
                         slice_id=slice_id),
        workflow=workflow, journal=journal)


def validate(contract, value, repo, identifier, state_hash, *, workflow, journal, live=True, slice_id=None):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    stored, _ = journal.read(marker)
    if stored != decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal,
                          slice_id=slice_id, live=live):
        raise ValueError("Preflight worker retry evidence changed")
    if live:
        guard_inspection(contract, value, identifier, workflow=workflow)
        launch = workflow.guarded_load(paths(contract, identifier)[3], value)
        observation = (journal.inspect_current(Path(contract).parent / "operations", identifier)
                       if isinstance(launch, dict) and "worker_lock_sha256" in launch
                       else journal.inspect(Path(contract).parent / "operations", identifier))
        status = observation.get("status")
        if status == "running":
            raise BlockingIOError("Preflight worker lock is busy")
        if status != "absent":
            raise ValueError("Preflight worker is not confirmed absent")
    result = list(map(str, paths(contract, identifier)))
    launch_path = paths(contract, identifier)[3]
    launch = workflow.guarded_load(launch_path, value)
    if isinstance(launch, dict) and "worker_binding_sha256" in launch:
        binding = Path(contract).parent / "operations" / (identifier + "-worker-binding.json")
        workflow.guard_path(binding, value)
        result.append(str(binding))
    if isinstance(launch, dict) and "worker_lock_sha256" in launch:
        lock_record = Path(contract).parent / "operations" / (identifier + "-worker-lock.json")
        workflow.guard_path(lock_record, value)
        result.append(str(lock_record))
    return result

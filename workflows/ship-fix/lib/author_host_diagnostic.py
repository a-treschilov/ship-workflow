"""Diagnose the executable of a retired initial author or reviewer launch."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import stat


def executable_condition(path, *, workflow, value):
    """Return the observed executable condition, or None if it changed while observed."""
    resolved = workflow.guarded_resolve(path, value)
    try:
        with workflow.state.open_directory(resolved.parent) as parent:
            try:
                before = os.stat(resolved.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return "missing"
            if not stat.S_ISREG(before.st_mode):
                return "not-a-regular-file"
            accessible = os.access(resolved.name, os.X_OK, dir_fd=parent, follow_symlinks=False)
            after = os.stat(resolved.name, dir_fd=parent, follow_symlinks=False)
            identity = lambda item: (item.st_dev, item.st_ino, item.st_mode, item.st_ctime_ns)
            return ("available" if accessible else "not-executable") if identity(before) == identity(after) else None
    except FileNotFoundError:
        return "missing"


def observe(contract, value, repo, state_path, phase_id, *, workflow, journal, runtime, agent, preintent,
            readonly=False):
    """Report a live observation bound to existing retirement evidence, without authorizing a retry."""
    contract, state_path = Path(contract), Path(state_path)
    operations = contract.parent / "operations"
    marker, _, task_path, *_ = preintent.paths(contract, phase_id)
    runtime.guard(contract, [operations, state_path, marker, task_path])
    runtime.guard(contract, [Path("/tmp"), Path("/tmp") / ("ship-workflow-locks-" + str(os.getuid()))])
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [Path(lock["path"]) for lock in locks])
    deadline = journal.autonomous_deadline(str(contract))
    wait_until = datetime.now(timezone.utc) + timedelta(seconds=1)
    if deadline is not None:
        wait_until = min(wait_until, deadline)
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=wait_until.isoformat()):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo, nonblocking=True):
            current = workflow.contract(str(contract))
            workflow.require(current == value, "Contract changed before host observation")
            rows = workflow.history(contract.parent / repo, value)
            expected_status = "pre-review-passed" if readonly else "ready"
            workflow.require(rows and rows[-1][1] == state_path and rows[-1][2].get("status") == expected_status,
                             "Agent state changed before host observation")
            if readonly:
                preintent.validate(contract, value, repo, phase_id, workflow.guarded_sha(state_path, value),
                                   workflow=workflow, journal=journal, agent=agent)
                paths = list(map(str, preintent.paths(contract, phase_id)))
            else:
                paths = preintent.validate(contract, value, repo, phase_id, state_path, workflow=workflow,
                                           journal=journal, agent=agent)
            decision = workflow.guarded_load(marker, value)
            task = agent.load_task(operations, phase_id, check_live_role=False)
            recorded_task, task_sha = journal.read(task_path)
            workflow.require(recorded_task == task and task_sha == decision.get("task_sha256"),
                             "Retired author task changed before host observation")
            executable = Path(task["argv"][0])
            runtime.guard(contract, [executable])
            agent.verify_repair_source(task)
            condition = executable_condition(executable, workflow=workflow, value=value)
            if condition is None:
                return None
            return {"status": "observed", "retirement_evidence": {"path": str(marker),
                    "sha256": workflow.guarded_sha(marker, value)}, "condition": condition,
                    "executable": str(executable), "observed_at": journal.now(), "evidence_paths": paths}

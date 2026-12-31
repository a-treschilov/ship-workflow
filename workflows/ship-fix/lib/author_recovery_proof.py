"""Validate a successful host correction against the shared recovery ledger."""

import importlib.util
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace


def load(name, path=None):
    source = path or Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location("ship_author_recovery_proof_" + name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def successful(contract, value, repo, state_sha, phase_id, *, live, guard_path, locks_held=False):
    """Return the sealed correction and completion time, or None when none exists."""
    contract = Path(contract)
    library = Path(__file__).parent
    for name in ("agent_operation", "module_loader", "agent_command", "agent_result", "operation_journal",
                 "runtime_access", "descriptor_paths", "repository_locks", "repo_handoffs", "process_guard", "recovery_ledger",
                 "recovery_probe"):
        guard_path(library / (name + ".py"), value)
    guard_path(library.parent / "scripts" / "ship_state.py", value)
    agent = load("agent_operation")
    state = agent.runtime_access.state
    policies = value.get("_read_policy", state.read_policy_input(value))
    source = Path(__file__).absolute().parent.parent / "scripts" / "ship_workflow.py"
    state.guard_excluded_paths(source, policies, pinned=bool(policies))
    workflow = load("workflow", source)
    def guard(_contract, paths):
        for path in (contract, *paths):
            state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
    runtime = SimpleNamespace(guard=guard, state=state)

    class GuardedJournal:
        def __getattr__(self, name):
            return getattr(agent.operation_journal, name)

        def read(self, path):
            guard(contract, [Path(path)])
            content = workflow.guarded_bytes(path, value)
            return json.loads(content), hashlib.sha256(content).hexdigest()

        def file_sha256(self, path):
            guard(contract, [Path(path)])
            return workflow.guarded_sha(path, value)

        def open_regular(self, path):
            guard(contract, [Path(path)])
            return state.capture_open(workflow.guarded_resolve(path, value))

        def inspect(self, directory, identifier):
            agent.operation_journal.validate_identifier(identifier)
            guard(contract, [Path(directory), *(Path(directory) / (identifier + suffix) for suffix in
                (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))])
            return agent.operation_journal.inspect(directory, identifier)

        def autonomous_deadline(self, policy_contract):
            run = contract.parent / "run.json"
            operations = contract.parent / "operations"
            binding_path = operations / "scheduler-start.json"
            scheduler = operations / "scheduler.lock"
            supervisor = operations / "supervisor-config.json"
            guard(contract, [run, operations, binding_path, scheduler, supervisor])
            if not workflow.guarded_exists(binding_path, value):
                if workflow.guarded_exists(scheduler, value) or workflow.guarded_exists(supervisor, value):
                    raise ValueError("Autonomous deadline binding is missing")
                return None
            data, contract_hash = self.read(contract)
            run_data, run_hash = self.read(run)
            binding, _ = self.read(binding_path)
            policy = data.get("autonomy") if isinstance(data, dict) else None
            if not isinstance(policy, dict) or type(policy.get("deadline_seconds")) is not int or policy["deadline_seconds"] <= 0:
                raise ValueError("Invalid autonomous deadline policy")
            started = datetime.fromisoformat(run_data["started_at"].replace("Z", "+00:00"))
            if started.tzinfo is None or started.utcoffset() is None:
                raise ValueError("Invalid autonomous run start")
            deadline = started + timedelta(seconds=policy["deadline_seconds"])
            if data.get("autonomy_deadline_at") is not None:
                bound = self.parse_deadline(data["autonomy_deadline_at"])
                if bound is None:
                    raise ValueError("Invalid autonomous deadline")
                deadline = min(deadline, bound)
            expected = {"schema_version": 1, "run_id": data.get("run_id"), "contract_path": str(contract),
                        "contract_sha256": contract_hash, "run_sha256": run_hash, "started_at": run_data["started_at"],
                        "deadline_at": deadline.isoformat()}
            if binding != expected:
                raise ValueError("Autonomous deadline binding changed")
            return deadline

    journal = GuardedJournal()
    ledger = load("recovery_ledger")
    result = ledger.successful(contract, value, repo, state_sha, phase_id, workflow=workflow,
                               journal=journal, runtime=runtime, live=live, locks_held=locks_held)
    if result is None:
        return None
    outcome = workflow.guarded_load(result["result_path"], value)
    observation = workflow.guarded_load(outcome["after_path"], value)
    operation = observation.get("operation")
    agent.operation_journal.validate_identifier(operation)
    path = contract.parent / "operations" / (operation + "-result.json")
    runtime.guard(contract, [path])
    finished = workflow.guarded_load(path, value).get("finished_at")
    workflow.timestamp(finished)
    return {**result, "finished_at": finished}

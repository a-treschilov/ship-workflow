"""Exercise internal bound recovery APIs from a separate supervising-host process.

This test fixture is not an installed CLI or a policy-safe entry point.
"""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv):
    action, bootstrap_dir, contract_text, digest, repositories_json, policy_json, *arguments = argv
    contract = Path(contract_text)
    scripts = Path.cwd() / ".agents/workflows/ship-fix/scripts"
    runner = load("bound_test_runner", scripts / "ship_run.py")
    repositories, policy = json.loads(repositories_json), json.loads(policy_json)
    runner.guard_initial_imports(repositories, policy)
    bootstrap = runner.bootstrap_module()
    observed = bootstrap.status(Path.cwd().resolve(), bootstrap_dir, repositories, policy,
                                expected_target=(contract_text, digest))
    receipt = observed.get("bootstrap_target_receipt")
    if (observed.get("reconciliation_required") or observed.get("unresolved_operations")
            or observed.get("controller_observation_error") or not isinstance(receipt, dict)
            or receipt.get("contract_path") != contract_text or receipt.get("contract_sha256") != digest
            or observed.get("controller_contract_sha256") != digest):
        raise ValueError("Bootstrap target requires reconciliation")
    policy_input = {"repo_paths": {item["id"]: item["path"] for item in repositories},
                    "read_excludes": policy["read_excludes"]}
    if policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = policy["inherited_read_policy"]
    inherited = bootstrap.state.read_policy_input(policy_input)
    guarded = bootstrap.state.guard_excluded_paths(contract, inherited, pinned=bool(inherited))
    with bootstrap.state.capture_open(guarded) as handle:
        raw = handle.read()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Selected contract changed")
    inherited = (*inherited, *bootstrap.state.read_policy_input(json.loads(raw)))
    bootstrap.guard_helper_imports(inherited)
    if action == "verify-policy":
        protected, *identifiers = arguments
        try:
            bootstrap.state.guard_excluded_paths(Path(protected), inherited, pinned=bool(inherited))
        except ValueError:
            pass
        else:
            raise ValueError("Inherited policy did not exclude the protected fixture")
        with bootstrap.state.controller_binding.scope(contract, inherited, digest):
            binding = bootstrap.state.controller_binding.current()
            for identifier in identifiers:
                path = contract.parent / "operations" / (identifier + "-worker-binding.json")
                bootstrap.state.guard_excluded_paths(path, inherited, pinned=bool(inherited))
                recorded, _ = bootstrap.journal.read(path)
                if recorded != bootstrap.journal.worker_binding_record(identifier, binding):
                    raise ValueError("Worker did not retain the selected controller binding")
        return {"status": "verified", "workers": identifiers}
    if action == "recover":
        ledger = bootstrap.load("recovery_ledger")
        return ledger.recover(contract, arguments[0], arguments[1], inherited_policy=inherited,
                              expected_contract_sha256=digest)
    if action == "resume":
        return runner.resume(runner.supervisor_module(), contract, inherited_policy=inherited,
                             expected_contract_sha256=digest)
    raise ValueError("Unknown test action")


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=True, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "error", "reason": str(error)}), file=sys.stderr)
        raise SystemExit(1)

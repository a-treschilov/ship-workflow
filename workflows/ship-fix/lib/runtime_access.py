"""Apply the contract's inherited read exclusions to autonomous runtime paths."""

import importlib.util
import hashlib
import json
from pathlib import Path


_path = Path(__file__).resolve().parent.parent / "scripts" / "ship_state.py"
_spec = importlib.util.spec_from_file_location("ship_runtime_state", _path)
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)


def normalize_policy(policy):
    """Validate the JSON handoff and restore the immutable policy representation."""
    if not isinstance(policy, (list, tuple)):
        raise ValueError("Invalid inherited read policy")
    result = []
    for item in policy:
        if (not isinstance(item, (list, tuple)) or len(item) != 2 or not isinstance(item[0], str)
                or not Path(item[0]).is_absolute() or not isinstance(item[1], (list, tuple))
                or not all(isinstance(path, str) for path in item[1])):
            raise ValueError("Invalid inherited read policy")
        for path in item[1]:
            state.relative_path(path)
        result.append((item[0], tuple(item[1])))
    return tuple(result)


class BoundJournal:
    """Keep a selected contract and read policy on nested journal operations."""

    def __init__(self, base, contract, inherited_policy, expected_hash):
        self.base, self.contract = base, str(contract)
        self.inherited_policy, self.expected_hash = inherited_policy, expected_hash

    def __getattr__(self, name):
        return getattr(self.base, name)

    def autonomous_deadline(self, contract):
        if str(contract) != self.contract:
            raise ValueError("Deadline contract differs from selected target")
        return self.base.autonomous_deadline(contract, inherited_policy=self.inherited_policy,
                                             expected_contract_sha256=self.expected_hash)

    def publish(self, path, value, *, policy_contract=None, before_link=None):
        if policy_contract is None or str(policy_contract) != self.contract:
            raise ValueError("Publication requires the selected contract")
        options = {"inherited_policy": self.inherited_policy, "expected_contract_sha256": self.expected_hash}
        if before_link is not None:
            options["before_link"] = before_link
        return self.base.publish(path, value, policy_contract=policy_contract, **options)


def guard(contract, paths, *, inherited_policy=(), expected_sha256=None):
    contract = Path(contract)
    if not contract.is_absolute():
        raise ValueError("Contract path must be absolute")
    inherited_policy, expected_sha256 = state.controller_binding.merge(contract, inherited_policy, expected_sha256)
    guarded_contract = state.guard_excluded_paths(contract, inherited_policy, pinned=bool(inherited_policy))
    if inherited_policy or expected_sha256 is not None:
        if not inherited_policy:
            guarded_contract = guarded_contract.resolve()
        with state.capture_open(guarded_contract) as handle:
            content = handle.read()
        if expected_sha256 is not None and hashlib.sha256(content).hexdigest() != expected_sha256:
            raise ValueError("Runtime contract changed")
        value = json.loads(content)
        policies = (*inherited_policy, *state.read_policy_input(value))
    else:
        policies = state.contract_read_policy(contract)
    for path in (contract, *paths):
        if not Path(path).is_absolute():
            raise ValueError("Runtime paths must be absolute")
        state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))


state.controller_binding.register_runtime_access(state, guard)

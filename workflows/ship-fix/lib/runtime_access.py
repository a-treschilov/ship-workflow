"""Apply the contract's inherited read exclusions to autonomous runtime paths."""

import importlib.util
from pathlib import Path


_path = Path(__file__).resolve().parent.parent / "scripts" / "ship_state.py"
_spec = importlib.util.spec_from_file_location("ship_runtime_state", _path)
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)


def guard(contract, paths):
    contract = Path(contract)
    if not contract.is_absolute():
        raise ValueError("Contract path must be absolute")
    policies = state.contract_read_policy(contract)
    for path in (contract, *paths):
        if not Path(path).is_absolute():
            raise ValueError("Runtime paths must be absolute")
        state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))

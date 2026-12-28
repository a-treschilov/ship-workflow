"""Carry a controller's contract selection through in-process lifecycle calls."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


_current = ContextVar("ship_controller_access_binding", default=None)
_runtime_access = None


def current():
    return _current.get()


def register_runtime_access(state, guard):
    """Retain an already-loaded policy guard for nested bound helpers."""
    global _runtime_access
    _runtime_access = (state, guard)


def runtime_access():
    if _runtime_access is None:
        raise ValueError("Original controller policy guard is unavailable")
    return _runtime_access


def merge(path, inherited_policy=(), expected_sha256=None):
    """Add, never replace, restrictions imposed by the supervising controller."""
    binding = current()
    policies = tuple(inherited_policy)
    if binding is None:
        return policies, expected_sha256
    # Preserve the original sequence exactly: its serialized bytes are part of
    # existing worker bindings, including repeated equivalent restrictions.
    original = binding["inherited_policy"]
    policies = (*original, *(item for item in policies if item not in original))
    if Path(path).absolute() == Path(binding["contract_path"]):
        selected = binding["contract_sha256"]
        if selected is not None:
            if expected_sha256 not in (None, selected):
                raise ValueError("Conflicting controller contract hash")
            expected_sha256 = selected
    return policies, expected_sha256


@contextmanager
def scope(contract, inherited_policy, expected_sha256):
    path = Path(contract)
    if not path.is_absolute():
        raise ValueError("Controller contract path must be absolute")
    prior = current()
    if prior is not None and Path(prior["contract_path"]) != path:
        raise ValueError("Nested controller contract differs from selected target")
    policies, expected = merge(path, inherited_policy, expected_sha256)
    token = _current.set({"contract_path": str(path), "contract_sha256": expected,
                          "inherited_policy": policies})
    try:
        yield
    finally:
        _current.reset(token)

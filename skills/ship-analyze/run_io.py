"""Read run-local artifacts without following symlinks in their paths."""

import importlib.util
import json
from pathlib import Path


_here = Path(__file__).resolve()
_candidates = (
    _here.parents[3] / ".agents" / "workflows" / "ship-fix" / "scripts" / "ship_state.py",
    _here.parents[2] / "workflows" / "ship-fix" / "scripts" / "ship_state.py",
)
_state_path = next(path for path in _candidates if path.is_file())
_state_spec = importlib.util.spec_from_file_location("ship_state_for_run_io", _state_path)
_state = importlib.util.module_from_spec(_state_spec)
_state_spec.loader.exec_module(_state)


def local_path(path, run_dir):
    """Map a run-local spelling to its resolved root without following artifact links."""
    root = Path(run_dir).absolute()
    candidate = Path(path).absolute()
    resolved_root = root.resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        # Historical artifacts may record a different spelling of the run root
        # (for example a symlinked system temporary directory).
        for parent in candidate.parents:
            if parent.resolve() == resolved_root:
                relative = candidate.relative_to(parent)
                break
        else:
            return None
    if ".." in relative.parts:
        raise ValueError("Artifact must be run-local")
    return resolved_root / relative


def read_bytes(path, run_dir):
    """Read a regular run-local file through descriptor-pinned directories."""
    target = local_path(path, run_dir)
    if target is None:
        raise ValueError("Artifact must be run-local")
    with _state.capture_open(target) as handle:
        return handle.read()


def read_json(path, run_dir):
    try:
        return json.loads(read_bytes(path, run_dir).decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None

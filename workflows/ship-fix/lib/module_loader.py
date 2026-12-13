"""Load bundled modules once per path and name within the current process."""

import importlib.util
from pathlib import Path
from threading import RLock


_modules = {}
_lock = RLock()


def load(name, path):
    """Return a successfully loaded module, keeping installations and names distinct."""
    path = Path(path).resolve()
    key = (name, path)
    with _lock:
        if key not in _modules:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _modules[key] = module
        return _modules[key]

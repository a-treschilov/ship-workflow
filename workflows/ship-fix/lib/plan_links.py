"""Current Markdown link renderer; published v1 semantics remain immutable."""

import importlib.util
from pathlib import Path


_spec = importlib.util.spec_from_file_location("ship_plan_links_v1", Path(__file__).with_name("plan_links_v1.py"))
_v1 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_v1)

rebase_target = _v1.rebase_target
rebase = _v1.rebase
retarget = _v1.retarget
retarget_transform = _v1.retarget_transform
rewrite = _v1.rewrite
rewrite_lines = _v1.rewrite_lines

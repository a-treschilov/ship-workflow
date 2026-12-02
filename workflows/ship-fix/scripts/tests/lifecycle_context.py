"""Load shared lifecycle modules once for test fixtures."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ship_state.py"
spec = importlib.util.spec_from_file_location("workflow", SCRIPT.with_name("ship_workflow.py"))
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)
state = workflow.state

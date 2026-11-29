#!/usr/bin/env python3
"""Claude Code usage hook adapter."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("usage_hook", Path(__file__).with_name("usage_hook.py"))
usage_hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage_hook)

if __name__ == "__main__":
    usage_hook.main("claude")

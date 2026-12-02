"""Normalize common PreToolUse payloads and emit the host response."""

import json
import importlib.util
from pathlib import Path
import sys


def load_policy():
    path = Path(__file__).resolve().with_name("trusted_policy.py")
    spec = importlib.util.spec_from_file_location("ship_trusted_policy", path)
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    return policy


def normalize(payload):
    if not isinstance(payload, dict):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    return {
        "hook_event_name": payload.get("hook_event_name"),
        "tool_name": payload.get("tool_name"),
        "tool_input": tool_input,
        "cwd": payload.get("cwd"),
    }


def decide(payload, policy):
    normalized = normalize(payload)
    if not policy.is_trusted(normalized):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": "Trusted ship-workflow/test command (simple repo-bound invocation)",
        }
    }


def main(policy):
    try:
        result = decide(json.load(sys.stdin), policy)
    except (ValueError, OSError, TypeError, RuntimeError):
        result = {}
    print(json.dumps(result))

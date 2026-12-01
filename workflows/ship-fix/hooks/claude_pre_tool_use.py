#!/usr/bin/env python3
"""Claude Code hook adapter for the shared trusted-command policy."""

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("ship_trusted_policy", HERE / "trusted_policy.py")
policy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(policy)


ADAPTER_SPEC = importlib.util.spec_from_file_location("ship_hook_adapter", HERE / "hook_adapter.py")
adapter = importlib.util.module_from_spec(ADAPTER_SPEC)
ADAPTER_SPEC.loader.exec_module(adapter)
normalize = adapter.normalize


def decide(payload):
    return adapter.decide(payload, policy)


def main():
    adapter.main(policy)


if __name__ == "__main__":
    main()

"""Validate and classify the actual observations of a declared fix scenario.

This module does not publish evidence. The caller must bind the retained output
and real process status to the source, command and lifecycle operation before
relying on an observation.
"""

import shlex
import importlib.util
import subprocess
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def recovery_probe():
    spec = importlib.util.spec_from_file_location("ship_scenario_recovery_probe", Path(__file__).with_name("recovery_probe.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate(probe):
    """Validate an exact direct-argv or legacy-shell probe and its expected symptom."""
    if not isinstance(probe, dict):
        raise ValueError("Scenario probe must be an object")
    if set(probe) - {"argv", "command", "failure", "success", "input_paths", "external_input_stores", "recovery_probe"}:
        raise ValueError("Unknown scenario probe field")
    if "recovery_probe" in probe:
        recovery_probe().validate(probe["recovery_probe"])
    if ("argv" in probe) == ("command" in probe):
        raise ValueError("Scenario probe needs exactly one of argv or command")
    if "argv" in probe:
        argv = probe["argv"]
        if (not isinstance(argv, list) or not argv or not isinstance(argv[0], str) or not argv[0]
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)):
            raise ValueError("Invalid scenario probe argv")
    else:
        command = probe["command"]
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise ValueError("Invalid scenario probe command")
    inputs = probe.get("input_paths", [])
    if (not isinstance(inputs, list) or any(not isinstance(path, str) or "\0" in path
                                            or not Path(path).is_absolute() for path in inputs)
            or len(inputs) != len(set(inputs))):
        raise ValueError("Invalid scenario probe input paths")
    stores = probe.get("external_input_stores", {})
    if (not isinstance(stores, dict) or not set(stores) <= set(inputs)
            or any(not isinstance(name, str) or not name.strip() for name in stores.values())):
        raise ValueError("Invalid scenario probe external inputs")
    failure = probe.get("failure")
    if (not isinstance(failure, dict) or set(failure) != {"exit_code", "stream", "contains"}
            or type(failure.get("exit_code")) is not int or not 1 <= failure["exit_code"] <= 255
            or failure.get("stream") not in ("stdout", "stderr")
            or not isinstance(failure.get("contains"), str) or not failure["contains"].strip()):
        raise ValueError("Scenario probe needs an explicit nonzero exit and observable failure symptom")
    success = probe.get("success")
    if success is not None and (not isinstance(success, dict) or set(success) != {"stream", "contains"}
            or success.get("stream") not in ("stdout", "stderr")
            or not isinstance(success.get("contains"), str) or not success["contains"].strip()):
        raise ValueError("Invalid scenario probe success observation")
    return probe


def classify(probe, boundary, *, exit_code, stdout, stderr, launch_error=None, timed_out=False):
    """Return an observation, never interpreting a launch failure as a reproduced bug.

    stdout and stderr are the exact retained, sanitized streams, not unsealed
    process output. A shell's conventional launch-failure statuses remain
    unavailable, and signal-like shell statuses remain ambiguous, even if its
    text happens to contain the expected symptom.
    """
    validate(probe)
    if boundary not in ("before", "after"):
        raise ValueError("Unknown scenario observation boundary")
    if type(timed_out) is not bool or (launch_error is not None and not isinstance(launch_error, str)):
        raise ValueError("Invalid scenario launch observation")
    if launch_error is not None or timed_out:
        if exit_code is not None:
            raise ValueError("Unavailable launch cannot have an exit code")
        return "unavailable"
    if type(exit_code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError("Scenario observation needs real output and exit status")
    if exit_code < 0:
        return "interrupted"
    if "command" in probe and exit_code in {126, 127}:
        return "unavailable"
    if "command" in probe and 128 <= exit_code <= 255:
        return "unavailable"
    streams = {"stdout": stdout, "stderr": stderr}
    if boundary == "before":
        failure = probe["failure"]
        if exit_code == failure["exit_code"] and failure["contains"] in streams[failure["stream"]]:
            return "reproduced"
        return "not-reproduced" if exit_code == 0 else "unexpected-failure"
    if exit_code != 0:
        return "failed"
    success = probe.get("success")
    if success is not None and success["contains"] not in streams[success["stream"]]:
        return "unverified"
    return "observed-success"


def verify_result(probe, boundary, record, *, stdout, stderr):
    """Recompute a recorded observation from its retained streams.

    This verifies the content of an observation, not its provenance: callers
    must independently authenticate the worker, command, source and logs.
    """
    validate(probe)
    if not isinstance(record, dict):
        raise ValueError("Invalid scenario observation")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError("Scenario observation needs retained text streams")
    expected_command = shlex.join(probe["argv"]) if "argv" in probe else probe["command"]
    if record.get("command") != expected_command:
        raise ValueError("Scenario observation command changed")
    required = {"status", "exit_code", "launch_error", "timed_out"}
    if not required <= record.keys():
        raise ValueError("Incomplete scenario observation")
    actual = classify(probe, boundary, exit_code=record["exit_code"], stdout=stdout, stderr=stderr,
                      launch_error=record["launch_error"], timed_out=record["timed_out"])
    if record["status"] != actual:
        raise ValueError("Scenario observation does not match retained output and process status")
    return actual


def execute(probe, boundary, cwd, *, sanitize):
    """Run the exact declared probe and classify only retained output.

    This observation is not lifecycle evidence by itself. The caller must hold
    the appropriate locks, capture inputs and source around the command, and
    seal the returned streams and actual process status before using it. The
    surrounding worker owns deadlines and process-group termination.
    """
    validate(probe)
    if boundary not in ("before", "after") or not callable(sanitize):
        raise ValueError("Scenario execution needs a boundary and output sanitizer")
    identity = shlex.join(probe["argv"]) if "argv" in probe else probe["command"]
    try:
        completed = subprocess.run(probe.get("argv", probe.get("command")), cwd=cwd,
                                   shell="command" in probe, capture_output=True)
    except OSError as error:
        return {"command": identity, "status": "unavailable", "exit_code": None, "stdout": "",
                "stderr": "", "timed_out": False, "launch_error": str(error)}
    stdout, stderr = sanitize(completed.stdout), sanitize(completed.stderr)
    status = classify(probe, boundary, exit_code=completed.returncode, stdout=stdout, stderr=stderr)
    return {"command": identity, "status": status, "exit_code": completed.returncode,
            "stdout": stdout, "stderr": stderr, "timed_out": False, "launch_error": None}

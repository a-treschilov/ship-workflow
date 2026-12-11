"""Classify unsubmitted review repairs eligible for a bounded technical retry."""

import importlib.util
import json
import re
from pathlib import Path


_spec = importlib.util.spec_from_file_location("ship_repair_retry_implementation_result",
                                                Path(__file__).with_name("agent_implementation_result.py"))
implementation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(implementation)


def reference_marker(reference):
    if (not isinstance(reference, dict) or set(reference) != {"path", "sha256"}
            or not isinstance(reference.get("path"), str) or not Path(reference["path"]).is_absolute()
            or not isinstance(reference.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", reference["sha256"])):
        raise ValueError("Invalid review repair retry reference")
    return "REPAIR_RETRY_JSON=" + json.dumps(reference, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def technical_failure(observation, *, output_unsubmitted=False):
    status = observation.get("status") if isinstance(observation, dict) else None
    if status in {"process-failed", "invalid-result", "incomplete-result"}:
        return status if output_unsubmitted else None
    if status not in {"result", "recovered-result"}:
        return None
    agent = observation.get("agent")
    if not isinstance(agent, dict):
        return None
    if agent.get("status") == "failed":
        return "agent-failed" if output_unsubmitted else None
    if agent.get("status") != "completed":
        return None
    try:
        reply = implementation.decode_object(agent.get("result"))
    except (ValueError, KeyError, TypeError):
        return "invalid-handoff"
    if reply["status"] == "interrupted":
        return "author-interrupted"
    # A reported completion, even one whose artifacts cannot be validated, must
    # not be hidden in a technical retry: it requires its own accounting.
    return None


def unsubmitted_output(directory, identifier, observation, *, agent_operation, allow_unobserved_session=False):
    """Prove a failed host stream contains no submitted or blocked handoff."""
    try:
        task = agent_operation.load_task(directory, identifier, check_live_role=False)
        expected_session = task.get("session_id")
        actual = observation.get("agent")
        observed_session = actual.get("session_id") if isinstance(actual, dict) else observation.get("session_id")
        if (expected_session is not None and observed_session != expected_session
                and not (allow_unobserved_session and observed_session is None)):
            return False
        process = observation["process"]
        raw = agent_operation.verified_output(Path(directory) / (identifier + "-stdout"), process["stdout_sha256"])
        text = raw.decode("utf-8")
        if task["host"] == "codex":
            events = [json.loads(line) for line in text.splitlines() if line.strip()]
            known = {"thread.started", "turn.started", "turn.completed", "turn.failed", "item.started",
                     "item.updated", "item.completed", "error"}
            if not all(isinstance(item, dict) and item.get("type") in known for item in events):
                return False
            sessions = [event.get("thread_id") for event in events if event.get("type") == "thread.started"]
            if (any(not isinstance(item, str) or not item for item in sessions)
                    or expected_session is not None and any(item != expected_session for item in sessions)):
                return False
            messages = [event["item"]["text"] for event in events
                        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
                        and event["item"].get("type") == "agent_message"]
        elif task["host"] == "claude":
            event = json.loads(text)
            if not isinstance(event, dict) or event.get("type") != "result":
                return False
            stream_session = event.get("session_id")
            if stream_session is not None and (not isinstance(stream_session, str) or not stream_session
                                               or expected_session is not None and stream_session != expected_session):
                return False
            messages = [event.get("result")]
        else:
            return False
        for message in messages:
            if not isinstance(message, str):
                return False
            try:
                handoff = implementation.decode_object(message)
            except (ValueError, KeyError, TypeError):
                continue
            if handoff["status"] in {"done", "blocked"}:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        return False


def observed_failure(observation, directory, identifier, *, agent_operation, allow_unobserved_session=False):
    """Classify only after auditing every observed host message for a handoff."""
    failure = technical_failure(observation, output_unsubmitted=True)
    if failure is None:
        return None
    if not unsubmitted_output(directory, identifier, observation, agent_operation=agent_operation,
                              allow_unobserved_session=allow_unobserved_session):
        return None
    return failure

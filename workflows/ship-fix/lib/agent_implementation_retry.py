"""Classify author operation failures without treating substantive blockers as technical."""

import importlib.util
from pathlib import Path


_spec = importlib.util.spec_from_file_location("ship_implementation_retry_result",
                                                Path(__file__).with_name("agent_implementation_result.py"))
response = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(response)


def technical_failure(observation, *, evidence=None):
    status = observation.get("status") if isinstance(observation, dict) else None
    if status in {"process-failed", "invalid-result", "incomplete-result"}:
        return status
    if status not in {"result", "recovered-result"}:
        return None
    agent = observation.get("agent")
    if not isinstance(agent, dict):
        return "invalid-result"
    if agent.get("status") == "failed":
        return "agent-failed"
    if agent.get("status") != "completed":
        return None
    try:
        handoff = response.decode(agent.get("result"))
    except (ValueError, KeyError, TypeError):
        return "invalid-handoff"
    if handoff["status"] == "interrupted":
        return "author-interrupted"
    if handoff["status"] == "done" and evidence is not None:
        if not response.valid_handoff_paths(handoff, evidence):
            return "invalid-handoff-path"
    return None


def completed_handoff(observation):
    """Recognize a real completed response without classifying it as a technical failure."""
    if not isinstance(observation, dict) or observation.get("status") not in {"result", "recovered-result"}:
        return False
    agent = observation.get("agent")
    if not isinstance(agent, dict) or agent.get("status") != "completed":
        return False
    try:
        return response.decode(agent.get("result"))["status"] == "done"
    except (ValueError, KeyError, TypeError):
        return False


def failure_for_decision(observation, evidence, decision):
    """Retain a previously recorded scope-reconciliation category on resume and audit."""
    failure = technical_failure(observation, evidence=evidence)
    if (isinstance(decision, dict) and decision.get("failure") == "scope-reconciliation"
            and technical_failure(observation) is None):
        return None
    return failure

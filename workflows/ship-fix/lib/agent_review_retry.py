"""Classify observed reviewer failures without treating substantive blockers as technical."""


def technical_failure(observation, end, *, decode):
    status = observation["status"]
    if status in {"process-failed", "invalid-result", "incomplete-result"}:
        return status
    agent = observation.get("agent")
    if status not in {"result", "recovered-result"} or not isinstance(agent, dict):
        return None
    if agent.get("status") == "failed":
        return "agent-failed"
    if end.get("status") != "passed":
        return None
    try:
        decode(agent["result"])
    except (ValueError, TypeError, KeyError):
        return "invalid-review-response"
    return None

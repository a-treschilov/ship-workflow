"""Read identified final results from non-interactive coding-agent CLI output."""

import json


def observed_session(host, output):
    """Return a session ID actually observed in CLI output, even without a final result."""
    if host == "claude":
        try:
            event = json.loads(output)
        except ValueError:
            return None
        identifier = event.get("session_id") if isinstance(event, dict) else None
        return identifier if isinstance(identifier, str) and identifier else None
    if host != "codex":
        raise ValueError("Unsupported agent host")
    identifiers = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            break
        if isinstance(event, dict) and event.get("type") == "thread.started":
            identifier = event.get("thread_id")
            if not isinstance(identifier, str) or not identifier:
                raise ValueError("Invalid Codex thread identity")
            identifiers.append(identifier)
    if len(identifiers) > 1:
        raise ValueError("Duplicate Codex thread identity")
    return identifiers[0] if identifiers else None


def codex_result(output):
    """Decode one Codex exec JSONL stream without inventing a final result."""
    session_id = None
    messages = []
    terminal = None
    for line in output.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Invalid Codex event")
        kind = event.get("type")
        if kind == "thread.started":
            identifier = event.get("thread_id")
            if not isinstance(identifier, str) or not identifier or session_id is not None:
                raise ValueError("Invalid or duplicate Codex thread identity")
            session_id = identifier
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                if not isinstance(item.get("text"), str):
                    raise ValueError("Invalid Codex agent message")
                messages.append(item["text"])
        elif kind in {"turn.completed", "turn.failed"}:
            if terminal is not None:
                raise ValueError("Duplicate Codex turn result")
            terminal = event
    if session_id is None or terminal is None:
        raise ValueError("Codex output lacks an identified final result")
    if terminal["type"] == "turn.failed":
        return {"session_id": session_id, "status": "failed", "error": terminal.get("error")}
    if not messages:
        raise ValueError("Codex completed without an agent message")
    return {"session_id": session_id, "status": "completed", "result": messages[-1],
            "usage": terminal.get("usage")}


def claude_result(output):
    """Decode one Claude Code print-mode JSON result."""
    event = json.loads(output)
    if not isinstance(event, dict) or event.get("type") != "result":
        raise ValueError("Claude output lacks a final result")
    identifier = event.get("session_id")
    if not isinstance(identifier, str) or not identifier or not isinstance(event.get("is_error"), bool):
        raise ValueError("Claude output lacks an identified result")
    result = event.get("result")
    if not isinstance(result, str):
        raise ValueError("Claude output lacks result text")
    return {"session_id": identifier, "status": "failed" if event["is_error"] else "completed",
            "result": result, "usage": event.get("usage"),
            "permission_denials": event.get("permission_denials", [])}

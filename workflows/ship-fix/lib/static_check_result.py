"""Validate an independent checker's returned static observations."""

import json
import re


def decode(text, declared, allowed_sites):
    """Require one explicit, source-addressed observation per declared static check.

    The caller supplies only sites already captured under the run's read policy.
    A result is a claim, not lifecycle evidence until the agent operation and
    those sites are bound to the checked state and independently validated.
    """
    if not isinstance(text, str):
        raise ValueError("Static inspection response must be text")
    raw = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", raw, flags=re.DOTALL | re.IGNORECASE)
    try:
        result = json.loads(fenced.group(1) if fenced else raw)
    except (ValueError, TypeError) as error:
        raise ValueError("Static inspection response must contain JSON") from error
    if (not isinstance(declared, list) or not declared or any(not isinstance(item, dict)
            or item.get("kind") != "static" or not isinstance(item.get("id"), str) or not item["id"]
            for item in declared) or len({item["id"] for item in declared}) != len(declared)):
        raise ValueError("Static inspection requires distinct declared static checks")
    if not isinstance(allowed_sites, (set, frozenset)) or any(not isinstance(site, str) or not site for site in allowed_sites):
        raise ValueError("Static inspection sites must be explicitly captured")
    if not isinstance(result, dict):
        raise ValueError("Invalid static inspection response")
    if result.get("status") in {"blocked", "interrupted", "failed"}:
        if set(result) != {"status", "reason"} or not isinstance(result.get("reason"), str) or not result["reason"].strip():
            raise ValueError("Static inspection blocker needs a reason")
        return result
    if set(result) != {"checks"} or not isinstance(result["checks"], list):
        raise ValueError("Static inspection needs check observations")
    expected = {item["id"] for item in declared}
    seen = set()
    for item in result["checks"]:
        if (not isinstance(item, dict) or set(item) != {"id", "status", "assertion", "sites", "reason"}
                or not isinstance(item.get("id"), str) or item["id"] not in expected or item["id"] in seen
                or item.get("status") not in {"passed", "failed", "unverified"}
                or not isinstance(item.get("assertion"), str) or not item["assertion"].strip()
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                or not isinstance(item.get("sites"), list) or not item["sites"]
                or any(not isinstance(site, str) or site not in allowed_sites for site in item["sites"])
                or len(item["sites"]) != len(set(item["sites"]))):
            raise ValueError("Invalid or unbound static inspection observation")
        seen.add(item["id"])
    if seen != expected:
        raise ValueError("Static inspection does not cover every declared check")
    return result

"""Validate an independent checker's attribution of repository check failures."""

import json
import re


def decode(text, failures, source_sites):
    """Require every attribution to cite its own failure log and captured source paths."""
    if not isinstance(text, str):
        raise ValueError("Failed-check attribution must be text")
    raw = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", raw, flags=re.DOTALL | re.IGNORECASE)
    try:
        value = json.loads(fenced.group(1) if fenced else raw)
    except ValueError as error:
        raise ValueError("Failed-check attribution must contain JSON") from error
    if (not isinstance(failures, dict) or not failures or any(not isinstance(key, str) or not key
            or not isinstance(path, str) or not path for key, path in failures.items())
            or len(set(failures.values())) != len(failures)
            or not isinstance(source_sites, (set, frozenset))
            or any(not isinstance(path, str) or not path for path in source_sites)):
        raise ValueError("Failed-check attribution requires captured failure logs and source sites")
    if not isinstance(value, dict):
        raise ValueError("Invalid failed-check attribution response")
    if value.get("status") in {"blocked", "interrupted", "failed"}:
        if set(value) != {"status", "reason"} or not isinstance(value.get("reason"), str) or not value["reason"].strip():
            raise ValueError("Failed-check attribution blocker needs a reason")
        return value
    if set(value) != {"checks"} or not isinstance(value["checks"], list):
        raise ValueError("Failed-check attribution needs observations")
    seen = set()
    for item in value["checks"]:
        if (not isinstance(item, dict) or set(item) != {"check_id", "status", "paths", "assertion", "sites"}
                or not isinstance(item.get("check_id"), str) or item["check_id"] not in failures
                or item["check_id"] in seen or item.get("status") not in {"attributed", "unverified"}
                or not isinstance(item.get("assertion"), str) or not item["assertion"].strip()
                or not isinstance(item.get("paths"), list) or not isinstance(item.get("sites"), list)
                or any(not isinstance(path, str) or path not in source_sites for path in item["paths"])
                or len(item["paths"]) != len(set(item["paths"]))
                or any(not isinstance(site, str) or site not in source_sites | {failures[item["check_id"]]}
                       for site in item["sites"])
                or len(item["sites"]) != len(set(item["sites"]))
                or failures[item["check_id"]] not in item["sites"]
                or not set(item["paths"]) <= set(item["sites"])
                or (item["status"] == "attributed" and not item["paths"])
                or (item["status"] == "unverified" and item["paths"])):
            raise ValueError("Invalid or unbound failed-check attribution")
        seen.add(item["check_id"])
    if seen != set(failures):
        raise ValueError("Failed-check attribution does not cover every failure")
    return value

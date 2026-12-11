"""Validate independent classification of archive reference candidates."""

import re


def validate(report, inventory, inventory_sha256):
    """Require every observed document to have a source-bound, explicit disposition.

    The caller must bind the report to an independent recorded operation and
    revalidate the inventory, original documents and preview hashes before use.
    """
    if (not isinstance(report, dict) or set(report) != {"schema_version", "inventory_sha256",
                                                           "whole_inventory_inspected", "documents"}
            or type(report.get("schema_version")) is not int or report["schema_version"] != 1
            or not isinstance(inventory_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", inventory_sha256)
            or report.get("inventory_sha256") != inventory_sha256 or report.get("whole_inventory_inspected") is not True
            or not isinstance(inventory, dict) or not isinstance(inventory.get("documents"), list)
            or not isinstance(report.get("documents"), list)):
        raise ValueError("Invalid archive index selection binding")
    candidates = {}
    for row in inventory["documents"]:
        if (not isinstance(row, dict) or not isinstance(row.get("path"), str) or not row["path"].startswith("/")
                or row["path"] in candidates or not isinstance(row.get("before_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["before_sha256"])
                or not isinstance(row.get("baseline_path"), str) or not row["baseline_path"].startswith("/")
                or row.get("baseline_sha256") != row["before_sha256"]):
            raise ValueError("Invalid archive index inventory")
        candidates[row["path"]] = row
    decisions = {}
    for row in report["documents"]:
        if not isinstance(row, dict) or set(row) != {"path", "before_sha256", "decision", "reason"}:
            raise ValueError("Invalid archive index decision")
        path, digest, decision, reason = (row[key] for key in ("path", "before_sha256", "decision", "reason"))
        if (not isinstance(path, str) or path not in candidates or path in decisions
                or digest != candidates[path]["before_sha256"] or not isinstance(decision, str)
                or decision not in {"update", "ignore", "unresolved"}
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError("Archive index decision is missing, duplicated or stale")
        candidate = candidates[path]
        if decision == "update" and ("unresolved" in candidate or not isinstance(candidate.get("preview_path"), str)
                or not candidate["preview_path"].startswith("/") or not isinstance(candidate.get("preview_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", candidate["preview_sha256"])
                or type(candidate.get("links")) is not int or candidate["links"] < 1
                or candidate["preview_sha256"] == digest):
            raise ValueError("Archive index update lacks a resolved preview")
        decisions[path] = decision
    if set(decisions) != set(candidates):
        raise ValueError("Archive index selection must cover every candidate")
    return {"status": "ready" if "unresolved" not in decisions.values() else "unresolved",
            "update_paths": sorted(path for path, decision in decisions.items() if decision == "update"),
            "ignored_paths": sorted(path for path, decision in decisions.items() if decision == "ignore"),
            "unresolved_paths": sorted(path for path, decision in decisions.items() if decision == "unresolved")}

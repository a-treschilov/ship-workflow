"""Frame a bootstrap's selected target in its journaled stdout.

The caller must authenticate the operation intent and the complete captured
stdout and stderr before treating a decoded receipt as an observation.
"""

import hashlib
import json
from pathlib import Path
import re


def config_digest(config):
    """Use exactly the canonical payload supplied to the bootstrap operation."""
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate bootstrap output key")
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_object)
    except (UnicodeError, ValueError, TypeError) as error:
        raise ValueError("Invalid bootstrap output") from error


def validate_receipt(receipt, config):
    fields = {"schema_version", "event", "config_sha256", "contract_path", "contract_sha256", "preparation_status"}
    if (not isinstance(receipt, dict) or set(receipt) != fields or receipt.get("schema_version") != 1
            or receipt.get("event") != "bootstrap-target" or receipt.get("config_sha256") != config_digest(config)
            or receipt.get("preparation_status") not in {"prepared", "existing-run"}
            or not isinstance(receipt.get("contract_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["contract_sha256"])):
        raise ValueError("Invalid bootstrap target receipt")
    if not isinstance(config.get("project"), str) or not isinstance(receipt.get("contract_path"), str):
        raise ValueError("Invalid bootstrap target path")
    project, workflow = Path(config["project"]), config.get("workflow")
    contract = Path(receipt.get("contract_path", ""))
    if (not project.is_absolute() or workflow not in {"ship", "fix"} or not contract.is_absolute()
            or ".." in contract.parts or contract.name != "contract.json"
            or contract.parent.parent != project / "plans" / ("." + workflow + "-runs")):
        raise ValueError("Invalid bootstrap target path")
    return receipt


def decode(raw, config):
    """Decode the versioned stream without claiming the target was started.

    A complete receipt followed by a truncated final response retains the
    receipt. A malformed complete line or conflicting final response is invalid.
    """
    version = config.get("target_receipt_protocol")
    if version is None:
        response = _json(raw)
        if not isinstance(response, dict) or not isinstance(response.get("status"), str):
            raise ValueError("Invalid bootstrap response")
        return {"receipt": None, "response": response}
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported bootstrap target receipt protocol")
    if not isinstance(raw, bytes):
        raise ValueError("Invalid bootstrap output bytes")
    lines = raw.splitlines(keepends=True)
    if not lines or not lines[0].endswith(b"\n"):
        raise ValueError("Incomplete bootstrap output")
    first = _json(lines[0])
    if not isinstance(first, dict):
        raise ValueError("Invalid bootstrap output")
    if first.get("event") != "bootstrap-target":
        if (len(lines) != 1 or first.get("status") not in {"blocked", "stopped", "interrupted"}
                or first.get("contract_path") is not None):
            raise ValueError("Bootstrap response has no target receipt")
        return {"receipt": None, "response": first}
    receipt = validate_receipt(first, config)
    if len(lines) == 1:
        return {"receipt": receipt, "response": None}
    if len(lines) != 2:
        raise ValueError("Unexpected bootstrap output after target receipt")
    if not lines[1].endswith(b"\n"):
        try:
            response = _json(lines[1])
        except ValueError as error:
            cause = error.__cause__
            if (isinstance(cause, json.JSONDecodeError)
                    and (cause.msg.startswith("Unterminated string") or cause.pos >= len(cause.doc)
                         or any(literal.startswith(cause.doc[cause.pos:]) and cause.doc[cause.pos:]
                                for literal in ("true", "false", "null")))):
                return {"receipt": receipt, "response": None}
            if isinstance(cause, UnicodeDecodeError) and cause.reason == "unexpected end of data":
                return {"receipt": receipt, "response": None}
            raise
    else:
        response = _json(lines[1])
    if (not isinstance(response, dict) or not isinstance(response.get("status"), str)
            or (response.get("contract_path") is not None and response["contract_path"] != receipt["contract_path"])):
        raise ValueError("Bootstrap response differs from target receipt")
    return {"receipt": receipt, "response": response}

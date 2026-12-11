"""Validate the author-controlled part of a capsule."""

import json


CAPSULE_LIMIT = 16384
CAPSULE_FIELDS = ("task", "decisions", "invariants", "files", "pitfalls", "verify", "do_not_touch", "open_items")


def validate(draft, *, require):
    require(isinstance(draft, dict), "Capsule must be an object")
    for field in CAPSULE_FIELDS:
        require(field in draft, f"Capsule lacks {field}")
    reserved = set(draft) - set(CAPSULE_FIELDS)
    require(not reserved, "Capsule draft has binding fields: " + ", ".join(sorted(reserved)))
    require(len(json.dumps(draft, ensure_ascii=False, indent=2).encode()) <= CAPSULE_LIMIT,
            f"Capsule exceeds {CAPSULE_LIMIT} bytes")
    return draft

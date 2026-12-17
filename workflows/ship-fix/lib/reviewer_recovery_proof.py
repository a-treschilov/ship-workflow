"""Audit bounded host corrections before dispatching a repository reviewer retry."""

import importlib.util
from pathlib import Path
import re


def require_chain(contract, value, repo, state_hash, phase_id, at, *, timestamp, require, guard_path, live=False):
    base = "auto-review-" + state_hash
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase_id)
    if match is None:
        return []
    attempt = int(match.group(1))
    limit = (value.get("autonomy") or {}).get("technical_retries", 0)
    recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    require(attempt <= limit + recovery_limit, "Review retry budget exceeded")
    if attempt <= limit:
        return []
    source = Path(__file__).with_name("author_recovery_proof.py")
    guard_path(source, value)
    spec = importlib.util.spec_from_file_location("ship_reviewer_recovery_proof", source)
    proof = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proof)
    sealed = []
    for number in range(limit, attempt):
        prior = base if number == 0 else base + "-retry-" + str(number)
        recovered = proof.successful(contract, value, repo, state_hash, prior, live=live, locks_held=live,
                                     guard_path=guard_path)
        require(recovered is not None and timestamp(recovered["finished_at"]) <= timestamp(at),
                "Review host recovery is missing or not yet complete")
        sealed.extend(recovered["paths"])
    return list(dict.fromkeys(sealed))

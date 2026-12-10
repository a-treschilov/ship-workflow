"""Lifecycle transition maps and repair budget defaults."""

VERSION = 2

GATE_FIX_LIMIT = 2

TERMINAL = {"blocked", "capped", "handoff", "preflight-blocked"}

EDITS = {"implement", "review-fix", "gate-fix", "plan-gap"}

TRANSITIONS = {
    None: {"initialized"},
    "initialized": {"ready", "preflight-blocked"},
    "preflight-blocked": {"ready", "implemented"},
    "ready": {"implemented", "pre-review-passed"},
    "implemented": {"pre-review-passed"},
    "edited-unverified": {"pre-review-passed"},
    "pre-review-passed": {"needs-fix", "reviewed"},
    "needs-fix": {"edited-unverified", "reviewed"},
    "reviewed-with-findings": {"gates-passed", "edited-unverified"},
    "reviewed": {"gates-passed", "edited-unverified"},
    "gates-passed": {"verified", "edited-unverified"},
    "verified": {"edited-unverified", "verified"},
    "blocked": {"ready", "edited-unverified", "pre-review-passed"},
    "handoff": {"pre-review-passed", "needs-fix", "reviewed"},
    "capped": set(),
}

SLICE_TRANSITIONS = {
    None: {"implemented"},
    "implemented": {"pre-review-passed"},
    "edited-unverified": {"pre-review-passed"},
    "pre-review-passed": {"needs-fix", "reviewed"},
    "needs-fix": {"edited-unverified", "reviewed"},
    "reviewed-with-findings": {"accepted", "edited-unverified"},
    "reviewed": {"accepted", "edited-unverified"},
    "accepted": {"edited-unverified"},
}

REVIEW_FIX_BUDGET = 3

GATE_FIX_BUDGET = 2

SLICE_REVIEW_FIX_BUDGET = 3


def authorized_limit(value, name, default):
    """Use a contract's explicitly authorized limit or the historical default."""
    policy = value.get("autonomy") if isinstance(value, dict) else None
    if policy is None:
        return default
    if not isinstance(policy, dict) or type(policy.get(name)) is not int or policy[name] < 0:
        raise ValueError(f"Invalid autonomy {name}")
    return policy[name]

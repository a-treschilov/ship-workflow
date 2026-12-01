"""Shared usage fields and agent-phase names for run accounting."""

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
AGENT_PHASES = {"implement", "review-fix", "gate-fix", "review", "checker", "slicer"}

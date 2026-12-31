"""Command-line arguments for the lifecycle state helper."""

import argparse
import os


def build_parser(description, end_reasons):
    parser = argparse.ArgumentParser(description=description)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("review-rubric")
    source = sub.add_mutually_exclusive_group(required=True)
    source.add_argument("--repo-path")
    source.add_argument("--contract")
    sub.add_argument("--repo")
    sub = commands.add_parser("init-run")
    sub.add_argument("--run-dir", required=True)
    sub.add_argument("--workflow", choices=("ship", "fix"), required=True)
    sub.add_argument("--repo", action="append", required=True)
    sub.add_argument("--description", required=True)
    sub.add_argument("--plan-path")
    sub.add_argument("--autonomy-bootstrap-sha256")
    sub.add_argument("--autonomy-bootstrap-approved-at")
    sub.add_argument("--autonomy-bootstrap-authorization")
    sub.add_argument(
        "--session-id", default=os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
    )
    sub = commands.add_parser("usage-session")
    sub.add_argument("--run-dir", required=True)
    sub.add_argument("--event", required=True, choices=("enter", "leave"))
    sub.add_argument(
        "--session-id", default=os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
    )
    sub.add_argument("--host", choices=("claude", "codex", "unknown"), default="unknown")
    sub.add_argument("--read-policy")
    sub = commands.add_parser("usage-dispatch")
    sub.add_argument("--run-dir", required=True)
    sub.add_argument("--phase-id", required=True)
    sub.add_argument("--agent-id", required=True)
    sub.add_argument("--tool-use-id")
    sub.add_argument(
        "--session-id", default=os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
    )
    sub.add_argument("--host", choices=("claude", "codex", "unknown"), default="unknown")
    sub.add_argument("--read-policy")
    sub = commands.add_parser("validate-run")
    sub.add_argument("--contract", required=True)
    sub.add_argument("--attempt-id", required=True)
    for name in ("slicer-proposal", "seal-slicer-contract"):
        sub = commands.add_parser(name)
        sub.add_argument("--run-dir", required=True)
        sub.add_argument("--read-policy", required=True)
        if name == "slicer-proposal":
            sub.add_argument("--repo", required=True)
            sub.add_argument("--attempt-id", required=True)
            sub.add_argument("--event", choices=("start", "end"), required=True)
            sub.add_argument(
                "--session-id",
                default=os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or "",
            )
            sub.add_argument("--status", choices=("passed", "failed", "blocked", "interrupted"))
            sub.add_argument("--end-reason", choices=sorted(end_reasons))
            sub.add_argument("--agent-id")
            sub.add_argument("--tool-use-id")
            sub.add_argument("--result")
        else:
            sub.add_argument("--decisions", required=True)
    sub = commands.add_parser("replace-setup")
    sub.add_argument("--contract", required=True)
    sub.add_argument("--successor-draft", required=True)
    sub.add_argument("--reason", required=True)
    sub.add_argument("--read-policy", required=True)
    sub.add_argument("--bootstrap-read-policy")
    check_mode = sub.add_mutually_exclusive_group()
    check_mode.add_argument("--check", action="store_true")
    check_mode.add_argument("--expect-check-sha256")
    sub.add_argument("--exclude-related-run", action="append", default=[])
    sub.add_argument("--legacy-repair-recovery", action="append", default=[], metavar="ABS_PATH@SHA256")
    sub.add_argument("--legacy-host-signers", metavar="ABS_PATH@SHA256")
    for name in ("capture", "delta"):
        sub = commands.add_parser(name)
        sub.add_argument("--repo", required=True)
        sub.add_argument("--scope", required=True)
        sub.add_argument("--out", required=True)
        if name == "capture":
            sub.add_argument("--exclude", action="append", default=[])
            sub.add_argument("--read-exclude", action="append", default=[])
        else:
            sub.add_argument("--baseline", required=True)
    sub = commands.add_parser("baseline")
    for flag in ("repo", "baseline", "path"):
        sub.add_argument("--" + flag, required=True)
    sub = commands.add_parser("match")
    sub.add_argument("--left", required=True)
    sub.add_argument("--right", required=True)
    sub = commands.add_parser("project-ignored-dependencies")
    for flag in ("manifest", "dependencies", "out"):
        sub.add_argument("--" + flag, required=True)
    sub = commands.add_parser("validate-findings")
    for flag in ("file", "repo", "manifest"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--round", type=int, required=True)
    sub.add_argument("--prior", action="append", default=[])
    sub = commands.add_parser("validate-applied")
    sub.add_argument("--file", required=True)
    sub.add_argument("--findings", required=True)
    sub = commands.add_parser("validate-slices")
    for flag in ("contract", "repo", "file"):
        sub.add_argument("--" + flag, required=True)
    sub = commands.add_parser("slice-transition")
    for flag in ("contract", "repo", "slice", "schedule", "file", "out"):
        sub.add_argument("--" + flag, required=True)
    sub = commands.add_parser("batch-start")
    for flag in ("contract", "repo", "schedule", "base", "baseline", "out"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--member", action="append", required=True)
    sub.add_argument("--scope", default=None)
    sub = commands.add_parser("batch-barrier")
    for flag in ("contract", "repo", "schedule", "start", "manifest", "results", "out"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--scope", default=None)
    sub = commands.add_parser("slice-gate")
    for flag in ("contract", "repo", "schedule", "initial", "manifest", "out"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--amendment", default=None)
    sub = commands.add_parser("validate-evidence")
    sub.add_argument("--file", required=True)
    sub.add_argument("--manifest", required=True)
    sub = commands.add_parser("validate-submission")
    for flag in ("contract", "repo", "matrix", "manifest"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--slice")
    sub.add_argument("--schedule")
    sub.add_argument("--deliverable-manifest")
    sub = commands.add_parser("review-fix-next")
    sub.add_argument("--contract", required=True)
    sub.add_argument("--repo", required=True)
    sub.add_argument("--capsule-path")
    recovery_source = sub.add_mutually_exclusive_group()
    recovery_source.add_argument("--blocked-phase-id")
    recovery_source.add_argument("--failed-retry-phase-id")
    sub.add_argument("--retry-phase-id")
    sub = commands.add_parser("snapshot-deliverables")
    for flag in ("contract", "repo", "out-dir"):
        sub.add_argument("--" + flag, required=True)
    sub.add_argument("--slice")
    sub.add_argument("--schedule")
    sub = commands.add_parser("amend-requirements")
    sub.add_argument("--contract", required=True)
    sub.add_argument("--file", required=True)
    for name in (
        "validate-contract",
        "validate-history",
        "review-budget",
        "transition",
        "complete",
        "packet",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("--contract", required=True)
        if name in ("transition", "packet", "validate-history", "review-budget"):
            sub.add_argument("--repo", required=True)
        if name == "transition":
            sub.add_argument("--file", required=True)
            sub.add_argument("--autonomous-deadline", action="store_true", help=argparse.SUPPRESS)
        if name in ("review-budget", "validate-history"):
            sub.add_argument("--slice")
        if name == "packet":
            sub.add_argument("--scope", required=True)
            sub.add_argument("--baseline", required=True)
        if name not in ("validate-contract", "validate-history", "review-budget"):
            sub.add_argument("--out", required=True)
    sub = commands.add_parser("phase")
    sub.add_argument("--autonomous-deadline", action="store_true", help=argparse.SUPPRESS)
    sub.add_argument("--contract", required=True)
    sub.add_argument("--file")
    sub.add_argument("--repo")
    sub.add_argument("--phase-id")
    sub.add_argument("--phase")
    sub.add_argument("--event")
    sub.add_argument("--status")
    sub.add_argument("--end-reason")
    sub.add_argument("--agent-id")
    sub.add_argument("--round", type=int)
    sub.add_argument("--tool-use-id")
    sub.add_argument("--attempt", type=int)
    sub.add_argument("--session-id")
    sub.add_argument("--at")
    sub.add_argument("--action")
    sub.add_argument("--previous-state-path")
    sub.add_argument("--previous-state-sha256")
    sub.add_argument("--gate-reservation-state-path")
    sub.add_argument("--gate-reservation-state-sha256")
    sub.add_argument("--integration-checkpoint-path")
    sub.add_argument("--integration-checkpoint-sha256")
    sub.add_argument("--checkpoint-path")
    sub.add_argument("--agent-operation-path")
    sub.add_argument("--review-source-policy", choices=("bound",))
    sub.add_argument("--checker-evidence-path", action="append", dest="checker_evidence_paths")
    sub.add_argument("--capsule-path")
    sub.add_argument("--repair-recovery-path")
    sub.add_argument("--recovery-phase-id")
    sub.add_argument("--finding-id")
    sub.add_argument("--slice-id")
    sub.add_argument("--out", required=True)
    sub = commands.add_parser("record-evidence")
    sub.add_argument("--autonomous-deadline", action="store_true", help=argparse.SUPPRESS)
    sub.add_argument("--contract", required=True)
    sub.add_argument("--repo")
    sub.add_argument("--batch")
    sub.add_argument("--stop-on-fail", action="store_true")
    sub.add_argument("--from-file", "--file", dest="from_file")
    sub.add_argument("--claim-id")
    sub.add_argument("--claim-assertion")
    sub.add_argument("--kind")
    sub.add_argument("--producer")
    sub.add_argument("--status")
    sub.add_argument("--command", dest="evidence_command")
    sub.add_argument("--exit-code", type=int)
    sub.add_argument("--assertion")
    sub.add_argument("--environment")
    sub.add_argument("--data-scope")
    sub.add_argument("--before-manifest")
    sub.add_argument("--after-manifest")
    sub.add_argument("--artifact", action="append", default=[])
    sub.add_argument("--reason")
    sub.add_argument("--out")
    sub = commands.add_parser("digest")
    sub.add_argument("--contract", required=True)
    mode = sub.add_mutually_exclusive_group(required=True)
    mode.add_argument("--repo")
    mode.add_argument("--all-repos", action="store_true")
    sub.add_argument("--verbose", action="store_true")
    for name in ("validate-run", "validate-submission", "record-evidence", "review-fix-next", "phase", "transition", "slice-transition", "slice-gate",
                 "snapshot-deliverables", "packet", "review-budget", "complete"):
        commands.choices[name].add_argument("--access-binding-stdin", action="store_true", help=argparse.SUPPRESS)
    return parser

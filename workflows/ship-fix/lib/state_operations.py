"""Dispatch source capture and artifact validation operations."""

from pathlib import Path
from typing import Any, NamedTuple


class StateOperationsAccess(NamedTuple):
    applied: Any
    baseline: Any
    capture: Any
    checked_manifest: Any
    delta: Any
    evidence: Any
    findings: Any
    guard_excluded_path: Any
    load: Any
    match: Any
    project_ignored_dependencies: Any
    scope_paths: Any
    write_once: Any


def dispatch(args, *, access):
    applied = access.applied
    baseline = access.baseline
    capture = access.capture
    checked_manifest = access.checked_manifest
    delta = access.delta
    evidence = access.evidence
    findings = access.findings
    guard_excluded_path = access.guard_excluded_path
    load = access.load
    match = access.match
    project_ignored_dependencies = access.project_ignored_dependencies
    scope_paths = access.scope_paths
    write_once = access.write_once
    if args.command == "capture":
        pinned = bool(args.read_exclude)
        scope = guard_excluded_path(Path(args.scope).absolute(), args.repo, args.read_exclude, pinned=pinned)
        out = guard_excluded_path(Path(args.out).absolute(), args.repo, args.read_exclude, pinned=pinned)
        write_once(out, capture(args.repo, scope_paths(scope, pinned=pinned), args.exclude, args.read_exclude),
                   pinned=pinned)
    elif args.command == "project-ignored-dependencies":
        write_once(args.out, project_ignored_dependencies(args.manifest, args.dependencies))
    elif args.command == "baseline":
        baseline(args.repo, args.baseline, args.path, pinned_directory=args.baseline,
                 policies=getattr(args, "_read_policy", ()))
    elif args.command == "delta":
        write_once(args.out, delta(args.repo, args.baseline, scope_paths(args.scope)))
    elif args.command == "match":
        match(checked_manifest(args.left), checked_manifest(args.right))
    elif args.command == "validate-findings":
        findings(load(args.file), args.repo, args.round, checked_manifest(args.manifest),
                 [load(path) for path in args.prior])
    elif args.command == "validate-applied":
        applied(load(args.file), load(args.findings))
    else:
        evidence(load(args.file), checked_manifest(args.manifest))
    print("OK: " + args.command)

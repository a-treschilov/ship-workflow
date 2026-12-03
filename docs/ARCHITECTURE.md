# Architecture

`ship-workflow` is a snapshot-distributed workflow package. A project installs a tagged copy into its
`.agents/` directory, and the installed skills, protocol, roles, helpers, and hooks read only from that tree.
The package repository is not a project and does not keep run state.

## Package layout

```text
workflows/ship-fix/
  PROTOCOL.md          canonical lifecycle, schemas, budgets and telemetry rules
  DEFAULT-REVIEW.md    fallback review criteria with stable pass IDs
  HOST-ADAPTERS.md     mapping from workflow operations to host capabilities
  scripts/             lifecycle validators, artifact helpers and run-check executor
  lib/                 internal criteria and scope validation and state CLI parsing
  hooks/               trusted-command adapters
skills/
  ship/                approved-plan workflow
  fix/                 bug-brief workflow
  ship-analyze/        read-only run analysis
roles/                 implementer, reviewer, plan-checker, slicer behavior
platforms/             host-native role metadata for Claude Code and Codex
install/               installer and per-project configuration templates
docs/                  human and AI documentation for this repository
```

The installer preserves one canonical runtime path:

```text
.agents/workflows/ship-fix/scripts/<script>.py
```

Skills, protocol text, and hooks use that relative path from the project root. Do not make helpers discover
themselves through a fixed number of parent directories. `agent_models.py` and `trusted_policy.py` resolve the
project root from `SHIP_ROOT`, then from the nearest marker (`.agents/agent-models.yaml` or the installed
`ship_state.py`), and only then fall back to their own location.

## Runtime components

Run Explorer is an optional read-only local HTTP viewer. The project-root `./ship-view` launcher starts
`ship_view.py`, which reads run artifacts and invokes the installed `ship-analyze` in the background for
metrics and evidence. It binds loopback, serves bundled browser assets and does not write run history. A recorded
open phase is an incomplete boundary, not proof that an agent is active. The raw artifact endpoint is confined to the run.
When a JSON artifact cannot be read, the viewer identifies it as unavailable or labels its own last readable
copy; unrelated artifacts continue to update. It never repairs or changes run files.
Phase timestamps with unexpected types are unavailable and produce a warning while other phases remain visible.
Run-local artifact reads use descriptor-pinned directories and reject symlinks, including when a file changes
between enumeration and opening. Run analysis uses the same restriction for run-local metadata and qualitative evidence.
The analyzer also hashes paths named by recorded artifact seals, which can include source files outside the run.
The browser uses separate modules for API requests, shared UI state and the overview, analytics and activity views.
The analyzer treats JSON values of an unexpected type as unavailable. Run selection falls back to directory
modification time when a recorded start time has no timezone. Phase validation hashes the bytes it parsed.
The overview summarizes the observation window, estimated run cost, token usage and repository and slice progress. Analytics shows phase and orchestrator usage and pricing details. Activity shows repository states, findings and recorded phase durations, with raw artifacts on demand. Repository costs aggregate all attributed agent phases for that repository, including its slices. Slice costs aggregate attributed agent phases by repository and slice. Run-wide phases and orchestrator usage remain in the observed run total. USD is rounded to cents for display while underlying amounts retain precision.
New runs store normalized usage observations in `usage.json`. Lifecycle helpers and host hooks publish them
under the run lock, while the analyzer and Explorer read retained measurements without modifying the run.
Context usage, when available, is a timestamped Codex orchestrator input and window snapshot.

| Component | Responsibility | Must not do |
| --- | --- | --- |
| `ship_state.py` | Report the next repo review repair action; capture source, baselines and deltas; validate contracts, findings, evidence, slices and history; apply transitions, phase telemetry, budgets and completion | Execute checks or dispatch agents |
| `ship_artifacts.py` | Implementer-side mechanics: task files, first-touch backups, declared check runs, evidence records, matrices, applied results, capsules | Decide semantic success or run independent gates |

`begin-edit` prepares first-touch records. `scope-check` compares prepared paths with their baselines and
records confirmed changes in the cumulative touched scope. Its adjacent journal permits retry after an
interrupted update and retains confirmed paths after later restoration.
| `ship_run_checks.py` | Orchestrator-side execution of declared `argv` checks; saves logs, real exit codes, before/after manifests and bound evidence | Decide that a failed command passed |
| `ship_checks.py` | Opt-in single declared check execution with an explicit execution spec and digest | Become the default `/ship` executor |
| `ship_workflow.py`, `ship_store.py` | Versioned lifecycle validation, transition rules and descriptor-based STORE observations | Launch agents or execute project code |
| `lib/guarded_artifacts.py` | Apply inherited read policies to artifact and path access | Execute project checks or publish state |
| `lib/store_bindings.py` | Validate external STORE declarations and guarded file bindings | Publish deliverables or bypass read exclusions |
| `lib/check_inputs.py` | Snapshot and compare declared check inputs at execution boundaries | Execute checks or certify their results |
| `lib/deliverables.py` | Select, snapshot and validate local and STORE deliverables | Decide semantic acceptance |
| `lib/evidence_bindings.py` | Validate execution and check-input bindings in evidence | Execute checks or judge acceptance |
| `lib/evidence_proofs.py` | Validate requirement, gate and finding evidence against bound source | Execute checks or judge semantic acceptance |
| `lib/evidence_batch.py` | Prepare and publish evidence batches with per-record results | Overwrite existing evidence |
| `lib/evidence_record.py` | Prepare evidence records and bind their supporting artifacts | Publish evidence or judge semantic acceptance |
| `lib/review_decisions.py` | Validate and audit decisions on review findings | Rewrite review history |
| `lib/digest.py` | Build read-only lifecycle and evidence summaries | Publish state or execute checks |
| `lib/completion.py` | Validate completion and publish its certificate | Execute checks or judge acceptance |
| `lib/repo_recovery.py` | Inspect interrupted repository repairs and prepare their continuation | Rewrite history or reset budgets |
| `lib/repo_recovery_evidence.py` | Validate evidence for reserved repository repair retries | Publish lifecycle state |
| `lib/repo_transition.py`, `lib/slice_transition.py` | Validate and publish repository and slice lifecycle transitions | Execute checks or launch agents |
| `lib/slice_coordination.py`, `lib/slice_scheduling.py` | Validate slice integration, gates, schedules and parallel batches | Launch agents or execute checks |
| `lib/scope.py` | Match approved path scopes and detect potentially overlapping scopes | Read repository files or validate lifecycle state |
| `lib/contract_rules.py` | Validate checks, prerequisites and acceptance criteria | Register amendments or alter run history |
| `lib/contract_validation.py`, `lib/amendments.py` | Load contracts and validate or register approved amendments | Execute checks or judge acceptance |
| `lib/history_audit.py` | Audit recorded lifecycle history and predecessor budgets | Recapture historical source or publish state |
| `lib/setup_replacement.py` | Validate and publish setup replacement transactions | Rewrite predecessor history |
| `lib/replacement_history.py`, `lib/predecessor_reservations.py` | Audit replacement history and prepare predecessor reservations | Publish lifecycle transitions |
| `lib/legacy_recovery.py` | Validate signed legacy repair observations and reconcile predecessor work | Rewrite historical records |
| `lib/gate_lineage.py` | Account for gate-fix work across audited predecessor histories | Read history without the caller's inherited read policy |
| `lib/slice_history.py` | Audit slice transitions, seals and predecessor budgets | Rewrite historical slice states |
| `lib/repo_history.py` | Audit recorded repository transitions, counters, recovery seals and completion certificate bindings | Recapture historical source or publish state |
| `lib/history_reader.py` | Read ordered repository and slice lifecycle events under inherited policies | Mutate historical artifacts |
| `lib/git_index.py` | Parse Git index, tree and configuration data during guarded capture | Enumerate repository paths or execute Git |
| `lib/predecessor_telemetry.py` | Validate predecessor phase envelopes during setup replacement | Publish reservations or change history |
| `lib/predecessor_phases.py` | Reconcile predecessor repair phases with charged states and retry evidence | Publish reservations or rewrite history |
| `lib/phase_events.py` | Validate and record phase boundaries and their evidence bindings | Rewrite published phase records or lifecycle history |
| `lib/recovery_reservation.py` | Inspect pending repository repair reservations and their phase status | Spend repair budget or publish state |
| `lib/recovery_dependencies.py` | Validate repository and writer observations bound to a repair retry | Change the observed repositories or their history |
| `lib/review_budget.py` | Derive repository review-fix budgets from sealed grants and predecessor history | Create approvals or change repair counters |
| `lib/budget_continuity.py` | Validate approved budget carryover against predecessor audits | Reset budgets or rewrite predecessor history |
| `lib/related_runs.py` | Reconcile locally discovered related runs and replacement lineages | Modify related run history |
| `lib/lifecycle_rules.py` | Define versioned transition maps and repair budget defaults | Apply transitions or certify work |
| `lib/transition_inputs.py` | Validate repository and slice transition inputs | Capture source or publish lifecycle state |
| `lib/repo_edits.py` | Apply repository repair transition rules and collect evidence seals | Publish lifecycle state or execute project checks |
| `lib/state_cli.py` | Define the state helper command-line arguments | Execute commands or apply lifecycle rules |
| `ship_usage_capture.py`, `ship_usage_store.py` | Normalize host usage and atomically merge run-local observations under the lifecycle lock | Persist prompts or raw transcripts |
| `roundtrip_audit.py` | Read-only transcript audit for batching and tool-call patterns | Rewrite transcripts or run state |
| `agent_models.py` | Validate and initialize model profiles, generate native Claude and Codex role files, and detect drift | Guess an unavailable model or alias |
| `ocx_models.py` | Refresh the optional OCX model catalog and Claude aliases | Change role assignments |
| `trusted_policy.py` | Conservative auto-approval for a simple helper or repository-bound test/lint command | Approve shell composition, expansion, redirection or unknown commands |

Check runners support a JSON summary of selected checks, phase status and artifact references. Analyzer wait
metrics use identified Codex wait results and real root requests within the session observation window.

Completion reads slice histories through pinned directories, and transitions use pinned access for repository
and slice histories. Parallel batch directories and start records also use pinned access. Transition requests,
batch inputs, review decisions, amendments and slice integration artifacts are read under the contract's inherited
read policy.

The trusted-command policy is an allowlist, not a sandbox. Commands outside it fall through to the host's normal
permission prompt. The hook entry points `claude_pre_tool_use.py` and `codex_pre_tool_use.py` use
`hook_adapter.py` to normalize their common payload and return the native response shape.
Codex transcript discovery, attribution and cumulative request accounting live in
`skills/ship-analyze/codex_accounting.py`. The analyzer merges retained usage observations in
`skills/ship-analyze/usage_merge.py`. Shared usage fields and agent-phase names are defined in
`skills/ship-analyze/usage_types.py`; the analyzer loads these modules from the installed skill directory.

Workflow dispatch omits worktree isolation so the author and reviewer share the current source. Claude retains its normal worktree behavior for other tasks.

## Lifecycle

`PROTOCOL.md` is the source of truth. The core path is:

```text
host capability inspection -> run initialization -> contract setup -> preflight -> implementation -> pre-review -> fresh review
         -> gates -> acceptance assessment -> verified -> completion certificate
```

A review repair inserts `needs-fix` and `edited-unverified`, then requires a fresh review and rerun of affected
gates. A gate repair follows the same rule. The orchestrator owns independent pre-review checks and final gates;
the implementer owns targeted checks and its completion matrix. The checker owns the requirement assessment.

At review-budget exhaustion, a user may accept the current open findings for a repo or slice. The immutable
decision binds the exact review and source. Findings remain open in reports and the completion certificate.
Before exhaustion, a user may explicitly defer an eligible Suggestion for the current review and source. Other
findings continue through repair and every decision remains in the completion certificate.
Required gates and acceptance evidence still apply.

The orchestrator may split a large repository scope into approved slices. Slices have independent state
histories and budgets, but the final repository review still reads the whole scoped diff and may reopen an
accepted slice when a later edit invalidates it.

When approved integration repairs reach slice acceptance before the repo repair is recorded, the repo can
append an `edited-unverified` state using the original review, sealed slice checkpoint chains and a current
slice gate. The transition spends one repository repair pass and starts the usual whole-repo review cycle.
Historical validation uses the accepted state versions recorded by the gates.

## State and evidence

A run lives in a unique directory under `plans/.ship-runs/` or `plans/.fix-runs/`. It contains:

- `run.json` and an immutable `contract.json`;
- numbered repository state records such as `app/state-3.json`;
- telemetry events, evidence records, review rounds, applied results and task files;
- optional slice histories and approved slice schedules;
- `completion.json` after every mandatory criterion is verified.

For new runs, `init-run` exclusively creates the directory and atomically publishes valid metadata. `validate-run`
records a run-wide setup phase around contract and slice-schedule validation, including failures; it does not
assert that preflight or any project check passed. `validate-contract` remains read-only for historical runs.
For large ship plans, slicer proposal boundaries bind the draft, plan snapshot and run metadata before the
human-approved schedule and proposal evidence are sealed into the final contract. Runs with slicer telemetry
cannot participate as either side of setup-only replacement.
Setup-only runs can be closed with a sealed replacement binding. The successor retains the original setup
artifacts and independently accounts for all lifecycle predecessor budgets. The closure does not certify work.
The read-only replacement check audits the proposed successor without publishing it. A successful check returns
a hash that publication can verify after locking. Replacement freezes the supplied bootstrap read policy in
the successor, and predecessor-based review binds the original first-touch base to the current review packet.
Legacy recovery declarations are bound to predecessor history and independently signed host observations.
`validate-run` writes a per-attempt contract seal alongside its setup events. Historical runs without that
seal bind the contract when they are replaced. External work helpers record an activity marker before they
execute so that a concurrent replacement cannot overlook their work.

State transitions recapture source and verify earlier seals. Write-once JSON helpers publish complete files
atomically using a temporary file in the destination directory. Process interruption can leave a temporary
file; ordinary writes do not guarantee persistence across power loss. Setup replacement publication syncs its
file and directory. Artifacts are write-once; a correction is a new
artifact, not an edit to history. Source files are bound by the manifest recorded in the event, while logs,
reviews and other immutable proof are bound by hash. A later authorized edit makes earlier source proof stale;
it does not make prior logs mutable.

Contracts declare the criteria, non-goals, required gates, preflight checks, pre-review checks, rubric passes,
prerequisites and cross-repo bindings. Evidence records name a producer, kind, status, command or assertion,
environment, data scope, before/after manifests and bounded artifact paths. Hash freshness is not semantic
proof; a matching manifest only shows that the evidence was captured against the current source.

An explicitly approved requirement addition for a started multi-repository fix is a separate write-once
run artifact bound to the frozen contract and each repository's audited state. Effective criteria include the
addition. New criteria require current evidence and independent acceptance, with dependency manifests for
cross-repository proof. Existing history, reviews, gates, grants and repair budgets remain authoritative.

Optional contract read exclusions prune the untracked walk and filter tracked names in Git before it emits
them. Restricted capture isolates the index, HEAD and ignore configuration, expands only allowed sparse
trees and uses directory descriptors to prevent symlink swaps during reads. Nested policies apply to
parent captures and historical audits. See the
[source capture rules](../workflows/ship-fix/PROTOCOL.md#submission-validation) for the Git and filesystem
boundaries.
Successor budget continuity records bind the latest predecessor state, the SHA-256 of its audited history and
the explicit user decision. Historical schedule validation uses the already loaded predecessor contract.
Repair telemetry can bind source observations at each boundary. Replacement audits use these observations,
sealed retry records and, for partial slice repairs, the recorded unfinished-finding checkpoint and recovery
evidence to reconcile actual repair work with lifecycle counters. Ambiguous histories remain blocked.
Repo partial review-fix recovery binds the original review and blocked attempt to one reserved retry pass,
then seals both attempts and their finding evidence in the charged lifecycle state.
Budget and digest reports subtract the reservation and show the retry's observed phase status. A failed
reserved retry can continue against the unchanged source through a sealed chain, retaining one pass until
the successful transition. New finding observations bind the active retry and participating repo states.
Related-run discovery belongs to active contract validation. The repo gate-fix budget follows the historical links and counts each predecessor's local
repair events once. The combined allowance is two attempts. A contract can assign a deliverable to slice
pre-review or whole-repo pre-review. Whole-repo certification includes every deliverable. Small files use
run-local snapshots. An approved external STORE uses descriptor-based streaming and sealed version manifests,
with separate before and after observations for declared check inputs. Live certification checks the published
versions. Historical audits verify the recorded seals. Semantic acceptance still requires independent evidence.

## Roles

| Role | Scope | Independence |
| --- | --- | --- |
| `implementer` | Edits one assigned repository or slice; runs targeted checks; writes matrix and capsule | Fresh context for each repair; never certifies independent review |
| `reviewer` | Reads the scoped diff and consumers; writes immutable findings and dispositions | Fresh context; no source edits |
| `plan-checker` | Judges the approved requirement against final source and version-bound evidence | Read-only; no general code re-review |
| `slicer` | Proposes dependency-ordered slices and write scopes | Read-only; a human approves the schedule |

Native role files are generated from `roles/`, `platforms/` and `.agents/agent-models.yaml`. The shared role text
is the behavior source; host files only carry native syntax, tools, permissions and model selection.
The template's `ocx_models` section defines the optional OCX profile; initialization copies it to `models` only
when all current assignments inherit. Existing project configuration remains authoritative on upgrade.

## Invariants

- Workflow helpers run as one standalone command from the project root. Do not combine them with `cd`,
  assignments, command substitution, loops, pipelines, redirections or unrelated commands.
- The orchestrator never fabricates an agent result, evidence, exit code, session ID or phase end.
- A blocked, interrupted, capped or unverified state is reported as such. It is not converted into success by
  starting a replacement run.
- Review and gate budgets never reset through a new directory. Successor runs carry historical usage explicitly.
- Identified related repo runs are checked across both local run directories; recovery decisions reconcile
  audited independent histories without rewriting them. Legacy and missing histories still require human discovery.
- Requirements and non-goals cannot be changed during execution. Scope or requirement amendments require the
  documented user approval artifacts.
- The final completion certificate must bind every assigned repository, mandatory criterion and dependency
  version after the last change.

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
| `ship_run_checks.py` | Orchestrator-side execution of declared `argv` and legacy shell `command` checks; saves logs, real exit codes, before/after manifests and bound evidence | Decide that a failed command passed |
| `lib/scenario_observation.py` | Classify an explicit scenario's observed symptom and launch result; support the diagnostic scenario observation command | Publish lifecycle evidence or certify reproduction |
| `lib/static_check_result.py` | Validate an independent static inspection response against declared checks and captured sites | Treat a response alone as lifecycle evidence or empirical proof |
| `lib/autonomous_static_checks.py` | Dispatch source-bound independent static checks and prerequisites and record their checker evidence | Advance a lifecycle transition or substitute for empirical checks |
| `lib/static_check_proof.py` | Revalidate a static observation against the checker response, source and operation | Accept an unsealed historical record or advance the lifecycle |
| `lib/autonomous_scenario_operation.py` | Run and reconcile locked scenario observations, seal retry history and materialize source-bound empirical evidence for the checker | Advance the lifecycle or independently certify acceptance |
| `lib/check_paths.py` | Map check IDs to deterministic runner artifact paths, isolating IDs unsuitable as file names | Change the ID bound to check evidence |
| `lib/operation_journal.py` | Record an external operation's intent and actual process result, and detect incomplete or modified output | Infer the result of an interrupted operation or certify its meaning |
| `lib/agent_result.py` | Extract identified final results from Codex JSONL and Claude Code JSON output | Infer a final result from incomplete output |
| `lib/agent_assessment_result.py` | Decode a checker's returned assessment and bind its identity and phase | Validate acceptance evidence or certify a repository |
| `lib/agent_assessment.py`, `lib/agent_assessment_proof.py` | Validate a state-bound checker's assessment and audit its operation binding | Infer missing requirement proof or repair a plan gap |
| `lib/agent_command.py` | Build non-interactive commands from installed role configuration | Run agents or decide lifecycle transitions |
| `lib/agent_operation.py` | Connect an installed host role to a journaled worker and read its identified result | Interpret the result as a completed lifecycle transition |
| `lib/cross_repo_observation.py` | Bind a checker's shared criteria to verified producer histories and exact source manifests | Infer a cross-repository claim from hashes or authorize missing handoffs |
| `lib/non_git_inventory.py` | Preserve a stable, policy-limited initial non-Git inventory and validate later observations | Attribute an unfamiliar change to an agent or replace independent review |
| `lib/worktree_inventory.py`, `lib/inventory_baselines.py`, `lib/git_worktree_inventory.py` | Capture permitted Git worktrees and preserve and audit initial baselines with shared inventory primitives | Read excluded paths or certify unregistered work |
| `lib/git_initial_author.py`, `lib/git_protected_baselines.py`, `lib/git_writer_proof.py` | Bind unsliced Git author and repair phases and preserve Git-invisible work before dispatch | Attribute unfamiliar work to an author or accept unreviewed changes |
| `lib/agent_phase.py` | Connect recorded lifecycle phase boundaries to journaled agent operations and bind autonomous implementation to its ready state | Turn a delivered agent result into acceptance evidence |
| `lib/repository_locks.py` | Name local repository locks shared across agent operations | Decide lifecycle transitions or infer that outside processes obey the locks |
| `lib/process_guard.py` | Keep repository locks while a dispatched process group exists, including after its operation worker exits | Infer the process's result or stop external services |
| `lib/agent_operation_evidence.py` | Revalidate phase-bound operation artifacts before sealing repair transitions | Decide whether an agent's code or review is correct |
| `lib/runtime_access.py` | Apply the contract's read exclusions to autonomous runtime paths | Alter a contract or bypass the state helper's guarded access |
| `lib/agent_review.py`, `lib/agent_review_response.py` | Record and normalize a read-only reviewer's returned result and observations | Certify an unvalidated review or execute empirical checks |
| `lib/agent_review_proof.py` | Bind a materialized review to the independent reviewer's sealed response and audit historical bindings | Recapture historical source or replace finding-evidence validation |
| `lib/autonomous_review.py` | Prepare and advance one journaled repository review with bounded technical retries through the existing lifecycle transition | Supervise a whole run, retry substantive blockers, or conduct slice review |
| `lib/autonomous_gates.py` | Run and recover whole-repository preflight, pre-review checks and gates against a locked source version, combining executable results with separately authenticated static observations | Perform static inspection or supervise a whole run |
| `lib/autonomous_implementation.py`, `lib/agent_implementation_retry.py`, `lib/author_preintent_retry.py`, `lib/agent_implementation_proof.py` | Run an initial whole-repository author, reconcile confirmed unstarted launches, preserve scope-checked partial edits across eligible technical retries and bind each source snapshot, handoff and capsule to the implemented state | Retry substantive blockers, implement slices, or certify requirements |
| `lib/slice_author_preintent.py`, `lib/slice_author_retry.py` | Retire confirmed unstarted slice authors and audit their source-bound attempt chain | Treat uncertain workers as absent or bypass slice acceptance |
| `lib/autonomous_repair.py`, `lib/repair_preintent_retry.py`, `lib/agent_repair_proof.py` | Run and audit a budgeted whole-repository review repair, reconcile unstarted launches and preserve eligible unsubmitted partial work across technical retries | Retry substantive blockers, repair gates or plan gaps, or accept findings |
| `lib/gate_author_preintent.py`, `lib/gate_author_retry.py` | Retire confirmed unstarted gate or plan-gap authors and select eligible partial repairs, binding source, scope, budget and failure evidence | Retry a possibly active worker or accept an author-reported blocker |
| `lib/autonomous_gate_repair.py`, `lib/agent_gate_repair_proof.py` | Run and audit a budgeted unsliced pre-review, gate or plan-gap repair, including eligible partial technical retries and the author's capsule | Repair unsupported checks or certify the changed source |
| `lib/autonomous_assessment.py` | Run an independent checker with bounded technical retries and submit a validated assessment or retain a gap, including effective fix additions | Repair unmet requirements itself or invent evidence |
| `lib/autonomous_matrix_refresh.py`, `lib/agent_matrix_refresh_proof.py` | Obtain source-bound mappings for missing approved fix additions and audit the returned matrix and retry history | Certify a new requirement or replace prior matrix evidence |
| `lib/autonomous_amendment_probe.py`, `lib/autonomous_amendment_execution.py`, `lib/autonomous_amendment_evidence.py`, `lib/amendment_check_retry.py` | Select, execute and bind empirical checks for approved fix additions; retire confirmed pre-intent worker failures before retrying | Treat failed checks as passed or accept an unbound command |
| `lib/autonomous_check_protection.py` | Preserve permitted pre-existing repository files before an autonomous amendment check and detect their changes | Replace user files automatically or read excluded paths |
| `lib/preintent_retirement.py`, `lib/agent_preintent_retry.py` | Retire confirmed pre-intent worker failures under the dispatch lock for amendment checks, matrix refresh, repository and slice review, and checker operations | Decide whether a failure is retryable or certify work |
| `lib/bootstrap_preintent_retry.py` | Bind a failed bootstrap launch to the original configuration, deadline and diagnostic before bounded retry | Restart an uncertain bootstrap worker or create a replacement run |
| `lib/bootstrap_receipt.py` | Frame and validate a request-bound bootstrap target locator in captured output | Prove controller start or completion, or accept conflicting evidence |
| `lib/controller_binding.py` | Carry the selected contract hash and inherited read policy through a controller step; temporarily add read restrictions without changing the selected worker binding | Replace durable operation evidence or authorize an uncertain retry |
| `lib/worker_lock_identity.py` | Retain and verify the original operation-lock identity for new bound preflight workers | Prove descendant exit or retrofit an identity to historical work |
| `lib/preflight_preintent_retry.py` | Bind retired preflight, repository and slice pre-review launches to their state, phase and diagnostic before bounded retry | Treat the failed launch as passing check evidence |
| `lib/preflight_recovery.py` | Bind separately authorized preflight rechecks to the initialized state and earlier failed operations or retired launches | Assert that a reported correction or failed check passed |
| `lib/recovery_probe.py`, `lib/scenario_recovery_probe.py`, `lib/recovery_ledger.py` | Observe declared check or scenario dependencies and serialize bounded, source-bound recovery requests | Treat a correction or an uncertain probe as a passing check |
| `lib/gate_preintent_retry.py` | Bind a retired gate launch to its state, task and diagnostic before bounded retry | Treat the failed launch as passing gate evidence |
| `lib/autonomous_slice_plan_gap.py`, `lib/slice_plan_gap_*.py` | Route assessed gaps to approved contributors or, for later fix additions, original scoped authors; bind checkpoints, recheck slices and audit the assembled recovery | Certify an unmet criterion or treat an unreviewed slice as accepted |
| `lib/autonomous_setup.py`, `lib/autonomy_scope.py` | Initialize a prepared contract from a frozen scope descriptor and audit its binding | Extract requirements or scope from an input plan, or create a run and contract |
| `lib/autonomous_context.py` | Capture the exact approved input and build an incomplete proposal skeleton under the caller's read policy | Extract requirements, authorize execution or create a run |
| `lib/autonomous_planner.py` | Start or rejoin a journaled read-only proposal role, retry technical failures and bind its response to the approved input | Validate semantic completeness or create a run |
| `lib/autonomous_slicer.py`, `lib/autonomous_slicer_selection.py`, `lib/autonomous_slicer_candidate.py` | Observe an independent slicer, verify its proposal and bind a validated sequential schedule into the bootstrap | Invent approval, widen the approved requirements or certify implementation |
| `lib/autonomous_slice*.py`, `lib/slice_author_binding.py`, `lib/slice_author_retry.py`, `lib/slice_repair_retry.py` | Implement, check, review and integrate supported sequential slices, preserving source and retry evidence | Run parallel batches or waive whole-repository review and acceptance |
| `slice_source_scope_record` in `scripts/ship_workflow.py` | Bind existing ignored files in approved Git slice scopes to the initial source and schedule | Rebase source after initialization or change write permissions |
| `lib/agent_slice_implementation_proof.py`, `lib/agent_slice_repair_proof.py`, `lib/slice_adoption_proof.py`, `lib/slice_integration_matrix.py` | Audit slice authors, repairs, adopted baselines and accepted contributions before repository integration | Turn a slice contribution into verified whole-criterion evidence |
| `lib/slice_gate_failure.py`, `lib/slice_gate_reservation.py`, `lib/slice_gate_retry.py`, `lib/agent_slice_gate_proof.py` | Bind failed slice checks, reserve shared gate-fix budget and audit the original author's repair, retry chain and recognized non-Git adoptions | Treat incomplete checks or unfamiliar work as verified |
| `lib/autonomous_slice_repo_repair.py`, `lib/slice_repo_repair_*.py`, `lib/agent_slice_repo_repair_proof.py` | Route whole-repo findings to slice owners, reserve one repo pass, bind original authors and evidence, recheck dependents and reconstruct the recovery | Invent authorizations or accept unowned or unverified work |
| `lib/slice_failed_check_attribution.py`, `lib/slice_failed_check_result.py`, `lib/slice_failed_check_routing.py`, `lib/slice_failed_check_proof.py` | Independently observe failed whole-repo checks and audit uniquely owned paths and dependent slices | Authorize a writer or certify a failed check |
| `lib/slice_failed_check_authorization.py`, `lib/slice_failed_check_reservation.py` | Bind attributed paths to original authors, reserve gate-fix budget and audit historical settlement evidence | Dispatch an author, recheck dependencies or complete repair |
| `lib/slice_failed_check_checkpoint.py` | Bind a selected slice's turn to accepted siblings, original author and captured source | Dispatch an author or accept the repair |
| `lib/slice_failed_check_dispatch.py`, `lib/autonomous_slice_failed_check.py` | Dispatch the original author's scoped repair and recheck affected slices | Authorize an unconfirmed operation or bypass repair budgets |
| `lib/slice_failed_check_phase.py`, `lib/slice_failed_check_retry.py`, `lib/agent_slice_failed_check_proof.py` | Validate the original author, confirmed pre-intent retry evidence and historical repair proof | Authorize an uncertain retry or bypass settlement evidence |
| `lib/author_host_diagnostic.py` | Report a live host-executable condition against an exhausted, retired initial-author or repository-reviewer launch | Publish immutable recovery evidence, establish causation or authorize a retry |
| `lib/author_recovery_probe.py`, `lib/author_recovery_proof.py` | Journal and audit a bounded correction of that executable in the original run | Establish why launch failed or certify implementation |
| `lib/reviewer_recovery_probe.py`, `lib/reviewer_recovery_proof.py` | Bind an exhausted repository reviewer's host correction and extra retries to the shared recovery ledger | Treat a correction as an independent review |
| `lib/autonomous_bootstrap.py` | Detach proposal-to-controller setup and rejoin a recorded bootstrap | Automate unsupported lifecycle stages or certify acceptance |
| `lib/autonomous_proposal.py` | Compile an untrusted setup proposal using caller-owned authorization, repository mapping, read policy and rubrics | Extract a plan, publish a run, or certify semantic completeness |
| `lib/autonomous_publication.py` | Publish and validate a compiled candidate in its bootstrap-bound initialized run | Create that run, extract a plan or start execution |
| `lib/autonomous_prepare.py` | Select project rubrics, invoke the caller's slicer resolver when requested and prepare a bound run | Extract a plan or certify semantic completeness |
| `lib/autonomous_existing.py` | Detect and validate an exactly matching autonomous predecessor before creating a run | Merge ambiguous histories, reinterpret a legacy run or reset budgets |
| `lib/autonomous_schedule.py` | Choose supported lifecycle steps, preserve the original run deadline and reconcile verified completion and eligible plan archival | Complete every lifecycle stage |
| `lib/autonomous_archive_review.py`, `lib/archive_coverage.py` | Bind an independent whole-plan and selected-scope inventory to a revalidated certificate and accepted criteria | Infer the inventory is exhaustive or move a plan |
| `lib/archive_preparation.py`, `lib/plan_links.py` | Prepare an immutable, link-rebased archive candidate for a fully covered plan | Move the live plan or update indexes |
| `lib/archive_indexes.py` | Inventory permitted Markdown references and stage link-update previews | Decide whether ambiguous mentions are indexes or alter live files |
| `lib/archive_index_selection.py`, `lib/autonomous_index_review.py` | Independently classify every source-bound archive reference candidate | Publish index changes |
| `lib/archive_transaction.py`, `lib/archive_index_swap.py`, `lib/autonomous_archive_publication.py` | Publish reviewed archive and index changes under locks with restartable checkpoints | Waive stale or conflicting evidence |
| `lib/archive_evidence.py`, `lib/archive_history.py`, `lib/archive_certificate_guard.py` | Replay archived evidence and prevent metadata writes that invalidate certification | Trust a missing plan without a verified archive transaction |
| `lib/autonomous_supervisor.py` | Run the scheduler, report status, stop gracefully and reobserve supported recorded workers under their original binding | Kill in-flight guarded work or claim that unsupported stages completed |
| `lib/supervisor_guard.py`, `lib/supervisor_anchor.py`, `lib/supervisor_emergency_guard.py`, `lib/supervisor_guard_recovery.py` | Bound and restart the controller process group, retain its identity and guard lock through cleanup, and recover unexpected guard exits | Kill separately guarded operations or fabricate lifecycle progress |
| `lib/controller_recovery.py`, `lib/bootstrap_recovery.py` | Record unexpected controller or bootstrap exceptions and bound retries to durable state or proposal revision | Retry reported blockers or alter lifecycle evidence |
| `ship_run.py` | Bootstrap the default autonomous `/ship` and `/fix` flow, control the detached controller and record bounded recovery requests | Certify unsupported phases or bypass lifecycle evidence |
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

While the host agent is active, the skill's blocker procedure investigates stopped controller results and attempts
available authorized corrections before resuming the same run. This host-level reasoning is separate from the
detached supervisor and cannot operate after the supervising host has stopped. Operation status preserves explicit
blocker reasons from observed completed reviewer and supported repair responses; the stored status does not
substitute for the original operation evidence.
Controller status also retains the scheduler's lifecycle stage and available operation observations.
For new bound preflight workers, the request and intent seal the original lock identity. An active host can retain
the start configuration hash and use it with the original contract selection and policy to reobserve an empirical
failure or record a bounded preflight correction. The worker, repository, gate and run locks are retained through
recovery publication; missing identities remain uncertain. Bound resume revalidates a recorded preflight, unavailable pre-review/gates dependency, or retired initial-author or reviewer host correction
before restarting the original controller; it does not prove that uncooperative writers cannot replace files between filesystem operations.
For integrated-slice attribution, the active controller records the selected operation before dispatch and before
each observation. The guard checks surviving attribution artifacts under the original policy before settling an
interrupted controller; a confirmed observer can restore its missing phase end after revalidating its original binding,
while uncertain evidence remains blocked without a new technical retry. Bound resume can rejoin an orderly stopped
attribution observation when the original policy has no read exclusions. The direct start path still cannot safely
inspect a missing status or resume that observation without a trusted original policy.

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
For supported autonomous recoveries, a source-bound reservation precedes edits and survives controller restarts.
The original user authorization covers the routed work, and the historical audit replays the exact review,
operation, retry boundaries, evidence and slice versions. The reservation is consumed only when the repo
records its repair; it cannot be carried into a successor as an unused budget.
If an owning slice's independent re-review finds another issue, its original author can use the normal slice
repair budget and a separate verification-only task to refresh the original repo finding against the new source.
The audit binds this task to the reserved integration, author phase and evidence; it cannot authorize source edits.
When multiple authors edit slices, a separate read-only task for the last authorized author verifies the original
findings against the combined source; earlier authors' actual handoffs are still independently audited.
If the last writer later repairs a new slice finding, its verification-only follow-up refreshes all original
findings again. Previously recorded follow-up tasks retain their original assignment during historical replay.
In supported non-Git repo-review repairs, a complete inventory and registered-path snapshot bind each author
attempt. A failed attempt can record uniquely owned new or modified files; only the observed original author
can adopt recognized work. Its sealed adoption and retry chain permit an expanded slice acceptance and a
recovery-bound repo scope, followed by fresh slice and repository checks and independent reviews.
Each retry rechecks the last recorded versions of reconciled paths before dispatch and at phase start; adoption
rechecks them again so an intervening external edit cannot be silently attributed to the author.
The contract may enable non-Git inventory for all repositories; an integration phase captures that inventory
only when the initialized repository actually bound one. Dependent-slice checks use their current integration
checkpoint, including in Git repositories whose tracked source includes predecessor changes.
For new sliced Git runs, the initialized slice-source proof is recorded even with no ignored-file additions.
`git_slice_baselines.py` preserves existing permitted files within approved slice scopes in an immutable candidate;
before author dispatch the relevant baselines are rechecked. `git_slice_inventory.py` and `git_slice_pending.py`
bind observed partial work to this proof and the actual operation. Git adoption validates the original file state,
the preserved baseline and the independent review chain; an unobserved operation never authorizes adoption.
`git_initial_slice_author.py` also binds an initial slice author's complete approved-slice Git source at phase
start and locked preflight. A retry may reconcile a recognized unregistered path only against its sealed initial
state or an already validated retry boundary; historical phases without this observation remain readable.
Completed integration handoffs that leave eligible unregistered changes are replayed as scope-reconciliation
attempts; their budget is distinct from technical failures and their observed handoff and source remain auditable.
Recognized deletion requires the phase-start file to match the initial inventory and the preserved regular-file
baseline to remain intact during adoption and history validation.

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
schedule decision and proposal evidence are sealed into the final contract. A user can authorize an executor to
select the schedule in advance. Runs with slicer telemetry
cannot participate as either side of setup-only replacement.
Setup-only runs can be closed with a sealed replacement binding. The successor retains the original setup
artifacts and independently accounts for all lifecycle predecessor budgets. The closure does not certify work.
Readers retry transient publication races a bounded number of times and still require a complete stable history
matching the sealed artifacts. Guarded directory listings tolerate an internal publication temporary disappearing
after enumeration; a missing ordinary artifact remains an error.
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
For new autonomous contracts, local files explicitly named as check inputs are bound to their captured
snapshots as well. Their current content is rechecked before review, completion and later completion status;
historical audit verifies the original seals without rewriting old evidence.
Optional user-authorized autonomy settings bind repair limits to a contract. Repository and slice continuity
subtracts audited predecessor usage, and gate budgets count across the work-item lineage. Retry and deadline
values are retained for the autonomous executor. A guardian applies the bound deadline to repository-locked
process groups, recording termination and holding locks until the group exits. Detached process groups and
partial writer recovery remain separate concerns. Slicer decisions may identify the orchestrator as the selector
when they bind the user's prior autonomy authorization and a recorded proposal.

An explicitly approved requirement addition for a started multi-repository fix is a separate write-once
run artifact bound to the frozen contract and each repository's audited state. Effective criteria include the
addition. New criteria require current evidence and independent acceptance, with dependency manifests for
cross-repository proof. Existing history, reviews, gates, grants and repair budgets remain authoritative.

Optional contract read exclusions prune the untracked walk and filter tracked names in Git before it emits
them. Restricted capture isolates the index, HEAD and ignore configuration, expands only allowed sparse
trees and uses directory descriptors to prevent symlink swaps during reads. Nested policies apply to
parent captures and historical audits. Source capture retries transient scan mismatches a bounded number of
times and accepts only consecutive matching scans. See the
[source capture rules](../workflows/ship-fix/PROTOCOL.md#submission-validation) for the Git and filesystem
boundaries.
Successor budget continuity records bind the latest predecessor state, the SHA-256 of its audited history and
the explicit user decision. Historical schedule validation uses the already loaded predecessor contract.
Repair telemetry can bind source observations at each boundary. Replacement audits use these observations,
sealed retry records and, for partial slice repairs, the recorded unfinished-finding checkpoint and recovery
evidence to reconcile actual repair work with lifecycle counters. Ambiguous histories remain blocked.
For a slice review repair that fails before intent, locked retirement binds the original author, source and
diagnostic to the replacement and any earlier partial-repair chain. This consumes a technical retry while the
completed repair retains its single review-fix pass.
Slice gate repair uses the same retirement boundary while preserving the failed-check reservation, separate
technical and scope budgets, and any prior partial-repair or reconciliation chain.
An absent sliced repository-review author is retired only against an unchanged full source observation and
retains the original reviewer findings, author and reservation in the subsequent historical audit.
Sliced plan-gap authors additionally bind the complete repository inventory at an unstarted launch to the
replacement, so source drift blocks dispatch without attributing user changes to an absent worker.
Repo partial review-fix recovery binds the original review and blocked attempt to one reserved retry pass,
then seals both attempts and their finding evidence in the charged lifecycle state.
Budget and digest reports subtract the reservation and show the retry's observed phase status. A failed
reserved retry can continue against the unchanged source through a sealed chain, retaining one pass until
the successful transition. New finding observations bind the active retry and participating repo states.
For supported sliced pre-review failures, an immutable ready-state reservation consumes one repository gate-fix
attempt before the slice author starts. History audit binds that reservation to the failed operation and the
slice history at the time, so successor runs inherit the spent attempt. Registered partial author edits and
technical retries remain within the same reservation; successful repair returns the slice to pre-review. In new
non-Git runs, an inventory-bound reconciliation record permits the author to adopt recognized unregistered edits;
the run audits each adoption and independently accounts technical and scope retries.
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
| `slicer` | Proposes dependency-ordered slices and write scopes | Read-only; a user or authorized executor selects the schedule |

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

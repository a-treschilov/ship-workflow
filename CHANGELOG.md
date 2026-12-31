# Changelog

## v2.2.0 - 2026-12-31

### Improvements

- Reobserve supported live or confirmed completed slice and repository operations after stopping or losing the
  controller, preserving the original task, deadline and budgets before continuing the lifecycle.
- Reobserve a confirmed scenario failure in bound status and continue after a recorded dependency correction,
  preserving its original task, participant locks, retry history and deadline.
- Clarify CLI help for bound resume and recovery, including the original selection, deadline and budgets.
- Preserve implementation and repair author operations for reobservation when checkpoint publication fails instead of recording a false blocker.
- Preserve a slice gate-repair reconciliation report and operation if publication is interrupted.
- Identify the selected executable, operation role and available slice in a pre-dispatch host blocker.
- Reobserve a stopped or interrupted initial author or reviewer with bound `resume`, preserving its operation and deadline and
  reconciling its confirmed handoff before continuing.
- Continue a confirmed author or reviewer technical failure only within its original retry budget, and revalidate
  exhausted operation evidence before reporting that budget in bound status.
- Confirm unregistered paths against the starting inventory without changing scope history before reporting or
  retrying an author's scope-reconciliation failure.
- Record the selected initial-author or reviewer operation before dispatch so interrupted starts retain its identity.
- Preserve an original slice author's confirmed deletion when checking a later repair's narrower scope.
- Recheck guardian output hashes before sealing an interrupted direct check into a failed-check reservation, and
  apply the read policy before inspecting operation output.
- Recognize the original pre-intent retirement proof for a failed-check slice author during later settlement.
- Preserve the selected worker binding while applying additional read restrictions during settlement inspection.
- Omit inconsistent repair-budget counters from status and require evidence inspection when an audited budget
  contradicts its used, reserved or remaining values.
- Report technical retry usage for slice and whole-repository pre-review checks and gates, keeping the failed check's
  budget separate from a subsequent attribution operation and its dependency recovery budget.
- Refuse integrated-slice attribution dispatch when read exclusions prevent the supervisor from safely reobserving it;
  report the operation as uncertain without importing its helpers.
- Report matching or inaccessible attribution evidence as uncertain when controller status is missing, without
  opening unbound operations. Direct status, resume and recovery reject an already-symlinked contract file; stop
  retains its existing behavior.
- Document proportional design and verification so changes focus on requested behavior and concrete risks.
- Permit bound recovery and continuation of an exhausted initial-author or reviewer host launch after independently observing its
  correction, preserving the original retirement evidence and recovery budget.
- Preserve the original inherited-policy sequence in nested controller bindings so existing worker evidence can be
  reobserved without weakening its read restrictions.
- Charge a confirmed controller spawn failure to the existing state-specific controller retry budget; preserve an
  unconfirmed launch for reconciliation rather than starting it again.
- Record a stop during first-start validation so the same run can later start with its original deadline.
- Retain the original lock identity for new bound preflight workers, seal it into their requests and intents,
  and require verification before reporting their results, retiring an unstarted worker or recording recovery.
- Return the original controller configuration hash at start. Bound `status`, `auto-status`, `recover` and `recover-preflight`
  accept host-retained selection and policy inputs; a confirmed empirical preflight failure or unavailable check
  dependency can be reobserved, and a correction can be recorded without resetting the run. Bound resume revalidates a
  recorded preflight or unavailable pre-review/gates dependency correction and continues the same controller,
  including a historical preflight worker when the original controller selection is available.
- Recheck the controller deadline immediately before launch and the preflight recovery deadline at publication;
  retain all affected worker locks across recovery publication, including mixed historical attempts.
- Observe an existing integrated-slice attribution in the active controller without dispatching another check or
  worker, within its original deadline. Observation stops for read exclusions until helper imports are auditable.
  A confirmed worker result can restore a missing phase end under the original binding. Bound resume can rejoin an
  orderly stopped observation without read exclusions; uncertain dispatch and recovery remain unavailable.
- Preserve an attribution dispatch or observation across interruption, and prevent guard restart while its operation
  is unconfirmed or inaccessible. Keep the failed check's observation separate from the attribution worker's
  observation. Direct start still requires a trusted original policy to handle a missing status safely.
- Recheck repository lock identities immediately before publishing an observed attribution; a replaced lock
  requires reconciliation instead of publishing under an unverified lock.
- Refuse a direct controller start when saved configuration exists but status is missing, except after a confirmed
  pre-dispatch cancellation or spawn failure, or when status is unreadable or invalid; report the prior operation as potentially live without opening unbound operation artifacts.
- Preserve uncertainty when starting, observing or stopping a saved run whose controller or guard lock is missing or
  unverifiable, without recreating the missing lock.
- Refuse to recreate a missing control lock for a saved controller.
- Request a graceful stop from a still-held guard without recreating a missing controller lock, and retain the need
  for reconciliation.
- Recheck available lock identities at stop-request publication and report when a failed request may already exist.
- Permit a stop request during first-start validation and recheck it before creating controller locks or launching;
  leave a rejected first start unstarted when validation fails.
- Revalidate a concurrently changed controller status before accepting it, retaining the earlier status when the
  newer one contains an unconfirmed worker observation.
- Preserve saved worker observations and require current verification under the original binding before restarting
  the controller. Direct resume cannot yet perform that verification, including after a finished preflight.
- Keep an inaccessible, missing or unbound failed-check observation visible as a possibly live operation; a
  terminal result from an unverified worker does not prove that the original worker has exited.
- Join a recovery reservation after lock contention even when an unsuccessful observation completes during the wait,
  avoiding an extra recovery attempt for a concurrent request. Ambiguous lock ownership is reported without spending
  another attempt; a missing lock or possible publication after lock replacement requires reconciliation.
- Bind the recovery lock to a filesystem hard-link identity anchor. If that identity is unavailable, preserve
  potentially live operations and unknown budget usage for reconciliation instead of recreating the lock.
- Require a confirmed, bound failed-check result before starting new independent attribution after slice integration;
  keep historical attribution auditable.
- Audit pre-intent check evidence through the guarded artifact reader when validating a gate repair.
- Refuse new repository-check recovery observations and fresh retries while the failed check operation lacks a
  confirmed result; report possible active correction work as uncertain and preserve historical recovery audit.
- Report recovery history as being updated while its writer holds the lock, including before a request is published;
  a recorded completion remains uncertain until its recovery budget can be audited.
- Diagnose declared unavailable dependencies in failed repository checks and fix scenarios and support bounded same-run recovery
  after a confirmed correction, retaining the observations and check retry history.
- Rejoin an unstarted recovery observation after a controller restart while bounding its execution and preserving
  the original autonomous deadline.
- Verify the original worker binding when a live recovery rejoins a previously recorded dependency observation.
- Report an unconfirmed or missing recovery operation without restarting it, including after an observation was recorded.
- Independently attribute failed checks after slice integration and report confirmed owners and affected dependencies.
- Bind new scoped failed-check authorization intents to the exact published bytes and record that requirement in
  new contracts. Record an earlier publication boundary and report missing, mismatched or unproven legacy
  publication evidence as uncertain.
- Route independently attributed failures after slice integration to the original author, recheck affected slices,
  and preserve the existing gate-fix budget and evidence.
- Preserve the lifecycle stage and available operation observations in controller status; require observation or
  evidence inspection before suggesting recovery when an operation is live, uncertain or inaccessible.
- Retain recorded review-budget reservations and historical and cumulative usage in status diagnostics, including
  budgets nested in repair prechecks and when auto-status cannot audit the controller; include cumulative usage in
  audited repository and slice budgets.
- Preserve the observed controller stage, operation, budgets and evidence in a conflicting bootstrap response,
  while retaining the conflict reason and reconciliation guidance.
- Reconcile stale operation activity only against its currently verified controller binding; retain separate
  bootstrap observations and require evidence inspection for missing or unbound operation records.
- Report recorded completion as uncertain while it conflicts with unconfirmed operations, preserving the original
  status and restoring completion only after the conflicting observation is bound and confirmed.
- Preserve and inspect a prior phase when completion revalidation reports an archive blocker, without replacing
  the archive stage or clearing unrelated operation evidence.
- Bind auto-status observation and budget diagnosis to the same contract and inherited read policy; report a
  failed binding or an unauditable completed result as uncertain.
- Allow an active host to bind auto-status to its independently retained contract path and SHA-256, rejecting
  a mismatched bootstrap receipt before controller diagnosis.
- Check the caller's exclusions before loading bootstrap for auto-status, conservatively rejecting ambiguous
  helper paths and aliases that cannot be checked at that point.
- Include retirement and worker-diagnostic evidence when pre-intent slice author or repair launches exhaust
  their technical retry budget.
- Require evidence inspection before resuming or recovering when status cannot audit recovery, repository or
  slice repair budgets; keep observing active work and report an unauditable completion as uncertain.
- Require evidence inspection instead of suggesting new work after an expired or invalid recorded deadline.
- Reconcile bootstrap attempt history before reporting completion or restarting, and expose unresolved recovery
  requests and unconfirmed workers in status guidance.
- Report an incomplete response without a verified target receipt as uncertain, since its controller may already have started.
- Preserve uncertainty after a bootstrap process failure recorded after intent, instead of automatically starting a
  second attempt that could race a controller already launched by the first.
- Report a live, retirement-bound host-executable diagnostic after an exhausted initial-author pre-intent launch.
- Report the same diagnostic for an exhausted repository reviewer's retired pre-intent launch.
- Recommend recovery for a retired reviewer only after confirming its bound launch and host observation; keep
  observing when the necessary locks are busy and respect the original deadline.
- Permit a separately observed reviewer host correction to resume the same independent review within the shared
  recovery allowance and retain its evidence in the resulting review history.
- Permit a separately observed host-executable correction to resume that initial author within the shared recovery
  allowance, retaining prior retry categories and the original run evidence. Bind each observation's interpreter
  to the current helper or the recorded recovery request before execution.
- Reconcile a recorded controller after a confirmed bootstrap worker exit and preserve its response for diagnosis.
- Record the selected run before controller control so authenticated output can locate it after a bootstrap worker
  exits without its final response, while retaining historical output compatibility and unresolved evidence.
- Seal controller-bound amendment checks, their handoffs, retry history and protected baselines alongside the
  selected evidence. New autonomous contracts require their operation binding; historical contracts retain
  their prior selection format.
- Reconcile active operations on controller resume when the saved host executable is temporarily unavailable.
- Report a concurrent controller start as uncertain while its status is being published, instead of failing a
  simultaneous resume or starting another controller.
- Classify scenario observation and static-check tests into the reviewed unit and integration selections.

## v2.1.0 - 2026-12-15

### Improvements

- Observe source-bound static preflight, repository and slice pre-review, and required gates through an independent
  read-only inspector, capture their inputs and deliverables, and seal observations alongside executable checks.
- Bind static dependency rechecks after slice integration to the authorized checkpoint, source and sibling history.
- Require and seal independent static evidence before retrying or repairing a failed slice check in a mixed group.
- Preserve existing autonomous static-check tasks across upgrades without silently restarting their old command.
- Preserve evidence-backed historical prerequisites that already carry an `autonomous_check` extension field.
- Revalidate failed-check inputs before dispatching a gate repair, then retain and audit the sealed failure
  evidence after the authorized repair changes a checked deliverable.
- Observe a declared fix scenario against bound source and inputs before preflight, seal the originals in the
  ready state, and rerun the same scenario after gates as empirical evidence for the independent checker.
  Bind both observations to verified state, retain blocker classifications in status and recheck current
  scenario inputs when reporting completion.
- Retire confirmed scenario worker failures before intent and retry them within the original technical budget,
  sealing prior launch diagnostics into the selected scenario evidence. Recover complete observations from a
  confirmed exited process when its final worker result is missing, without inventing an exit code.
- Run declared empirical prerequisites and independently inspect static prerequisites during autonomous
  preflight, binding their evidence to initialized source and the corresponding operations before edits.
- Execute contract-declared legacy shell checks autonomously while preserving their exact command, exit status,
  log, source and input evidence.

## v2.0.2 - 2026-12-13

### Improvements

- Speed up lifecycle helper startup and test execution by reusing internal module loads within each process.
- Report test discovery time and the slowest test groups.
- Add separate commands for reviewed unit tests, integration tests and tests awaiting classification.
- Separate scheduler unit, integration and lifecycle tests, and run isolated decisions without constructing a
  full lifecycle project for each case.
- Separate gate-repair and pricing decision tests from scenarios and filesystem integration; keep Git inventory
  tests isolated in their own temporary directories.
- Allow reviewed independent tests returned by custom discovery to run in separate worker groups.

## v2.0.1 - 2026-12-12

### Bug Fixes

- Continue autonomous slice acceptance and integration after a validated user decision accepts or defers all findings.
- Report pending plan coverage review and archive publication accurately after certification.
- Run the explicitly selected test identifiers and fail on invalid identifiers in the test runner.

### Improvements

- Delete the source branch after merging a release pull request, and verify its removal.

## v2.0.0 - 2026-12-11

### Breaking Changes

- New `/ship` and `/fix` runs use the autonomous controller. Its supported lifecycle is narrower than the
  previous interactive workflow: parallel slice batches and sliced cross-repository handoffs are not automated.
  Preparation rejects unsupported repository coupling and non-executable checks; other unsupported stages may
  stop a run later without certifying completion. Existing runs retain their original history
  and recovery instructions; explicit `--from-review` continues to use the historical workflow.
- Blocker diagnosis and authorized corrections require an active supervising host agent. A detached controller
  alone cannot resolve arbitrary failures, and external dependencies or unsupported operations may still require
  intervention. Review, checks and independent assessment remain required for completion.

### Improvements

- Detect symlink target changes during guarded path resolution even if the filesystem reuses the inode.
- Handle transient setup-publication races during directory listing and retry replacement history checks while
  requiring the complete sealed history to match.
- Rejoin an already verified slice-repair reservation when concurrent requests race during authorization.
- Recheck protected user files before accepting a finished requirement-check result, including when it finishes
  between controller observations.
- Run the complete suite in Ubuntu CI shards, with critical macOS checks on each pull request and the full macOS
  suite weekly or on manual dispatch. Test commands precompile modules to speed up repeated loading.
- Permit bounded, separately recorded preflight rechecks after an environment correction, preserving the
  exhausted technical retry history and requiring a new passing check.
- Allow matrix refresh to record an approved but unimplemented addition as unverified for independent assessment,
  while preserving compatibility with previously dispatched refresh operations.
- Preserve explicitly reported reviewer and repair-author blocker reasons in controller status, while retaining
  the original operation evidence and leaving the phase blocked.
- Have the supervising host agent investigate controller blockers and apply available authorized corrections
  before resuming the same run, preserving its budgets, history and independent evidence checks.
- Keep approved fix additions visible as unverified during slice integration and route their assessed gaps to the
  original slice authors within their approved scopes, with independent rechecking and historical amendment replay.
- Reobserve a slice integration checkpoint when an active repair adds pending edits during inspection, while
  rejecting changes to the checkpoint itself.
- Retry confirmed initial-author worker failures before intent within the technical budget, preserving source and
  sealing the retired launch and diagnostics into the resulting implementation history.
- Retry confirmed slice-author worker failures before intent while binding the approved schedule, accepted siblings,
  source and prior attempts to the resulting slice history.
- Retry confirmed review-repair worker failures before intent while retaining the reviewed state, original author
  session or capsule, budget and diagnostics.
- Retry confirmed unstarted slice review repairs with the original author and source, preserving any partial
  repair history and recording the failed launch without consuming another review-fix pass.
- Retry confirmed unstarted slice gate repairs within the technical budget, preserving the original gate
  reservation, author, source and prior partial-repair or reconciliation history.
- Retry confirmed unstarted sliced repository-review repairs with a bound full source observation, retaining
  the original findings, author, reservation and retry history.
- Retry confirmed unstarted sliced plan-gap authors while preserving the full source, original author and
  checkpoint, assessment and any earlier partial or scope-reconciliation history.
- Retry confirmed pre-intent gate-fix and plan-gap author failures without consuming another repair attempt,
  preserving original failure evidence, source, author context and retry history.
- Resume eligible unsubmitted gate-fix and plan-gap attempts from their scope-checked partial work within the
  technical retry budget; keep the original repair budget and seal each attempt for historical audit.
- Assess approved fix requirement additions using an independent checker, source-bound empirical check proposals,
  journaled execution and sealed results. Preserve permitted pre-existing files before these checks, detect their
  changes, and retain separate bounded technical retries without treating a failed check as verified.
- Retry an amendment check worker that failed before recording intent after confirming its absence, preserving
  its launch diagnostic and preventing the retired attempt from starting again.
- Serialize pre-intent matrix-refresh retries with worker dispatch so a retired attempt cannot start later.
- Retry confirmed pre-intent failures of independent checkers and amendment check-proposal workers, retaining
  source-bound diagnostics and sealing earlier checker attempts in the resulting assessment.
- Retry confirmed pre-intent failures of repository and slice reviewers and seal earlier attempts in the resulting review.
- Retry confirmed pre-intent preflight worker failures within the technical budget and seal their diagnostics
  when a later preflight succeeds.
- Retry confirmed pre-intent repository pre-review worker failures, retaining the normal repair flow when the
  subsequent check fails and sealing the prior attempts.
- Retry confirmed pre-intent gate worker failures, preserving their diagnostics and routing genuine gate failures
  through the normal author repair.
- Retry confirmed pre-intent slice pre-review worker failures while preserving slice identity, source and the
  existing author-repair path for real failed checks.
- Reconcile detached bootstrap workers that failed before intent and retry within the original attempt and deadline
  limits. Read-only bootstrap status reports such an interruption without starting a worker.
- Allow authors to add approved fix requirement rows to an existing matrix while retaining its prior evidence.
- Refresh missing approved fix requirement mappings before review using a source-bound read-only author operation,
  preserving earlier matrix evidence and auditing the response and retry history.
- Reopen a verified fix when a later approved mandatory addition is missing from its sealed assessment, retaining
  source and repair counters and repeating review and assessment.

- Resume contributing slice authors for supported checker-identified plan gaps, recheck affected dependents and
  repeat independent reviews, gates and assessment while preserving the original scope and repair budget.

- Retry a transient source snapshot mismatch, while still requiring two consecutive identical scans.
- Enforce inherited read exclusions in Git source captures before the untracked walk enters protected paths.
- Preserve a complete permitted Git worktree for new unsliced autonomous runs, recover recognized initial-author
  scope changes and protect Git-invisible user work across author and repair phases with phase-bound copies and audit.
- Reconcile supported unregistered edits in initial Git slice author attempts using sealed phase-start source,
  preserved baselines and separately accounted scope retries.
- Reconcile a uniquely owned unregistered deletion when the original file and its preserved baseline are verified;
  retain the original author and fresh review requirements.
- Resume the original slice author when a completed repository-review repair leaves a uniquely owned
  unregistered edit, using the separate scope-reconciliation budget and fresh evidence.
- Reuse supervisor code during repeated bootstrap status checks while reading live run state on every check.
- Preserve readable existing files in approved Git slice scopes before author dispatch, and reconcile supported
  unregistered Git repair edits through the original author, sealed initial source and fresh independent reviews.
- Keep Git slice recovery on Git source observations even when the default contract enables non-Git inventory;
  recheck dependent slices against their current integration checkpoint after a predecessor is repaired.
- Reconcile uniquely owned new or modified unregistered files after an interrupted slice author during non-Git
  repo-review recovery, preserving the initial inventory, rejecting intervening edits and requiring original-author
  adoption and fresh reviews.
- Refresh all original repo findings after the last of multiple slice authors repairs an additional review finding,
  preserving each earlier handoff and replaying existing follow-up tasks with their recorded scope.
- Verify original repo findings against the combined source after supported multi-author slice repairs, while
  retaining each original author's independently audited handoff and a read-only final verification task.
- Continue supported repo integration recovery when a fresh slice review finds another issue: resume the slice
  author, charge its separate repair budget and refresh original repo finding evidence with a verification-only task.
- Recover supported whole-repository review findings after sequential slice acceptance by reserving one repo
  pass, resuming original authors, verifying their evidence, rechecking dependents and repeating whole-repo review.
  Preserve registered partial edits and the original budget across bounded technical retries.
- Bound stuck detached controllers and synchronous helpers with an independent deadline guard; stop and crash
  cleanup preserve separately guarded operations, restart an unexpectedly exited controller within its existing
  state-bound budget, and recover unexpected guard exits within a durable bounded budget.
- Repair supported persistent slice pre-review failures with the original author and the shared repository
  gate-fix budget, preserving partial work across technical retries and requiring fresh checks and independent review.
  Validate slice author sessions independently of the repository repair policy.
- Reconcile recognized unregistered slice gate-repair edits in new non-Git runs against the preserved initial
  inventory, with separate technical and scope budgets and immutable adoption evidence.
- Bound repository-lock waits during slice gate repair reservation by the run's autonomous deadline.
- Retry recorded failed slice pre-review checks within the technical budget, retaining each attempt's evidence.
- Preserve existing ignored user files in approved slice write scopes when initializing new autonomous Git runs.
- Retry unexpected controller and bootstrap exceptions within durable bounded budgets, preserving diagnostics
  across restarts without bypassing reported blockers or lifecycle evidence.
- Run supported sequential slices autonomously, including independent slice review, bounded repair recovery,
  whole-repository integration and final verification; preserve the original first-touch baselines.
- Reconcile recognized unregistered slice edits in non-Git runs using the preserved initial inventory and a
  separate bounded scope budget, while retaining unfamiliar work and independent review.
- Let the setup planner request an independent slicer proposal and bind the selected schedule to the original
  authorization and observed operation before publishing a new run, preserving explicit slicing requirements.
- Keep Git metadata and reserved workflow-history directories out of slice scope enumeration while still
  observing symlinks at reserved history paths.
- Reduce repeated directory opens while resolving guarded paths under read exclusions, retaining identity
  checks and a bounded-descriptor fallback for deep paths or file-descriptor pressure.
- Retry a completed author's handoff with an invalid artifact path within the technical budget, preserving
  partial work and auditing the recorded response and retry decision without reading the invalid path.
- Verify supported shared criteria against the exact independently checked producer and consumer source
  versions, holding shared locks across checker dispatch and retaining historical dependency evidence.
- Start new `/ship` and `/fix` requests with the detached autonomous controller by default; retain the
  historical interactive instructions for existing runs and explicit from-review recovery.
- Preserve a permitted non-Git starting inventory for new autonomous contracts, detect unregistered source
  changes, and reconcile supported in-scope edits against their original baselines.
- Keep other runs' reserved history directories out of non-Git source observations, while retaining checks on
  symlinks and explicitly scoped files.
- Give scope reconciliation a separate bounded retry budget, retaining the source observation and independent
  review requirements across interruption and resume.
- Preserve exhausted reconciliation budget and unregistered-path diagnostics in controller status.
- Reconcile changed archive index candidates through renewed independent review without accepting changes to
  certified source or treating pending archive work as completed.
- Observe FIFO and socket entries without opening them and stream large first-touch backups in bounded chunks.
- Allow concurrent history readers to verify a sealed, completed agent operation without mistaking another
  reader's lock for a running worker; keep unsealed or modified evidence subject to the existing checks.
- Let operation observers share their read lock so simultaneous readers do not falsely report a running worker
  while a phase result is being published.
- Bind an identified host agent operation to a phase end, including a complete response recovered after worker loss.
- Preserve detached-worker startup errors in a run-local diagnostic instead of silently losing them.
- Avoid concurrent creation failures when opening shared operation and repository locks on macOS.
- Accept a read-only reviewer's returned findings and static observations as source-bound review evidence,
  with optional contract enforcement and historical audit.
- Retry failed repository-review processes and undecodable responses within the authorized technical limit.
- Preserve whole-repository gate execution when its detached worker is interrupted, and validate the reviewed
  source again after obtaining the repository lock.
- Run declared pre-review checks through the internal detached scheduler and require passing evidence for every check.
- Repair supported unsliced pre-review failures within the gate-fix budget, binding actual check results,
  author operation and capsule before rerunning checks and independent review.
- Run supported declared preflight probes from initialized state and require their real evidence and all
  declared prerequisites before advancing to ready.
- Initialize a supported prepared autonomous contract from a frozen scope descriptor, retaining setup validation,
  source capture and descriptor seals across interruption and resume.
- Compile a setup proposal against caller-owned authorization, repository mapping, read policy and review
  rubrics, binding the exact original input and autonomous defaults before publication.
- Publish a compiled candidate idempotently into its exclusively initialized, bootstrap-bound run, preserving
  the exact approved plan snapshot and refusing changed inputs or missing artifacts after work begins.
- Add `ship_run.py prepare` to create a bound run and select project review rubrics from an explicitly supplied
  setup proposal, authorization, repository mapping and read policy.
- Add `ship_run.py launch` to prepare a supplied proposal and start or rejoin its detached controller in one
  invocation, preserving the original controller configuration when continuing an existing run.
- Preserve the original bootstrap authorization in run metadata so preparation can resume after `init-run`
  even when the caller's later timestamp differs.
- Reuse an exactly matching, audited autonomous run during preparation instead of creating a duplicate and
  resetting its budget; reject ambiguous or mismatched related histories before creating a new run.
- Add `ship_run.py` controls for starting, observing, stopping and resuming a detached controller on a prepared
  autonomous contract, and reject a missing or non-executable host before starting it.
- Check the installed model and role configuration before the first controller starts, while allowing resume
  to reconcile operations already in flight.
- Retry a failed preflight probe within the authorized technical limit without resetting attempts on resume.
- Support state-bound autonomous checker dispatches and recheck source after obtaining the repository lock.
- Validate returned checker assessments against existing acceptance evidence before publishing them.
- Advance supported runs through an operation-bound independent checker and verified assessment, with bounded
  retries for technical checker failures and a historical audit of its response.
- Materialize source-bound static observations returned by the independent checker as acceptance evidence.
- Preserve checker-identified unmet or unverified criteria as a source-bound gap assessment without certifying them.
- Repair supported unsliced plan gaps within the review-fix budget, binding the checker assessment, author
  operation and resulting capsule before repeating review, gates and acceptance.
- Reject a rotated repair author who is the same agent as a recorded reviewer or checker, preserving independence.
- Add internal detached controller primitives with a non-resetting deadline and graceful stop for supported stages.
- Provide read-policy-guarded proposal input and skeleton generation without creating a run.
- Add a read-only proposal mode to the existing plan-checker role and generate its input handoff.
- Start and rejoin a journaled read-only proposal operation without creating a lifecycle run.
- Retry technical proposal-agent failures within a bounded, separately journaled budget.
- Validate proposed contracts and original plan bytes before creating a run, so an invalid proposal can be corrected.
- Feed pre-creation contract validation failures back to the planner for bounded revisions under the original input.
- Detect unsupported automatic checks before run creation and request an equivalent executable check when justified.
- Process explicitly independent repositories sequentially while rechecking previously verified source.
- Capture every repository's initial state before starting implementation in new multi-repository runs.
- Bind local check inputs to new autonomous evidence and recheck them before completion.
- Validate and inspect producer-to-consumer artifact handoff declarations.
- Permit coupled consumer preflight after producer verification, with producer and consumer locks.
- Seal producer artifact handoffs against the consumer ready state before future synchronization.
- Audit captured handoffs against sealed producer history and optionally current artifacts.
- Bind an explicitly invoked consumer implementer to its producer handoff and audit the sealed history.
- Recheck consumer acceptance and the exact handed-off producer input before completion and completion reporting.
- Require consumer verification to validate and seal its producer handoff and bound gate evidence.
- Audit verified consumer handoffs against historical producer evidence without requiring today's producer source.
- Bind autonomous consumer repair tasks to the original handoff and recheck it under repository locks.
- Prepare and schedule eligible declared producer-to-consumer handoffs in autonomous runs.
- Independently inventory whole-plan requirements after a verified ship completion.
- Prepare an immutable archive preview for a fully covered plan before publication.
- Inventory possible referring Markdown documents and stage link updates under inherited read exclusions.
- Preserve BOM-marked UTF-16 and UTF-32 when preparing archive index updates.
- Stream large Markdown indexes and retain earlier content-addressed archive evidence across renderer changes.
- Preserve source snapshots for archive index candidates and validate complete, source-bound classifications.
- Independently classify archive reference candidates and retain retry history across inventory changes.
- Complete a verified selected ship scope when only out-of-scope plan requirements remain, without archiving.
- Revalidate completed controller evidence when reporting direct status.
- Preserve verified archive history when index documents change after publication.
- Publish eligible completed ship plans and reviewed index updates through a recoverable, evidence-bound archive transaction that preserves concurrent edits and source backups.
- Snapshot declared deliverables for supported unsliced autonomous pre-review checks.
- Bind autonomous checker static evidence to the selected staged deliverable manifest.
- Connect proposal observation to bound run preparation and controller start through the internal `auto-step` command.
- Detach proposal-to-controller preparation and rejoin it after the initiating process exits.
- Refresh controller status on repeated automatic bootstrap queries and revalidate reported completions.
- Observe a saved bootstrap without rereading a changed plan or starting a worker.
- Preserve bootstrap identity when the source plan changes and discover matching earlier bootstrap layouts.
- Bound new bootstrap and planner operations to a non-resetting preparation deadline, including lock waits.
- Carry the bootstrap deadline into the lifecycle contract so preparation and execution share one time limit.
- Rejoin an already prepared run and tolerate concurrent removal of journal temporary files during inspection.
- Enforce the bound run deadline on repository-locked process groups and record their deadline termination.
- Refresh managed host role adapters on drift before a new autonomous reviewer dispatch, preserving model assignments.
- Bind autonomous implementation to its preflight source and grant the implementer access to its assigned repository.
- Retry technical failures and reported interruptions of the initial author within the authorized limit, preserving scope-checked partial
  edits and sealing each source snapshot and attempt in the implementation history.
- Bind a supported initial implementation transition to its observed author handoff, matrix and capsule.
- Document that legacy non-Git scope checking cannot detect every unregistered new file.
- Resume supported unsubmitted repository review repairs after technical failures with source-bound retry history
  and fresh finding evidence, preserving review-fix accounting and prepared new files.
- Run supported repository review repairs within the authorized budget and bind their author, evidence and capsule.
- Run supported unsliced gate repairs within their separate budget, retaining failed gate evidence and the current
  author's capsule for subsequent repairs.
- Reserve detached operations before starting a worker so repeated scheduling rejoins the same operation.
- Allow safe recovery of interrupted named capsule publications without rewriting existing artifacts.
- Honor explicitly authorized repository, slice and gate repair limits while accounting for predecessor work.
- Permit schedule selection under a user's prior autonomy authorization while preserving slicer evidence.

### Bug Fixes

- Keep check artifacts inside their output directory when a declared check ID contains path separators or is
  too long for a filename, while retaining the original ID in evidence.
- Allow implementers to record evidence against current review finding IDs, while preserving the finding's
  verification kind and refusing foreign reviews or substituted declared commands.
- Preserve failed implementer check evidence with its actual exit status and reason.
- Keep historical review and check evidence tied to its source version in the digest after an authorized repair,
  while marking checks that need rerunning as pending.

## v1.15.0 - 2026-12-03

### Improvements

- Reduce agent-wait polling and report requests after timeouts and orchestrator cost per closed agent phase.
- Include current state hashes and pending bindings in lifecycle digests and offer structured check summaries.

### Bug Fixes

- Keep prepared but unchanged files out of touched scope and validate first-touch baselines for changed paths.
- Restrict Codex run accounting and orchestration metrics to the selected session when overriding a session.

## v1.14.1 - 2026-12-02

### Improvements

- Require passing Linux and macOS tests before merging changes, and publish releases from merged commits.

## v1.14.0 - 2026-12-02

### Improvements

- Run the full development test suite in parallel and provide a fast local test command.

### Documentation

- Document code design, automated test coverage, and Boy Scout principles for contributors.

### Bug Fixes

- Recover Run Explorer analysis after malformed analyzer responses and skip non-object transcript records.
- Retain the installation backup and report affected paths when rollback cannot restore every managed file.
- Bind completion certificates to unchanged verified history and enforce read exclusions during transition sealing.
- Continue analysis and Run Explorer snapshots when finding fields or phase timestamps have invalid types.
- Report invalid evidence batch inputs, duplicate outputs and publication failures as per-record errors.
- Enforce contract read exclusions when loading evidence batches and their input files.
- Enforce contract read exclusions when loading repository and slice transition requests.
- Reject symlinked repository and slice histories when publishing lifecycle transitions.
- Enforce contract read exclusions when loading phase requests, review matrices and evidence records.
- Enforce contract read exclusions and reject symlinked directories when processing parallel batches.
- Enforce contract read exclusions when validating recorded review decisions.
- Enforce contract read exclusions when reading review-budget grants and repair capsules.
- Enforce contract read exclusions when reading repair phases and recovery declarations.
- Enforce contract read exclusions when validating scope and requirement amendments.
- Enforce contract read exclusions when building lifecycle digests.
- Enforce contract read exclusions and reject symlinked slice histories when creating completion certificates.
- Enforce contract read exclusions when validating slice integration and recovery artifacts.
- Enforce contract read exclusions when checking accepted slice files and deliverable bindings.
- Enforce contract read exclusions when validating evidence, deliverable snapshots and phase boundaries.
- Preserve the managed Run Explorer launcher when an installation rolls back and remove it when the selected snapshot does not provide it.
- Continue run analysis when artifacts contain invalid JSON object types and handle historical timestamps without time zones.
- Preserve declared check exit codes and evidence when command output contains undecodable bytes.
- Prevent symlinked run-local metadata and qualitative artifacts from exposing files outside the run.

## v1.13.1 - 2026-12-01

### Bug Fixes

- Show reserved repo review-fix passes and their phase status in budget and digest reports.
- Continue an unsuccessful reserved repo review-fix retry with a sealed attempt chain and fresh finding evidence.

## v1.13.0 - 2026-12-01

### New Features

- Continue a blocked repository review fix with sealed partial changes, author handoff and a reserved review pass.

### Bug Fixes

- Remove the empty Unreleased heading when preparing a release.

## v1.12.0 - 2026-11-30

### New Features

- Show estimated token costs and usage by repository and slice, including the observed run total.

### Improvements

- Summarize repository and slice progress in Run Explorer, with detailed analytics and cent-rounded USD display.
- Improve repository status card spacing and readability.

## v1.11.0 - 2026-11-30

### New Features

- Estimate model token costs in USD for run phases and orchestrator usage using public or project-configured rates.

### Bug Fixes

- Accept approved plan-gap grants for registered requirements across repositories and validate grant history before writing.

## v1.10.0 - 2026-11-30

### New Features

- Add explicitly approved mandatory requirements to a started multi-repository fix while preserving its contract, history and budgets.

## v1.9.0 - 2026-11-29

### New Features

- Persist measured agent and orchestrator token usage for new runs and show retained observations after local log rotation.

### Improvements

- Show repository blockers, observation boundaries and separate phase and orchestrator usage in Run Explorer.

### Bug Fixes

- Preserve available tool-call IDs in phase boundaries and include resumed sessions in Claude transcript correlation.
- Attribute request coverage using run identity before phase timing and exclude unrelated sessions.
- Hide service snapshots from the run catalog while retaining historical runs.

## v1.8.1 - 2026-11-27

### Improvements

- Merge the latest main history into the release checkout before testing and publishing.

### Bug Fixes

- Report every required check in both runner entry points and distinguish selected-check batch results from phase status.
- Record slicer proposals before sealing the contract and bind the approved schedule to their telemetry and inputs.

## v1.8.0 - 2026-11-27

### New Features

- Let users defer an eligible review Suggestion with a reason before exhausting repair passes, while retaining the decision in reports and certificates.
- Report the next repository review repair action, author and available inputs with a read-only check.

### Improvements

- Make the release workflow's fast-forward of GitHub main an explicit release step.

### Bug Fixes

- Provide default review criteria for first runs while preserving project rubrics.
- Keep quick-start installation pinned to the checked-out snapshot that supplies the documented launcher.

## v1.7.0 - 2026-11-25

### New Features

- Inspect a setup replacement without publishing its artifacts and bind publication to the checked inputs.
- Reconcile legacy repair phases during replacement when sealed host observations prove their source changes and lifecycle accounting.
- Bind a successor's review packet and repository review to the audited predecessor first-touch base.
- Carry approved predecessor documentation paths as repository-owned scope in a successor slice schedule.

### Bug Fixes

- Check Codex session capabilities before run setup and support identified results from untargeted waits.
- Preserve Claude worktree isolation for ordinary tasks while workflow agents share their source.
- Preserve readable lifecycle history when an immutable JSON write fails before publication.

## v1.6.1 - 2026-11-25

### Bug Fixes

- Reconcile closed unsuccessful repair attempts with source evidence and a recorded retry when replacing a setup-only run.
- Report unsupported and unselected required gates accurately in CLI results and phase telemetry.

## v1.6.0 - 2026-11-25

### New Features

- Replace a setup-only run with a new contract while retaining its setup artifacts and predecessor budgets.

### Improvements

- Fast-forward GitHub `main` and push the annotated release tag atomically before creating the GitHub Release.

## v1.5.0 - 2026-11-23

### New Features

- Declare when deliverables become required for slice and whole-repository review, and report pending and stale versions in the run digest.
- Bind large deliverables and check inputs in approved external stores with sealed streaming SHA-256 manifests and verify their published versions through completion.

## v1.4.2 - 2026-11-23

### Bug Fixes

- Enforce read exclusions before Git lists tracked source paths, including case and Unicode aliases. Guard
  metadata and ignore rules during restricted captures so Git cannot follow pointers into excluded trees.
- Preserve restricted source capture for system and conditional Git ignore configuration, reftable refs
  and sparse indexes. Block symlink swaps while opening worktree paths or Git metadata.

## v1.4.1 - 2026-11-23

### Bug Fixes

- Validate predecessor histories with approved scope amendments after a successor is created.
- Enforce read exclusions during historical scope amendment and budget continuity validation, including nested
  artifact reads, symlink resolution, and Git index lookup.

## v1.4.0 - 2026-11-23

### Bug Fixes

- Carry verified gate-fix usage across successor runs and report inherited, local and remaining attempts.
  Honor existing review grant sources and verify every repository entry in completion certificates.

### New Features

- Publish an annotated tag and GitHub Release from the source checkout with the `release` skill.
  The GitHub Release uses the version as its title.

## v1.3.3 - 2026-11-21

### Bug Fixes

- Resume repo review in the same run after slices reaccept authorized integration repairs. Record one repo
  repair pass and require fresh whole-repo review.

## v1.3.2 - 2026-11-21

### Bug Fixes

- Capture nested directories with read exclusions enabled when they contain Git metadata.

## v1.3.1 - 2026-11-20

### Bug Fixes

- Allow authorized integration checkpoints to bind dependent slices to newly accepted predecessor states.
- Capture, compare and track confirmed alternate path spellings as one filesystem entry while preserving historical manifests and verified first-touch baselines.

## v1.3.0 - 2026-11-18

### New Features

- Allow users to accept open review findings after exhausting the repair budget.

### Improvements

- Show full open review findings and severity counts in repository review-budget checks.

### Documentation

- Explain how projects configure review criteria and how review passes are recorded.

## v1.2.0 - 2026-11-18

### New Features

- Explore ship and fix runs in a live local browser with `./ship-view`.
- Create run metadata safely and record contract-validation setup failures as telemetry.

### Improvements

- Configure the OCX example assignments in the model template and validate the profile when applying it.
- Show run progress, remaining steps, phase durations and available token usage in Run Explorer, including a token summary on the overview.
- Use `gpt-6.2-sol` for the OCX reviewer, plan-checker, and slicer example assignments and catalog.
- Identify related ship and fix runs and support user-approved recovery of independent review-budget histories.
- Resolve an exact run name before matching run ID prefixes in `ship-analyze`.

### Bug Fixes

- Keep run details updating when an individual artifact contains incomplete JSON and identify unavailable data accurately.
- Validate ship contracts with read exclusions and declared deliverables without losing the contract path.

## v1.1.0 - 2026-11-17

### New Features

- Carry user-approved review-budget decisions into a successor repo or slice while preserving historical states.

### Bug Fixes

- Avoid traversing excluded paths during untracked source capture and initialized scope checks.
- Apply read exclusions to opt-in check captures, execution specifications and declared input snapshots.

## v1.0.0

### New Features

- Snapshot declared deliverables and verify the selected published versions before review and completion.
- Exclude declared paths from source capture and update matrices from a prior version.
- Bind declared check inputs and runner execution records to their evidence.
- Allow approved requirement amendments to update the effective data scope.
- Provide the `ship`, `fix` and `ship-analyze` skills, lifecycle protocol, helpers and trusted-command hooks.
- Support scope and requirement amendments, successor-run budgets, author recovery, slicing and parallel batches.
- Install for Claude, Codex or both, with inherited host models by default and optional OCX assignments.
- Support host-specific model overrides and target individual hosts when syncing or checking agents.
- Install pinned local snapshots or explicitly use the working tree with `--dev`.

### Improvements

- Allow run analysis against an explicitly selected workspace and reject ambiguous run prefixes.
- Use portable agent role names and project-agnostic defaults, examples and protocol text.
- Preserve existing project settings when installing or removing package-owned hooks and links.
- Remove the worktree hooks' dependency on `jq`.
- Allow gate-fix phase telemetry to specify an attempt number.
- Provide installation, architecture and development documentation and a `CLAUDE.md` entry point.

### Bug Fixes

- Validate evidence supplied by unverified matrix rows before review.
- Preserve unchanged pre-existing work when checking an implementer's write scope.
- Restore managed files after a failed installation or upgrade and propagate agent generation and check failures.
- Register the Claude trusted-command hook and resolve the installed protocol reference correctly.
- Reject unresolved local refs and accept unambiguous legacy role prefixes in existing model configurations.
- Validate repair phase bindings, declared slice schedules and recovery author identity.
- Apply initialized exclusions when checking captured artifacts.
- Correct glob matching, bounded check execution, gate log sanitization and capsule exclusion fingerprints.
- Fix non-git scope checks and resolve project roots independently of installation depth.

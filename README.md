# ship-workflow

## Quick start

Install Python 3.11+, Git and Bash, then clone this package and install its current committed snapshot into your Git project:

```bash
git clone https://github.com/a-treschilov/ship-workflow.git ~/ship-workflow
cd /path/to/project
mkdir -p .agents
SHIP_SRC="$HOME/ship-workflow" "$HOME/ship-workflow/install/install.sh" \
  "$(git -C "$HOME/ship-workflow" rev-parse --verify HEAD)" --host both
```

Open the project in Claude Code or Codex with custom agent roles enabled. Give the agent a concrete task, for example:

```text
/fix Make count_lines.py print 0 for an empty file. Preserve the result for nonempty files and add a regression test.
```

After completion, inspect `git status` and `git diff`, then run `./ship-view` from the project root to see the run and its completion certificate. The workflow checks host capabilities, prepares a contract, independently reviews changes and runs the required checks.

## Autonomous mode: current limits

New `/ship` and `/fix` runs use the autonomous controller. Parallel slice batches and sliced cross-repository
handoffs are not automated. Preparation rejects unsupported repository coupling and checks it cannot execute
or independently inspect; other unsupported stages may stop a run later without certifying completion.
Declared empirical checks may use an argument array or a legacy shell command; the controller records the
declared command, actual result, logs and source and input bindings.
An explicitly declared autonomous prerequisite is executed or independently inspected during preflight, before
implementation, with evidence bound to initialized source and the corresponding operation.
The fix scenario probe mode runs its initial probes before preflight and seals their observations into the ready
state. It reruns the same scenario after gates, and the independent checker must use its empirical evidence;
verified state and completion retain both observations and their source and input bindings.
Existing runs retain their original history and recovery instructions, and explicit `--from-review` uses the
historical workflow. See the [protocol](workflows/ship-fix/PROTOCOL.md) for supported operations and recovery.
An already-created historical autonomous static-check task is never restarted; if it is no longer running, it
blocks for reconciliation because automatic migration of that task is not supported.

An active supervising host agent diagnoses blockers and applies available authorized corrections. The detached
controller alone cannot resolve arbitrary failures; external dependencies and unsupported operations may still
require intervention. Completion continues to require review, checks and independent assessment.

Related ship and fix runs preserve review-fix budgets through stable work-item identifiers and explicit,
audited continuity. The protocol describes recovery when independent run histories omitted that continuity.
The protocol also describes continuing a blocked repository review fix from recorded partial edits and
continuing an unsuccessful reserved retry against the unchanged source with fresh finding evidence.
Budget reports and the run digest show reserved retry passes and their observed phase status.
Phase ends can also bind a recorded host agent operation and its actual response. A complete response recovered
after a worker interruption retains an unknown process exit code and remains subject to ordinary review and gates.
The run's operation records retain the task prompt, role snapshot, host stdout and stderr, and worker startup
diagnostics for recovery.
Capsules can use a named output so an interrupted publication can be retried without replacing existing evidence.
Repair tasks can record source-bound evidence against finding IDs in their current sealed review.
Read-only reviewers can return their review and static observations for validation and recording in the run.
Contracts can require the source-bound reviewer operation with `telemetry_policy.agent_review_required`.
For supported unsliced runs, `telemetry_policy.agent_implementation_required` binds the implemented state to
the observed author operation, original run metadata, artifact task and capsule.
An initial author's technical failure, reported interruption or handoff with an invalid artifact path can be retried
within the authorized limit, including after partial edits. Invalid paths are not opened for classification.
The controller scope-checks and snapshots the work, binds each retry to its predecessor and gives the next author
the recorded context. A reported substantive blocker is retained for resolution.
New autonomous contracts also preserve a complete permitted starting inventory for non-Git repositories. This
lets the controller detect unregistered files and preserve original regular-file and symlink state while a later
author reconciles recognized in-scope work. Scope reconciliation has a separate bounded retry budget and does not
replace independent review or acceptance. Large non-Git repositories require time and disk space to preserve and
verify the inventory; special filesystem objects are observed by type and identity, without reading their contents.
Slice scope enumeration excludes Git metadata and real workflow-history directories, while retaining symlinks at
reserved history paths as observable source entries.
Controller status retains the scope-reconciliation budget and any unregistered paths when a retry limit is reached.
When a slice author or repair launch is retired before intent and its technical budget is exhausted, status also
points to the recorded retirement and worker diagnostic, with the supporting evidence for that decision.
When the setup planner requests slicing, the autonomous bootstrap consults an independent read-only slicer before
creating the run. The controller validates a sequential schedule against every mandatory criterion, records the
observed slicer operation and its exact inputs, and retries invalid recommendations within the proposal revision
limit. A slicing requirement explicitly stated by the user remains binding during revisions. Supported sliced runs
retain first-touch baselines and independently review each slice, integrate accepted
slices, and repeat whole-repository checks, review and requirement assessment. Technical failures can resume an
author or a review repair from a sealed partial checkpoint. New non-Git and Git runs can reconcile a recognized
unregistered in-scope edit by an initial author against sealed source observations and preserved baselines;
unfamiliar work remains protected.
For new sliced Git runs, initialization records the source in approved slice write scopes and preserves existing
files there before any author starts. This includes ignored files and may require additional disk space; read
exclusions still apply.
New unsliced Git runs preserve a complete permitted initial worktree, including ignored files. Git-invisible
changes outside the certified source remain protected; before an unsliced author or repair starts, their current contents
are copied into phase-bound storage. This can increase initialization time and disk usage.
An explicitly failed slice pre-review check is retried within the technical budget. When complete recorded
evidence confirms a persistent failure, the controller reserves a repository gate-fix attempt and resumes the
slice author to repair it. Registered partial edits can be resumed after a technical interruption. In new non-Git
runs the author can also reconcile recognized unregistered in-scope edits against the preserved initial inventory;
unfamiliar work is preserved. The changed slice must pass fresh checks and independent review. Unsupported or
incomplete checks, unresolved ownership, exhausted budgets and an unavailable original author still stop with their evidence.
For supported whole-repository review findings after slice acceptance, the controller reserves one repository
review-fix pass, routes findings to the original slice authors and rechecks affected dependent slices. It binds
each repair and its evidence to the original authorization, then runs a fresh whole-repository review. Technical
failures can resume registered partial edits without resetting the retry or review budget. An author launch that
never recorded intent can be retried when its complete source observation remains unchanged. If a fresh review finds
another issue in an owning slice, its original author can repair it and recheck the original repo finding against
the new source. When several authors repair distinct slices, the last author separately rechecks all original
findings on the combined source, and repeats that verification after its own additional slice repair. In new Git
and non-Git runs, an interrupted or completed author can reconcile a new, modified or deleted unregistered file when its approved slice
ownership is unique, its initial inventory and phase observations agree, and the same author recognizes it.
The accepted slice and repo scope then include that file and require fresh checks and independent reviews.
Deletions require an unchanged initial file and its preserved baseline. Unknown or shared ownership, unfamiliar work and stale finding evidence still require
resolution. Parallel batches and sliced cross-repository handoffs are not yet automated.
When the controller stops, the supervising host agent investigates the recorded blocker and applies an available
authorized correction before resuming the same run. It preserves the run history, source ownership and evidence
requirements; external dependencies and unsupported operations can still require intervention. This diagnosis
requires the supervising host agent to be active; the detached controller does not itself perform these corrections.
For completed reviewer and supported repair-author operations that explicitly report a blocker, status includes
the reported reason; the operation remains blocked and its full recorded evidence remains available for diagnosis.
Approved fix requirements added after a slice schedule remain unverified at integration. If the independent checker
finds a gap, each original slice author examines their approved write scope in dependency order; fresh slice and
repository checks, review and independent assessment still determine completion. Changes outside those scopes
remain subject to the existing scope and ownership rules.
`telemetry_policy.agent_repair_required` similarly binds a supported repository review repair to its
precheck, author operation, applied findings and capsule. Eligible interrupted or technically failed review
repairs can resume from their observed partial source within the technical retry budget; every finding still
requires fresh proof and a subsequent independent review.
`telemetry_policy.agent_gate_repair_required` binds supported unsliced pre-review and gate repairs to the failed checks,
the separate gate budget, author operation and resulting capsule. Eligible unsubmitted gate and plan-gap author
attempts can resume from their recorded partial work within the technical retry budget, followed by fresh checks and review.
New `/ship` and `/fix` requests use the
autonomous controller by default, but unsupported phases and genuine external blockers remain visible. Legacy non-Git runs without the complete inventory
cannot discover an unregistered new file outside enumerated paths, so their review coverage can miss such a file.
`telemetry_policy.agent_checker_required` requires an independent checker operation for verified assessments;
the partial scheduler can dispatch that checker after gates and audit its recorded response, including supported
returned static observations. Unmet or unverified criteria are retained as a gap assessment rather than certified.
`telemetry_policy.agent_plan_gap_required` binds supported repairs of those gaps to the assessment,
the review-fix budget and the actual author operation. For sliced work, the controller resumes the original
contributing authors, rechecks affected dependent slices, then repeats repository review, gates and assessment.
An explicitly authorized `autonomy` contract can set repository, slice and gate repair limits while carrying
forward previously spent work. The internal repository-review step also applies its technical retry limit.
The partial scheduler binds its deadline to the original run start and terminates repository-locked process groups
at that deadline, retaining their locks until exit and leaving partial work for recovery.
An independent supervisor guard also bounds a stuck controller or synchronous helper. A stop request or controller
crash ends that controller's unguarded process group while separately guarded operations remain available for
reconciliation. After an unexpected controller exit, the guard restarts it within the existing state-bound technical
budget. Unexpected guard exits use a separate durable run-wide technical budget; exhaustion stops the controller
without certifying the run.
It can run supported declared preflight probes from an initialized state, while several lifecycle stages are
not yet automated. New autonomous contracts also allow bounded preflight rechecks after an active supervising
agent records an environment correction; the recheck must actually pass and earlier attempts remain auditable.
An opted-in contract can also declare a dependency observation for an empirical repository pre-review or gate.
An unavailable dependency is reported with a blocker ID; after a concrete correction, `ship_run.py recover`
records and observes it under a separate run-wide allowance before the original check is retried. The retry must
still pass and its recovery evidence is retained in the run history.
Requests join a reservation for the same blocker when its result is published after ledger observation begins,
retaining its original reason. If the lock holder cannot be identified and an unsuccessful
result already exists, the request reports uncertainty without spending another attempt.
If lock identity is lost during publication, the response reports unknown exact budget usage and an audited
lower bound until the history can be inspected. A missing recovery lock or its identity anchor requires reconciliation;
older observations remain available for read-only audit.
The bound command accepts the original contract and controller configuration hashes, repository mapping and read
policy retained by the supervising host. It checks the diagnosed blocker and controller serialization before
recording or observing the correction. The legacy form remains available for compatible unbound history without
controller evidence; its inherited-policy limitations are described in the protocol.
Recovery of a repository check requires a confirmed result for its failed operation; an unverified worker result
requires reconciliation before a new observation or retry.
While a recovery request is being recorded, status reports that the recovery budget is being updated and asks the
host to observe again; a previously recorded completion remains uncertain until that audit can be performed.
Concurrent controller starts or resumes join an observed controller; if its control operation is still being
published, the command reports `uncertain` and preserves the last result for a subsequent status check.
An exhausted initial-author launch can report the live host-executable condition alongside its retirement evidence;
this diagnosis does not by itself authorize a retry. With an opted-in recovery allowance, a separately recorded
unavailable observation can be followed by `ship_run.py recover` after the active host corrects the executable;
the available observation permits one author retry in the same run and retains the original budgets and evidence.
An exhausted repository reviewer can use the same observed host correction within the shared recovery allowance;
its new independent review must still complete and seal the recovery evidence.
If the selected executable is missing before a new author or reviewer dispatch has a recorded pre-intent retirement,
status identifies the executable and asks for evidence inspection. Correcting it alone does not currently authorize
same-run continuation; the controller requires reconciliation.
The same opt-in observation is available for an initial or final fix scenario; the scenario itself must still
demonstrate the expected symptom or success.
For a failed check after slice integration, an independent observer can identify a uniquely owned source path
and affected dependent slices after confirming the failed operation's result. The controller reserves the existing
gate-fix budget, routes the scoped repair to the original author and repeats affected checks and reviews. It waits
for confirmed completion of earlier operations; an unbound or uncertain operation requires reconciliation.
Unexpected controller exceptions are recorded and retried up to `autonomy.technical_retries` for the same
observed lifecycle state, including across controller restarts. A new durable state gets its own bounded allowance;
source drift alone does not reset it. A reported blocker remains a blocker, and only the normal evidence checks
can establish completion. Unexpected bootstrap exceptions receive a separate bounded retry per proposal revision,
with the original input and authorization preserved.
For a prepared contract, an explicitly supplied, contract-bound scope descriptor also permits the
internal scheduler to validate setup and initialize source and baselines. `ship_run.py prepare` can create the
run and contract from a structured proposal and the caller's explicit authorization and repository mapping;
the plan-checker proposal mode can suggest that structure from the approved input.
`ship_run.py proposal-context` returns the exact plan or fix request, its hash and an incomplete proposal
skeleton under the caller's read policy; it does not create a run or perform the extraction.
Its `--format prompt` form prepares a handoff for the read-only plan-checker proposal mode; it does not dispatch
that role. `ship_run.py propose` starts or rejoins the role and returns an untrusted proposal. `auto-step`
continues from that proposal through preparation and controller start, but the caller must repeat it while
the proposal operation is running. `auto` runs that preparation loop in the background and can be called
again with the same input to observe the bootstrap and retrieve the controller contract path.
After controller start, repeated `auto` and direct `status` calls revalidate completed run evidence before
reporting success.
For ship, the controller also records an independent inventory of the entire approved plan against the
completion evidence and reports any pending requirements. If only out-of-scope requirements remain, it reports
the selected scope completed and leaves the plan active. For a fully covered plan under `plans/`, it prepares an
immutable archive preview with rebased
links and inventories possible referring Markdown documents without changing them. UTF-8 and BOM-marked UTF-16
and UTF-32 indexes retain their encoding; large files are processed incrementally. Ambiguous mentions, unsupported
encodings and exceptionally long lines are inspected by an independent checker, which selects actual indexes or
reports unresolved cases. When all references are resolved and the changes do not invalidate certified inputs,
the controller archives the plan and updates selected indexes through a recoverable transaction. Archived status
revalidates the original certificate and checker evidence; the same `auto` request can rejoin the archived run.
After publication, later index edits do not invalidate the historical archive proof.
Publication requires filesystem support for exclusive renames and atomic index exchanges. A transaction-owned
witness remains in run history, or beside the archived plan if run-local placement is unavailable.
`auto-status` observes the saved bootstrap directory using its original repository mapping and read policy,
without reopening the plan or starting a worker.
An active host that independently retained the selected contract path and SHA-256 can supply both
`--target-contract` and `--target-sha256` to check the bootstrap receipt against that selection before diagnosis.
Retain the `controller_config_sha256` returned by `start` or exposed from a verified bootstrap start response;
pass it as `--controller-config-sha256` to allow a bound reobservation of a sealed failed empirical preflight or
an unavailable dependency of a failed repository check. The
host must also retain the original policy and observe the helper-loading restrictions in the protocol.
New bootstraps record their selected run before controller start, so an authenticated receipt can locate the
controller after a worker exits even if its final response was lost. Status observes the controller independently;
an incomplete or conflicting record still requires inspection.
The non-resetting 24-hour deadline starts with preparation and carries through the lifecycle run.
An invalid proposed contract can be revised up to three times before a run is created; revisions retain the
original input and share the technical retry budget.
Automatic bootstrap also asks for revision when its executor cannot run a declared check. Source-bound static
preflight, pre-review checks and required gates can use an independent inspector, captured local inputs and
STORE version observations. A static dependency recheck after slice integration binds its inspection to the
authorized checkpoint and its captured source before the dependent slice can pass review again.
For new autonomous contracts, declared local check inputs are snapshotted and rechecked before a result is
reported complete, including inputs outside the changed source scope.
Supported unsliced pre-review also snapshots declared deliverables and binds them to the check evidence.
Explicitly independent repositories can be processed sequentially. New multi-repository contracts capture all
initial repository states before starting implementation. The scheduler can
also process declared local producer-to-consumer handoffs when every required dependency is represented by a
bound handoff and executable gates. Consumer verification and completion check the accepted criterion and gate
input against the producer artifact; consumer repairs retain and recheck the same handoff under repository locks.
Automatic bootstrap accepts these declared handoffs and a mandatory cross-repository criterion owned by the
last participant when every earlier participant has a direct handoff to that owner. Its independent checker
binds and rechecks every participating source version. Other coupled contracts, external stores and sliced
handoffs are not yet scheduled automatically.
When preparation finds one exactly matching autonomous run, it returns that existing contract so its history
and budget can be continued. Ambiguous or different related work is reported without creating a duplicate run.

For a prepared autonomy contract and scope descriptor, the partial detached controller can be operated from the
project root with standalone commands:

```bash
python3 -I -B .agents/workflows/ship-fix/scripts/ship_run.py start --contract /absolute/path/contract.json --host codex --executable /absolute/path/to/codex
python3 -I -B .agents/workflows/ship-fix/scripts/ship_run.py status --contract /absolute/path/contract.json
python3 -I -B .agents/workflows/ship-fix/scripts/ship_run.py stop --contract /absolute/path/contract.json
python3 -I -B .agents/workflows/ship-fix/scripts/ship_run.py resume --contract /absolute/path/contract.json
```

`stop` requests a graceful controller stop; a guarded operation already in progress continues and is reconciled
on resume when the original binding can be verified. The direct resume command cannot authenticate the original
inherited policy of a saved worker observation. These commands operate on an
existing contract; the default `/ship` and `/fix` entry points use
`auto` to start or rejoin the bootstrap and controller.
If controller status is unreadable or invalid, or is missing while its configuration exists, direct start requires
reconciliation unless the launch fence confirms the first launch was cancelled or failed before dispatch. When
status is missing, start and status check for integrated-slice attribution names in operations and telemetry under the
available read policy; matching or inaccessible evidence requires reconciliation without opening the operation.
Without the original policy they cannot verify every kind of worker; retain the run and reconcile its evidence before starting it.
Direct status, resume and recovery reject a `contract.json` that is already a symlink; stop retains its previous behavior.
Missing controller or guard locks alongside surviving controller evidence require reconciliation; the control
commands do not recreate those missing locks. Start and status also require reconciliation for a missing saved
control lock. `stop_request_may_exist` indicates that a stop request may already exist, including one published by
an earlier call, and must be inspected.
A confirmed controller spawn failure consumes the existing controller retry budget; an ambiguous launch remains
unresolved until its operation can be reconciled.
A saved worker observation, including a terminal label, or a running operation with no observation also blocks
direct restart until its original operation can be reconciled under the original binding.
For bound `status`, `resume`, `recover` and `recover-preflight`, provide all of `--contract-sha256`, `--controller-config-sha256`,
`--repositories` and `--read-policy` from the supervising host's independently retained inputs. The bound recovery
checks that the controller and guard are inactive, preserves the existing deadline and budget, and joins a matching
recorded correction. Its reason is an account of the correction; the check must actually pass on a later recheck.
When controller evidence exists, unbound `recover-preflight` requires reconciliation. Legacy recovery without
controller evidence retains its existing interface. Bound `resume` accepts the same four inputs after a recorded
preflight correction, a confirmed unavailable pre-review/gates dependency correction, or a corrected retired initial-author or reviewer
host launch; it revalidates the original operation and correction before restarting the same controller. It can also
resume observation of an orderly stopped integrated-slice attribution without starting a replacement worker when the
original policy has no read exclusions. Uncertain or interrupted dispatches remain subject to reconciliation.
Bound resume can reobserve an initial whole-repository author or reviewer after a stop or interrupted dispatch and
reconcile a confirmed handoff under the original selection and deadline. Missing or unverified operation evidence
remains uncertain; it does not authorize a replacement worker.
It can also reobserve recorded slice implementation, review, repair and checks, as well as repository preflight,
pre-review, gates, assessment, review repair, static checks and scenario observations after a stop or controller
interruption. It validates the original task, scope and result and waits for termination before the scheduler
continues. An unavailable observation does not authorize another worker.
Unbound controller commands cannot accept an inherited read policy before opening the contract.
The host must guard the `ship_run.py` entry point before Python opens it; see the
[protocol](workflows/ship-fix/PROTOCOL.md) for the helper-loading and trusted-namespace limits.
`status` and `auto-status` include a `diagnosis` with the last observed stage, operation, evidence, recorded
budget counters and next action. For a running controller the diagnosis reflects its last recorded result.
Slice and whole-repository pre-review and gate diagnostics count validated technical retries separately from dependency
recoveries. During attribution, the failed check's budget is labelled separately in the diagnosis and evidence.
If the recovery budget cannot be audited, inspect the evidence before resuming; running operations still require
observation. Both status paths report a recorded completion as uncertain when its required budget or deadline
audit fails, retaining the recorded status and evidence. A live or unconfirmed operation also prevents a settled
completion until its own result is verified.
An unresolved recovery request is shown with its recorded operation. Observe a live or unconfirmed operation;
inspect another blocker's pending request before starting a new recovery.
An expired or invalid recorded deadline requires evidence inspection instead of another start, resume or recovery;
an active operation still requires observation. When available, `deadline_source` identifies the original
scheduler binding or run metadata; `earliest_deadline_at` and `deadline_disagreement` expose conflicting observations.
`ship_run.py launch` accepts the same proposal inputs as `prepare` plus `--host` and `--executable`, then starts
or rejoins the detached controller. See [Development](docs/DEVELOPMENT.md) for the proposal inputs.
It also permits the executor to select a validated slice schedule using that prior authorization.
The digest includes the latest state hash and pending or stale bindings. Check runners accept `--format json`
for per-check results and references to their logs and evidence. The run analyzer reports Codex requests after
wait timeouts and estimated orchestrator cost per closed agent phase when the relevant measurements are available.
Check IDs that cannot safely be used as file names receive isolated artifact paths while remaining unchanged in evidence.

Contracts can declare read exclusions, stage deliverables by slice or whole-repo review, and bind large
deliverables and check inputs in an approved external STORE through streaming hashes. Source capture applies
read exclusions before Git emits tracked paths or the untracked walk enters an excluded directory. The lifecycle
helpers validate submitted evidence and compare published versions with their sealed artifacts through completion.
See the [protocol](workflows/ship-fix/PROTOCOL.md) for commands and limitations.

A delivery workflow for AI coding agents that makes the agent prove its work before it calls a task done.

An agent can produce a plausible diff in minutes. The harder question is whether that diff implements the
approved requirement, survives an independent review, passes the project's real gates, and still matches the
code at the moment someone accepts it. `ship-workflow` encodes that loop as a protocol with immutable run
artifacts, explicit budgets, and role separation.

It ships three skills:

- **`ship`** drives an approved plan through preflight, implementation, independent review, gates, and
  version-bound acceptance.
- **`fix`** handles a bug or small improvement from a brief without requiring an approved plan.
- **`ship-analyze`** reads a finished run and reports goal verification, review churn, phase time, and token
  accounting with explicit limits when data is missing.

The skills are host-agnostic. Adapters are included for Claude Code and Codex, with a shared lifecycle,
role text, helper scripts, and trusted-command hooks.

## Why this exists

A green test suite is not proof that the requested behavior exists. A clean review is not proof that the
goal was met. `ship-workflow` keeps those claims separate:

- The contract freezes the requirement, scope, non-goals, checks, and acceptance criteria before edits.
- Implementation, review, and final gates run with separate context and separate permissions.
- Every transition binds the current source, evidence, logs, and prior state by hash.
- Repair budgets stop an endless review loop; extensions require an explicit user decision.
- Already accepted slice integration repairs can resume the same repo lifecycle using the current gate and existing budget.
- Completion is a certificate over verified evidence, not a status label written by the implementer.

The result is a reviewed, verified, uncommitted working tree for a human to inspect and release.

## Requirements

- Python 3.11 or newer, standard library only.
- `git` and a POSIX shell (`bash`).
- A configured Claude Code or Codex executable for the default autonomous controller. The protocol and
  helpers can also be driven interactively by a compatible host when continuing historical work.
- A project directory with an `.agents/` directory. Create it with `mkdir -p .agents` if the project does not
  have one yet.

## Install a pinned version

The installer copies a snapshot of this repository into the target project. It does not add this repository as
a submodule, workspace, or runtime dependency.

The quick start installs the exact commit checked out in the clone. To install a release, check out its tag in the clone first and run the same commands. The installed version record identifies the resolved commit.

`SHIP_SRC` takes precedence over `SHIP_REMOTE`. Local installs copy the committed bytes at the requested ref,
regardless of the current checkout. For development, pass `--dev` with the checked-out ref to include worktree
changes; the version record identifies the result as a worktree snapshot.
Choose `--host claude`, `--host codex`, or `--host both`; a single installed host is detected automatically.
Use `--models ocx` on a new install to select OCX example assignments; otherwise roles inherit the host model.
The OCX assignments come from the template's `ocx_models` profile. Existing model configurations are preserved on upgrade.

Each install writes `.agents/.ship-version`:

```json
{"schema_version":1,"ref":"<commit SHA>","commit":"<resolved commit>","installed_at":"<UTC>"}
```

An existing installation without `.ship-version` is backed up to `.agents/.ship-backup/<timestamp>/` before
the shared files are replaced.

## Use the workflow

Open the project in Claude Code or Codex and invoke the skill:

```text
/ship plans/my-feature.md
/fix Fix the duplicate charge when a retry reuses an idempotency key
/ship-analyze --run latest --format compact
```

`ship` expects an already approved plan or a named item in one. It freezes the selected scope, then runs the
lifecycle. `fix` extracts a small acceptance brief from the bug description and uses the same review and gate
contract. Both leave changes uncommitted.

Before creating a run, the orchestrator checks the current host's agent capabilities. In Codex this includes
selecting the installed roles, starting them with fresh context and collecting identified results. The separate
`agent_models.py check` validates role files and model assignments.

Run artifacts live under `plans/.ship-runs/` and `plans/.fix-runs/` by default. Treat them as append-only: the
helpers seal contracts, state records, evidence, reviews, and completion certificates by hash. Do not hand-edit
or delete an active run.

Repo successors on the same work item share two gate-fix attempts. The successor contract binds the predecessor's
latest state and the history hash reported by `validate-history`. A predecessor's sealed history, including
approved scope amendments, stays auditable after a successor is created. Repo `review-fix-next` reports the next review repair action and its inputs. Repo `review-budget`, `digest` and new
completion certificates show inherited and local usage, their sum and the remaining attempts.

New runs are created with the workflow's `init-run` helper; `validate-run` records setup success or failure
before preflight. An interrupted setup can remain open, and a failed setup does not count as a passed check.
Large plans can record a slicer proposal and obtain a schedule decision from the user or from an executor acting
under the user's prior autonomy authorization before publishing the contract.
When a frozen setup-only contract needs replacement, `replace-setup` preserves its artifacts and binds a new
contract to it. The successor carries the audited budgets of all related lifecycle histories. See the
[replacement procedure](workflows/ship-fix/PROTOCOL.md#replacing-a-setup-only-run).
For a started multi-repository fix, approved omitted requirements can be recorded as a separate run-bound
amendment. For supported unsliced autonomous fixes, the controller refreshes missing requirement mappings,
runs source-bound checks, and repeats independent review and assessment; it can reopen a verified repository
when a later approved mandatory addition applies. A mapping can state that an addition is not implemented; it
remains unverified until the independent assessment and any needed repair. The added criteria need new evidence and independent acceptance. See
[adding requirements to a started multi-repository fix](workflows/ship-fix/PROTOCOL.md#adding-requirements-to-a-started-multi-repository-fix).
Use `replace-setup --check` to inspect a proposed replacement before publication.
Closed unsuccessful repair attempts can be reconciled when their recorded source observations and subsequent
repair evidence establish their effect and budget use. For legacy phases without source captures, the
[recovery procedure](workflows/ship-fix/PROTOCOL.md#recovering-missing-legacy-repair-captures-for-a-setup-replacement)
requires signed host observations already sealed in predecessor history.

### Configure review criteria

Each target repository can provide `.agents/skills/review/SKILL.md`. When present, its criteria take priority. Otherwise the installed workflow provides the `logic`, `security` and `coverage` passes. Give each project rubric topic a stable ID. The orchestrator records all selected IDs in `required_passes` when preparing the contract, and each review records coverage for every pass. Project rubrics are preserved on installation and upgrade. See the [protocol](workflows/ship-fix/PROTOCOL.md) for selection and review rules.

Rubrics can include Boy Scout suggestions for nearby code. The approved scope and protocol govern the review;
unrelated pre-existing improvements do not expand the writable scope. See the
[protocol](workflows/ship-fix/PROTOCOL.md) for the complete rules.

### Explore runs visually

Run `./ship-view` from an installed project's root. It opens a local browser with repository progress, remaining
steps, phase durations, available model and token usage, and searchable run artifacts. JSON opens on request.
Overview summarizes token usage, estimated run cost and repository and slice progress. Analytics details recorded agent phases and orchestrator usage, including models, request and cache counters, estimated USD and completeness. Activity shows repository progress and phase records. Displayed USD amounts are rounded to cents. Prices use an offline public catalog and can be overridden in `.agents/model-pricing.json`.
New runs retain normalized request measurements in `usage.json` as lifecycle events are recorded. The report
can use those measurements after local host logs rotate, and shows available sources and accounting gaps.
Use `--no-open` to print the URL without opening a browser, or `--port`
to select a port. Stop the server with Ctrl+C. If the default port is busy, a free port is selected.

The viewer is read-only and listens on loopback. An open phase only means its end has not been recorded; it
does not prove the agent is active. Legacy or incomplete runs show the data available, with limitations. Metrics
and certification use `ship-analyze`; unavailable usage is not zero and recorded completion is not a fresh
certification of the current source.
Malformed JSON objects are treated as unavailable, so other readable run data can still appear in the report.

## Configure models

The installer creates `.agents/agent-models.yaml` once and never overwrites it on upgrade. It maps four roles to
model IDs:

```yaml
models:
  implementer: "your-implementer-model"
  reviewer: "your-reviewer-model"
  plan-checker: "your-checker-model"
  slicer: "your-slicer-model"
```

The template uses `inherit` for every role, using the host's model configuration. For a new configuration,
`init --profile ocx` copies the template's `ocx_models` profile into `models` after validating the catalog and
aliases required by the selected host; it refuses to replace existing pinned assignments. To pin other models, use IDs and aliases that your
provider exposes. `available_models` is the catalog the checker accepts; `claude_aliases` maps canonical IDs
to Claude Code aliases. Then regenerate the native role files:

```bash
cd /path/to/project
python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py sync
python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py check
```

`sync` writes `.claude/agents/<role>.md` and `.codex/agents/<role>.toml` from the shared role text. Re-run it
after changing a role, a platform description, or a model assignment, then reload the host.

`ocx_models.py` is optional. It refreshes the catalog from an OCX gateway without changing role assignments.

The trusted-command hook in `workflows/ship-fix/hooks/trusted_policy.py` ships with conservative defaults for
common Node.js and Go repository layouts. Extend it for a different layout; commands it does not recognize fall
through to the host's normal permission prompt.

## Upgrade and remove

```bash
# install or upgrade to another pinned tag
make -C ~/ship-workflow install REF=vX.Y.Z PROJECT=/path/to/project

# regenerate native agent files after a role or model edit
make -C ~/ship-workflow sync PROJECT=/path/to/project

# verify adapter drift without writing
make -C ~/ship-workflow check PROJECT=/path/to/project

# remove shared files, keep per-project configuration
make -C ~/ship-workflow uninstall PROJECT=/path/to/project
```

An upgrade replaces the shared workflow, skills, roles, platform metadata, and generated links. It preserves
`.agents/agent-models.yaml`, `.claude/settings.json`, and `.codex/hooks.json` if they already exist.

## What gets installed

Shared files, replaced on every install:

| Source | Installed path |
| --- | --- |
| `workflows/ship-fix/` | `.agents/workflows/ship-fix/` |
| `skills/{ship,fix,ship-analyze}/` | `.agents/skills/` |
| `roles/*.md` | `.agents/roles/` |
| `platforms/{claude,codex}/roles.json` | `.agents/platforms/` |
| `workflows/ship-fix/view/ship-view` | `ship-view` launcher at the project root |

Per-project files, created once and preserved on upgrade:

| File | Purpose |
| --- | --- |
| `.agents/agent-models.yaml` | Role-to-model assignments and catalog |
| `.claude/settings.json` | Claude Code permissions and hook registration |
| `.codex/hooks.json` | Codex hook registration |

The installer also creates `.claude/` and `.codex/` links to the shared scripts, hooks, skills, and protocol so
each host reads one source of truth.

The canonical helper path is always `.agents/workflows/ship-fix/scripts/<script>.py`. Keeping it stable is what
lets installed skills, protocol text, and hooks work without rewriting paths per project.

## How a run works

When the review-fix budget is exhausted, the user can grant more passes, accept the displayed open review
findings, or stop. Accepted findings remain visible in the completion record and final report. Independent
checks and requirement verification remain required for completion.

Before exhaustion, a user can explicitly defer an eligible Suggestion with a reason. The decision is bound to
the current review and source, and remains visible in the completion record and final report.

At a high level, each repository moves through:

```text
initialized -> ready -> implemented -> pre-review-passed -> reviewed -> gates-passed -> verified
```

Review fixes insert `needs-fix` and `edited-unverified` before the next fresh review. A blocked preflight,
exhausted budget, or unavailable check stops the run instead of being recorded as success. The checker assesses
the approved requirement against final source; the completion helper then revalidates every repo and produces
`completion.json`.

The full lifecycle, artifact schemas, budgets, telemetry, and historical compatibility rules are in
[`workflows/ship-fix/PROTOCOL.md`](workflows/ship-fix/PROTOCOL.md). Host capability mappings are in
[`workflows/ship-fix/HOST-ADAPTERS.md`](workflows/ship-fix/HOST-ADAPTERS.md).

## Documentation

Start with [`docs/README.md`](docs/README.md) for the reading order and source-of-truth map.

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — package layout, runtime components, state and evidence model.
- [`docs/CODE-PRINCIPLES.md`](docs/CODE-PRINCIPLES.md) — principles for code design and review.
- [`docs/INSTALLATION.md`](docs/INSTALLATION.md) — detailed install, upgrade, configuration, and troubleshooting.
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — development loop, tests, roles, helpers, and release process.
- [`docs/AI-CONTEXT.md`](docs/AI-CONTEXT.md) — short context pack for coding agents working in this repository.
- [`AGENTS.md`](AGENTS.md) — repository rules. [`CLAUDE.md`](CLAUDE.md) is a symlink to the same file.

## Development

```bash
make test-fast
make test-unit
make test-integration
make test
```

GitHub Actions runs the full suite on Ubuntu and critical installation, filesystem, locking and lifecycle tests
on macOS for pull requests to `main` and updates to `main`. The full macOS suite runs weekly and on manual dispatch.
The test commands precompile Python modules to speed up repeated module loading.
The full suite runs in four processes by default and reports discovery time and the slowest groups.
`make test-unit` runs reviewed unit modules. `make test-integration` runs reviewed integration modules and all
tests not yet classified, so the two commands together cover the full suite. `make test-unclassified` runs only
the tests still awaiting review.
Use `make test JOBS=1` for sequential diagnosis.
Tests use `SHIP_TEST_TMPDIR` for scratch state. The package targets Python 3.11+ and has no third-party
runtime dependencies. See [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) before changing a role, a helper, or a
host adapter.

## Versioning

Releases are annotated semver tags (`vX.Y.Z`). Install a tag, not a moving branch, when you need a stable
snapshot. PATCH releases contain backward-compatible fixes and small corrections; MINOR releases add backward-
compatible features; MAJOR releases contain incompatible changes. User-visible changes are recorded in
[`CHANGELOG.md`](CHANGELOG.md) before tagging. From the source checkout, invoke `/release vX.Y.Z` in
Claude Code or `$release vX.Y.Z` in Codex to merge the release through a checked pull request, push the
tag and publish the GitHub Release. See [Development](docs/DEVELOPMENT.md#release) for the release procedure.

## License

MIT. See [`LICENSE`](LICENSE).

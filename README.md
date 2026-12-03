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

Related ship and fix runs preserve review-fix budgets through stable work-item identifiers and explicit,
audited continuity. The protocol describes recovery when independent run histories omitted that continuity.
The protocol also describes continuing a blocked repository review fix from recorded partial edits and
continuing an unsuccessful reserved retry against the unchanged source with fresh finding evidence.
Budget reports and the run digest show reserved retry passes and their observed phase status.
The digest includes the latest state hash and pending or stale bindings. Check runners accept `--format json`
for per-check results and references to their logs and evidence. The run analyzer reports Codex requests after
wait timeouts and estimated orchestrator cost per closed agent phase when the relevant measurements are available.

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
- Claude Code or Codex for interactive use. The protocol and helpers can be driven by another host that can
  run shell commands, dispatch agents, and ask the user for decisions.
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
Large ship plans can record a slicer proposal and obtain human schedule approval before publishing the contract.
When a frozen setup-only contract needs replacement, `replace-setup` preserves its artifacts and binds a new
contract to it. The successor carries the audited budgets of all related lifecycle histories. See the
[replacement procedure](workflows/ship-fix/PROTOCOL.md#replacing-a-setup-only-run).
For a started multi-repository fix, approved omitted requirements can be recorded as a separate run-bound
amendment. The added criteria need new evidence and independent acceptance. See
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
make test
```

GitHub Actions runs the full suite on Ubuntu and macOS for pull requests to `main` and updates to `main`.
The full suite runs in four processes by default. Use `make test JOBS=1` for sequential diagnosis.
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

# Installation

An installed project includes `./ship-view`, a read-only local browser for ship/fix runs. Run it from the
project root; it opens the browser automatically and prints its loopback URL. `--no-open` suppresses browser
launch and `--port PORT` selects a port. Ctrl+C stops the server. The installer refuses to overwrite an
unowned launcher; uninstall removes the launcher only when its content matches the installed version.
When switching to a snapshot without Run Explorer, installation removes the launcher if its content matches
the previously installed version. A failed installation restores the previous managed launcher.
For the selected hosts, installation merges the workflow's usage hooks into the host settings. The hooks
record identifiers for marked ship/fix phases and capture available measurements at agent boundaries.

The package installs as a pinned snapshot. There is no package manager, workspace link, or runtime dependency
on the source repository.

The installed `ship_run.py` provides partial autonomous `proposal-context`, `propose`, `auto-step`, `auto`, `auto-status`, `prepare`, `launch`, `start`, `status`,
`stop`, `resume`, `recover` and `recover-preflight` controls. `proposal-context` returns guarded input and an incomplete skeleton without creating a
run. `propose` dispatches the read-only plan-checker and returns an untrusted proposal. `prepare` currently requires a structured proposal and caller-owned authorization, repositories and
read policy; it does not extract a proposal from a plan. New `/ship` and `/fix` requests use the autonomous
`auto` controller by default; existing historical runs retain their recorded lifecycle. See [Development](DEVELOPMENT.md) for the proposal contract and [README](../README.md)
for controller commands.
For a run with an exhausted preflight retry budget, an active supervising agent can record an environment
correction with bound `recover-preflight`, supplying the independently retained contract and controller configuration
hashes, original repositories and read policy. `start` returns `controller_config_sha256`; a verified bootstrap
start response may expose it as well. If controller evidence exists, the legacy unbound command requires
reconciliation. After the correction is recorded, bound `resume` with the same four inputs revalidates the original
preflight operation and continues the same run. The same bound resume interface supports a confirmed unavailable
pre-review or gates dependency correction and an exhausted initial-author or reviewer host launch after a confirmed correction. It can also rejoin an orderly stopped integrated-slice attribution
observation without read exclusions; it does not dispatch a replacement worker. Direct resume cannot revalidate a
bound worker observation. The check must actually pass before work continues. Historical contracts without the separate recovery
allowance retain their original limits. See the
[recovery procedure](../workflows/ship-fix/PROTOCOL.md#autonomous-blocker-diagnosis-and-recovery).
For a diagnosed unavailable dependency, bound `recover` accepts the same four original selection inputs and the
reported blocker ID. It records the correction and independently observes the dependency within its existing
recovery budget; a running or uncertain observation must be observed before any retry.
For an opted-in contract with a declared dependency probe, `recover` records a concrete correction and rechecks
the observed condition within the run-wide recovery budget. Resume the same controller after it reports `recorded`.
If concurrent controller requests return `uncertain` while the control operation is being published, inspect status
again instead of starting another controller.
An opted-in fix scenario can declare the same observation for its initial and final runs.
New autonomous runs in non-Git repositories preserve a full permitted initial inventory in run storage. Ensure
the project has enough disk space for the original regular files and time to capture and verify them; configured
read exclusions remain in force.
New unsliced Git runs also preserve the permitted initial worktree, including ignored files, and save phase-bound
copies of protected Git-invisible changes before an author or repair starts. Large worktrees can require additional
disk space and time; read exclusions still apply. Real reserved run-history directories are excluded when they
are inside the repository, while tracked Git files and symlink entries remain visible.
For new sliced Git runs, the initial source snapshot includes and preserves existing files in approved slice write
scopes, including ignored files. These files must be readable under the configured policy and can increase disk use
and initialization time. The initial slice author can reconcile recognized unregistered in-scope edits against
the sealed Git source and baselines; an unfamiliar change remains untouched.
Shared criteria are supported when each earlier participant has a direct declared handoff to the final
assessment owner; the checker receives each producer's effective read exclusions. Other cross-repository
dependencies and sliced handoffs may still stop before execution.
The planner can request a sequential sliced schedule for independent repositories. The bootstrap binds the
independent slicer's observed proposal and validates its schedule before creating the run. Parallel batches and
cross-repository sliced handoffs remain unsupported by the autonomous scheduler.
Supported persistent slice pre-review failures can be repaired by the original author within the repository's
gate-fix budget. The repaired slice repeats its checks and independent review. New non-Git runs can reconcile
recognized unregistered repair edits against the initial inventory; unknown work and check outcomes still require
resolution before the run can continue.
Supported whole-repository review findings on accepted slice-owned paths are routed back to the original authors;
the scheduler reserves one repo repair pass and rechecks dependent slices before repeating the whole-repo review.
It preserves registered partial edits across bounded technical retries and can repair new slice review findings
with the original author, refreshing that owner's original repo finding evidence. For several slice authors, the
last author also verifies all original findings on their combined source and repeats the verification after a
subsequent fix to that author's slice. In new Git and non-Git runs, uniquely owned new, modified or deleted unregistered files
from an interrupted or completed author can be reconciled against the sealed inventory and adopted by that same author.
Deletions require an unchanged original file and preserved baseline. Unknown or shared owners, unfamiliar work
and stale finding evidence remain visible blockers.

## Before you install

- Python 3.11 or newer on `PATH` as `python3`.
- Legacy repair recovery also needs OpenSSH `ssh-keygen` with `-Y verify` support.
- `git`, `bash`, and standard Unix tools (`cp`, `mv`, `find`).
- An `.agents/` directory in the project root. Create it if needed:

  ```bash
  cd /path/to/project
  mkdir -p .agents
  ```

The installer refuses to run in a directory without `.agents`. That keeps a mistyped `cd` from writing a
workflow tree into an unrelated directory.

## Install a pinned snapshot

Clone the package, then install the exact committed snapshot in your project:

```bash
git clone https://github.com/a-treschilov/ship-workflow.git ~/ship-workflow
cd /path/to/project
mkdir -p .agents
SHIP_SRC="$HOME/ship-workflow" "$HOME/ship-workflow/install/install.sh" \
  "$(git -C "$HOME/ship-workflow" rev-parse --verify HEAD)" --host both
```

To select a release, check out its tag in the clone before running the installation commands. The version record stores the commit. For remote installation, set `SHIP_REMOTE` and pass the desired tag to the installer.

`SHIP_SRC` takes precedence over `SHIP_REMOTE`. An unresolved ref is an error. A local install copies committed
bytes at that ref even if another revision is checked out. Pass `--dev` with the currently checked-out ref to
copy the working tree, including uncommitted changes; the version record marks it as a worktree snapshot.

With neither variable set, the source is the checkout containing `install/install.sh`.

Select a host with `--host claude`, `--host codex`, or `--host both`. When exactly one host executable is
found it is selected automatically; otherwise an interactive install asks, and a non-interactive install
requires `--host`. Upgrades retain the host in `.ship-version` unless `--host` explicitly changes it. Use `--models ocx`
for the OCX example assignments on a new install; the default is `inherit`. Existing model configuration is
preserved on upgrade. The OCX example assignments are defined in the template's `ocx_models` profile; update
existing configurations explicitly when changing models.
For an older pinned snapshot without profiles, its original installer supplies the snapshot's OCX defaults.
The legacy `--sync` flag is accepted for compatibility; sync and check run on every install.

The installer creates `.agents/.ship-version`:

```json
{
  "schema_version": 1,
  "ref": "<commit SHA>",
  "commit": "<resolved commit or unknown>",
  "host": "both",
  "installed_at": "<UTC timestamp>"
}
```

## What the installer writes

Shared files are replaced on every install:

```text
.agents/workflows/ship-fix/
.agents/skills/ship/
.agents/skills/fix/
.agents/skills/ship-analyze/
.agents/roles/
.agents/platforms/claude/roles.json
.agents/platforms/codex/roles.json
```

A target repository can provide `.agents/skills/review/SKILL.md`. Its criteria take priority over the installed default rubric, and the installer preserves it. The default rubric is available under `.agents/workflows/ship-fix/DEFAULT-REVIEW.md`.

The model configuration is created only when absent. Host settings are merged with the required workflow
hooks and permissions; unrelated settings and worktree hooks are retained:

```text
.agents/agent-models.yaml
.claude/settings.json
.codex/hooks.json
```

Host links for the selected host are created when absent. Unrelated existing paths cause installation to stop;
the known old broken protocol link is repaired. The installer also refuses symlinked configuration and agent
directories or target files, to avoid modifying files outside the project:

```text
.claude/scripts  -> ../.agents/workflows/ship-fix/scripts
.claude/hooks    -> ../.agents/workflows/ship-fix/hooks
.claude/skills/<skill> -> ../../.agents/skills/<skill>
.claude/references/ship-protocol.md -> ../../.agents/workflows/ship-fix/PROTOCOL.md
.codex/scripts   -> ../.agents/workflows/ship-fix/scripts
.codex/hooks     -> ../.agents/workflows/ship-fix/hooks
```

An existing installation without `.ship-version` is moved to `.agents/.ship-backup/<timestamp>/` before the
shared files are replaced. The installer then runs `agent_models.py sync` and `agent_models.py check`; a failure
returns a nonzero exit code and restores the managed files from a temporary backup.
If restoration fails for a path, the installer reports the affected paths and retains the backup directory.

## Configure models and permissions

`.agents/agent-models.yaml` maps the four shared roles to model IDs and contains the catalog used by the
checker. The template uses `inherit`, which uses the host's model configuration. To pin OCX models, replace
the role values with IDs your provider exposes.
On a new install, `--models ocx` applies the template's `ocx_models` profile. To apply this profile explicitly
to a configuration whose role assignments are all `inherit`, run:

```bash
python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py init --profile ocx
```

Initialization validates the profile against the catalog and selected host, preserves host-specific overrides,
and refuses to overwrite pinned assignments. Older configurations without `ocx_models` remain valid; add a
complete profile before using `init`, or edit their assignments directly. After initialization, run `sync` and
`check` as described below.
Existing configurations with a single common prefix on all four role names are accepted without changing
their model assignments. Ambiguous or incomplete mappings are rejected.
Optional `claude_models` and `codex_models` mappings override individual roles for that host. A Claude override
accepts a host-native model ID or alias; Codex accepts the ID supported by its configured provider. Omitted
roles use the shared `models` assignment.
`claude_aliases` is the canonical-ID to Claude Code alias map. Every role model must appear in
`available_models`, and every model must have an alias when generating Claude role files.

After editing the file:

```bash
cd /path/to/project
python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py sync
python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py check
```

Restart or reload the host after `sync`. The workflow checks for drift before dispatch and stops rather than
changing a model in an already loaded session.
Both `sync` and `check` accept `--host claude`, `--host codex`, or `--host both`; by default they use the
installed host from `.ship-version`, or both hosts for a legacy install.
Codex-only checks do not require Claude aliases.

The Codex orchestrator also inspects the active session's agent tools before run creation. Role selection,
fresh context and identified results must be supported by that session. A successful file check does not
verify its tool capabilities. See `HOST-ADAPTERS.md` for supported call forms and remediation.

`ocx_models.py` refreshes the catalog from an OCX gateway. It is optional and does not assign models to roles.

`.claude/settings.json` registers the trusted-command hook and allows the canonical helper path.
`.codex/hooks.json` registers the Codex pre-tool-use hook. Keep those files project-local; do not copy secrets or
machine-specific paths into the shared package.

## Upgrade

```bash
make -C ~/ship-workflow install REF=vX.Y.Z HOST=both PROJECT=/path/to/project
```

The Make target invokes the same installer, so the tag verification and backup rules still apply. The shared
workflow, skills, roles and platform metadata are replaced; per-project configuration is preserved.
Obsolete ship-workflow worktree hook registrations are removed during upgrade. Restart Claude Code to load
the updated settings. Registrations that cannot be identified as belonging to the installation require manual
review before upgrade or uninstall.

Existing runs keep their original state, manifests, baselines and review budgets. When upgrading to
a snapshot that reconciles alternate path spellings, continue from the existing run directory.
The helper can compare a historical manifest with a new capture when the checkout still confirms
the spellings identify the same entry and the recorded states agree. If the entry has disappeared
or the checkout moved to a filesystem with different filename rules, resolve any reported path or
scope discrepancy before continuing.

To continue a run after already accepted integration repairs, install a snapshot that supports repo repair
recovery and reload the host so it reads the updated skill. Run `review-budget` against the original contract.
For a sliced repo in `needs-fix` with authorized and reaccepted repairs, follow the repo repair recovery
procedure in [the protocol](../workflows/ship-fix/PROTOCOL.md#recovering-a-repo-review-fix-after-slice-acceptance).
For a blocked repository review fix with partial edits, use the partial repo recovery procedure in the protocol.

Use `make sync` after changing a role or model assignment, and `make check` to verify generated native files
without writing:

```bash
make -C ~/ship-workflow sync  PROJECT=/path/to/project
make -C ~/ship-workflow check PROJECT=/path/to/project
```

## Uninstall

```bash
make -C ~/ship-workflow uninstall PROJECT=/path/to/project
```

Uninstall removes the shared `ship-fix` tree, installed workflow skills, matching managed role files, generated agents and known
host links. It removes hook and permission entries recorded as added by the installer, preserving pre-existing
entries and `.agents/agent-models.yaml`. If an unowned hook still points to the workflow, including hooks from
legacy records without ownership metadata, uninstall stops before changes; remove that registration first.
The original worktree registrations from legacy installations are recognized when the installed hooks link
and scripts still identify them.

## Troubleshooting

**`Not a project root (missing .agents)`** — run the installer from the directory that should own `.agents`, or
create `.agents` first. Do not run it from your home directory.

**`SHIP_SRC is at ..., but <ref> resolves to ...`** — check out the requested tag in the source checkout, or
unset `SHIP_SRC` and use `SHIP_REMOTE` so the installer clones the tag itself.

**`ship-workflow hook not found`** — the host started outside a project that has
`.agents/workflows/ship-fix/hooks/codex_pre_tool_use.py`. Open the project root, or reinstall so the hook exists.

**`Agent adapter drift` or `model_not_found`** — run `agent_models.py check`, fix the model catalog, run `sync`,
then restart the host. A stale model pin is usually a catalog or gateway issue, not a workflow failure.

**A command is not auto-approved** — extend `workflows/ship-fix/hooks/trusted_policy.py` for your repository
layout. Unknown commands fall through to the host's permission prompt by design; the hook is an allowlist, not
a sandbox.

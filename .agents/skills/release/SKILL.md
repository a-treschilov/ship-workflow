---
name: release
description: Publish a ship-workflow release from its source checkout when the user asks to create a version tag and GitHub Release.
---

# Release ship-workflow

Use the version supplied with `/release vX.Y.Z` or `$release vX.Y.Z`. Ask for the exact version if it is missing.
Read [Development](../../../docs/DEVELOPMENT.md#release) for version selection and release notes.

Fetch `origin/main` and prepare a release branch from its current history. Move the requested version's
`Unreleased` entries into a dated section using the user's current date. Commit the release contents and
open a pull request targeting `main`. Wait for the required CI checks and merge the pull request with source
branch deletion (for GitHub CLI, use `gh pr merge --delete-branch`). Verify the remote branch was deleted; if
deletion fails, report it and clean it up when safe. Check out the resulting commit on the first-parent history of `origin/main` before invoking the publisher. If resuming
an existing release, use the same merged commit and preserve published tags and releases.

From the source repository root, run the publisher with the supplied version:

```sh
python3 -I -B .agents/skills/release/scripts/publish.py vX.Y.Z
```

The publisher verifies that the commit is on the first-parent history of GitHub `main`, runs the full test
suite, creates an annotated tag, verifies a scratch installation, pushes the tag, and creates the GitHub
Release. Retry interrupted publication from the same commit. Report the verified release URL and commit.

# Release queue ruleset

A merge queue rule must name one exact branch. It does not attach to a
`release/**` wildcard, so every release branch needs its own ruleset. The
`release_queue` workflow makes that ruleset when the branch is created and
removes it after the release folds into `main`.

Everything else a release branch needs (required `ci_gate`, pull request
only, no force push, no delete) comes from the repo's shared `release/**`
ruleset. This workflow does not read or change it.

## What it does

| Event in the caller | Action |
| --- | --- |
| `create` of branch `release/X` | create the ruleset `merge queue release/X`, unless one with that name, or one that already targets exactly `refs/heads/release/X`, exists (it logs a skip) |
| `pull_request` closed, merged, head `release/X` in the same repo, base `main` | delete `merge queue release/X` |
| `delete` of branch `release/X` | delete `merge queue release/X` |
| anything else | nothing |

`X` is one literal path segment: letters, digits, `.`, `_` and `-`. A name
with a slash or a wildcard is ignored.

The ruleset is built from `tools/release_queue_template.json`: merge method
MERGE, grouping ALLGREEN, up to 2 entries building, 1 to 4 merging, 1 minute
wait, 60 minute check timeout, no bypass actors. Change the template here and
every caller gets it at its next pin bump.

Cleanup deletes only a ruleset that has all of these: the exact name
`merge queue release/X`, one rule that is `merge_queue`, and an include list
of exactly `refs/heads/release/X`, a `branch` target, and a repository
source (not inherited from the organization). A ruleset that matches the name but not
the rest is logged and left alone.

## Token

The built-in workflow token cannot edit rulesets. The job mints an
installation token from a GitHub App, and only when the event needs a change.
Create one app for this (not the builder app) with one repository permission,
Administration: read and write, and install it on each calling repo. Store
two secrets, at the org (selected repos) or per repo:

- `RELEASE_RULESET_CLIENT_ID`: the app's client ID.
- `RELEASE_RULESET_APP_KEY`: a private key for the app (the whole PEM).

## Turn it on in a repo

Pin `uses:` to a full commit sha of this repo's main, as for the other shared
workflows. Save as `.github/workflows/release_queue.yml` in the caller:

```yaml
name: release_queue
on:
  create:
  delete:
  pull_request:
    types: [closed]
    branches: [main]
permissions:
  contents: read
concurrency:
  group: release-queue-${{ github.event.ref || github.event.pull_request.head.ref }}
  cancel-in-progress: false
jobs:
  release_queue:
    if: >-
      (github.event_name != 'pull_request'
        && github.event.ref_type == 'branch'
        && startsWith(github.event.ref, 'release/'))
      || (github.event_name == 'pull_request'
        && github.event.pull_request.merged == true
        && startsWith(github.event.pull_request.head.ref, 'release/'))
    permissions:
      contents: read
    uses: si4ai/.github/.github/workflows/release_queue.yml@<40-hex sha>
    secrets:
      RELEASE_RULESET_CLIENT_ID: ${{ secrets.RELEASE_RULESET_CLIENT_ID }}
      RELEASE_RULESET_APP_KEY: ${{ secrets.RELEASE_RULESET_APP_KEY }}
```

GitHub runs `create` and `delete` workflows from the default branch only, so
the caller starts working for new release branches once it is on `main`. A
release branch cut before that needs the manual commands below.

## Try it without writing

```
GH_TOKEN=<token with Administration read> python3 tools/release_queue.py ensure \
  --repo OWNER/REPO --branch release/X --dry-run
```

It reads the rulesets, then prints the call it would make, or the skip.

## By hand

The same ruleset from the shell, if the workflow is not installed or the
branch is older than the caller. Push the branch first, then:

```
gh api repos/OWNER/REPO/rulesets --method POST --input ruleset.json
```

with `ruleset.json` the template plus a `name` of `merge queue release/X` and
`conditions.ref_name.include` of `["refs/heads/release/X"]`. To remove one:
`gh api repos/OWNER/REPO/rulesets/ID --method DELETE`.

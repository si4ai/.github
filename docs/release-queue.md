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

## Capped auto-re-arm after a merge-queue eviction

A pull request armed for auto-merge can be dropped from the merge queue
and then sit idle with green CI until a desk notices. `tools/queue_rearm.py`
looks at a repo's open pull requests and arms auto-merge again only when
the eviction was transient and not about the code, at most twice per
pull request and head sha.

```
python3 tools/queue_rearm.py --repo OWNER/REPO [--pr N] [--max 2] [--apply]
```

The default is a dry run that prints the plan as JSON. `--apply` arms
and comments. It never merges, force-pushes or edits a branch. No
workflow runs it yet; a desk runs it from a clone, and a scheduled
caller can be added once the dry-run output has been watched for a
while.

The choice is precision-biased. A missed re-arm costs idle time that a
desk can still fix by hand. A wrong re-arm puts a broken or deliberately
held pull request back in the queue, where it can fail the batch ahead
of it. So it re-arms only on positive evidence, and every other case is
skipped with its reason printed for the owning desk:

- The base branch is `release/X.Y.Z`. Never `main`, which needs the
  validator Pass and the release desk.
- The pull request is open, not a draft, not queued, not already armed,
  not held by `queue_batch.py` (`queue-hold`), and not opted out
  (`no-auto-merge`).
- It merges cleanly (`CLEAN`, or `UNSTABLE` from a non-required check).
- The last queue event is a removal by the merge queue with reason
  `checks_timed_out`. `failed_checks`, `merge_conflict`,
  `invalid_merge_commit`, `manual` and any unknown reason stop.
- The head sha has not moved since the removal, and `ci_gate` is
  success on the current head sha.
- No open fold pull request from that `release/X.Y.Z` into `main`.
- Fewer than `--max` earlier re-arms on this head sha (default and
  ceiling 2).

Each re-arm posts a marker comment naming the count and the head sha, so
the count holds across runs and a new head sha starts a new count. At
the cap the tool comments once to hand the pull request to its owning
desk, and does not comment again for that head sha.


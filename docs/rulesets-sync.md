# Shared repo rulesets

The release, main and tag rulesets for the-mill, repo-context-optimizer,
md2xarticle, hybrid-classifier and agent-efficiency-dashboard are defined
here, in `tools/rulesets/`, so the five repos run the same pipeline rules.
A repo keeps only what truly differs, as an override.
`tools/rulesets_sync.py` compares each repo's live rulesets with the template
plus that override and prints the change plan. With `apply` it makes the
changes through the GitHub rulesets API.

## What is in the templates

| File | Ruleset name | Applies to | Rules |
| --- | --- | --- | --- |
| `release.json` | `release` | `refs/heads/release/**` | pull request only (merge or squash, 0 approvals), no force push, no delete, required `ci_gate` and `pr_text / event` with `do_not_enforce_on_create: true`; the admin role may bypass |
| `main.json` | `main` | the default branch | no delete, no force push, pull request (squash or merge), required `ci_gate` only with strict up-to-date, merge queue (MERGE, ALLGREEN, 2 building, 1 to 4 merging) |
| `tags.json` | `release tags` | `refs/tags/v*` | no update, no delete, no force push |

The standing policy these encode:

- A card PR onto `release/**` needs a green `ci_gate` and `pr_text / event`,
  and no Validator review.
- A merge into `main` needs the Validator Pass (`validator_pass` inside
  `ci_gate`) and the blocking Windows job, which
  `ci_gate` plans only for merges into main (`ci/gate.toml` `into_main`).
- A rate limit fails red: the sync script exits non-zero and the error says it
  is a rate limit and when it resets.
- `do_not_enforce_on_create: true` on the release rule lets a release branch
  be cut from a main whose head check is red. Every later push or merge onto
  the branch still needs a green `ci_gate`.

The per-release rulesets `merge queue release/X` are not here. They come from
`release_queue.yml` (`docs/release-queue.md`), and the sync lists them as
"left alone".

## Overrides

`tools/rulesets/overrides/<repo>.json` has one file per managed repo (`{}` if
it has no differences). A repo with no file is not managed, and the script
refuses it. An override names a template key (`release`, `main` or `tags`)
and may set:

| Field | Meaning |
| --- | --- |
| `why` | required: one sentence on why this repo differs |
| `bypass_actors` | replaces the template's list |
| `enforcement` | replaces the template's value |
| `rules` | map of rule type to `null` (drop the rule) or an object merged into that rule's `parameters` (a list replaces the template's list; a type the template lacks adds that rule) |

Today all five managed repos have an empty override (`{}`), so each uses the
templates unchanged: the-mill, repo-context-optimizer, md2xarticle,
hybrid-classifier and agent-efficiency-dashboard.

## Separate main-only rulesets

Two repos keep their own main-only rulesets outside the shared template for
the five PyPI repos, and have no override file:

- `si4ai/.github` is the shared CI and tooling repo. It has no release
  branches or tags. Its `main` requires `fixtures` (the self-test check) and
  `ci_gate`, and uses the merge queue.
- `si4ai/hc-registry` is a static site catalog published with `pages`. Its `main` requires one approving
  review (`approvals=1`) plus `ci_gate` and `pr_text / event`, and has no
  merge queue.

## Matching live rulesets

A live ruleset is matched by name. Failing that, by the same target and the
same include list, so an old name such as `release-tags` is adopted and
renamed. A ruleset that matches no template (a `merge queue release/X`, or one
inherited from the organization) is listed and never touched. Two rulesets
with the same name in one repo stop the run.

A field the template does not name is not compared, since GitHub adds defaults
over time. A field it names must match. `apply` sends the whole template body
with a PUT, and never deletes a ruleset. Each plan line is tagged
`[tightens]`, `[loosens]`, `[changes]` or `[unknown]` (a field the token cannot
read, such as `bypass_actors` without Administration read).

## Run it

Dry run (reads only, prints the plan, writes nothing):

```
GH_TOKEN=<token with Administration read> python3 tools/rulesets_sync.py plan \
  --repos the-mill,repo-context-optimizer,md2xarticle,hybrid-classifier,agent-efficiency-dashboard
```

Apply (needs Administration write; show the plan to the owner and the
Validator first):

```
python3 tools/rulesets_sync.py apply --repos the-mill,repo-context-optimizer,md2xarticle,hybrid-classifier,agent-efficiency-dashboard
```

A second `apply` finds nothing to do.

## Workflow

`rulesets_sync.yml` is the shared workflow. It takes `repos` (empty means the
calling repo) and `apply` (default false, so a call prints the plan). Apply is
refused unless the caller ran on `main`. This repo's `rulesets_sync_self.yml`
is a manual `workflow_dispatch` caller for the five repos, so one run in
`si4ai/.github` covers all of them. A repo can also call the shared workflow
for itself, pinned to a full commit sha as for the other shared workflows:

```yaml
name: rulesets_sync
on:
  workflow_dispatch:
    inputs:
      apply:
        type: boolean
        default: false
permissions:
  contents: read
jobs:
  rulesets_sync:
    permissions:
      contents: read
    uses: si4ai/.github/.github/workflows/rulesets_sync.yml@<40-hex sha>
    with:
      apply: ${{ inputs.apply }}
    secrets:
      RELEASE_RULESET_CLIENT_ID: ${{ secrets.RELEASE_RULESET_CLIENT_ID }}
      RELEASE_RULESET_APP_KEY: ${{ secrets.RELEASE_RULESET_APP_KEY }}
```

## Token

Same as `release_queue.yml`: the built-in workflow token cannot edit rulesets,
so the job mints an installation token from the GitHub App that has
Administration read and write, installed on each managed repo, with the same
two secrets (`RELEASE_RULESET_CLIENT_ID`, `RELEASE_RULESET_APP_KEY`). For the
dispatch from this repo the token is scoped to the repos named in `repos`.

## Change a rule

Edit the template (every repo) or one override (one repo), open a PR here,
run the dry run, and attach its output to the PR. Apply only after the owner
and the Validator have seen the plan. A new managed repo needs an override
file (`{}` is enough), a line in `rulesets_sync_self.yml`'s default `repos`,
and the app installed on it.

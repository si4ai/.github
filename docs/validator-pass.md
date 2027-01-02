# The validator gate

`.github/workflows/validator.yml` runs `tools/check_validator_pass.py`
(sha256 `3e5bb9aa...`). The script lives here; the-mill calls this
workflow (card 1336). It trusts one creator: the si4ai-validator app
(`si4ai-validator[bot]`, type Bot). A `validator` status from anyone else
counts as neither pass nor fail.

- merge_group: passes only when the PR named by the queue branch's
  pr-N, the PR being merged, has a `validator` success on its head sha.
  No pr-N in the queue branch fails closed. Each other PR named by a
  "(#N)" squash subject in the entry is read once, and is required too
  only when its base is the queue's target branch (main for a fold), as
  for another PR into main in the same entry. A PR whose base is another
  branch, such as a card PR merged onto a release branch before its fold
  into main, needs no Validator review, so it is reported and never fails
  the check (card 1567). A GitHub API rate limit fails the check red,
  and the message says it is a rate limit and when it resets.
- pull_request: reports WAITING or REPORT and passes, so a PR can wait
  for its verdict without a red check.

Where it runs today: the-mill's `validator.yml` calls it from job
`validator_pass`, so the check is `validator_pass / validator_pass`
(card 1336). The-mill's main ruleset requires the `validator`
status itself (posted by the app), not `validator_pass`. repo-context-optimizer's
`validator.yml` holds different, repo-specific jobs (`readme_ledger`,
`config_tamper`); those stay in that repo.

A caller adds `.github/workflows/validator.yml`:

```yaml
name: validator
on:
  pull_request:
    types: [opened, synchronize, reopened]
  merge_group:
permissions:
  contents: read
concurrency:
  group: validator-${{ github.event_name }}-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  validator:
    permissions:
      contents: read
      pull-requests: read
      statuses: read
    uses: si4ai/.github/.github/workflows/validator.yml@<40-hex sha>
```

The check is then named `validator / validator_pass`. Require either
it or the `validator` status in the main ruleset so the merge queue
enforces the verdict; which one is a ruleset decision for the human. The
validator app must be installed on the repo to post its status.

## Validator runs last

Across every si4ai repo, the final RC review follows this order
([release pipeline order](release-flow.md#release-pipeline-order)):

1. Builder lands all release PRs onto `release/X.Y.Z` with green PR CI.
2. The product dogfood or pre-ship outcome desk (Gardener, Boxwatch or
   Auditor) gives GO on `release/X.Y.Z`.
3. Release bumps the version and `CHANGELOG.md` and opens the fold PR
   `release/X.Y.Z` into `main` **FIRST**. Release waits until **100% of
   fold CI is green**, including `pytest_windows`, the full Python
   3.10/3.11/3.13 matrix, `pack`, `hygiene`, CodeQL,
   `protocol_conformance`, repo-specific checks, `pr_text` and `ci_gate`.
   If any fold check fails, Builder fixes it onto `release/X.Y.Z`, and
   fold CI must re-run green before Validator is woken.
4. **Validator runs LAST** on that green fold PR head SHA: one RC pass,
   with no early or repeated validation caused by a fold-only CI failure.
5. After Validator posts PASS on that exact head SHA, Release enqueues or
   merges the fold PR, tags `vX.Y.Z`, and publishes to PyPI.

In `.github/workflows/ci-core.yml`, the planned `validator` job depends
on `select`, `hygiene`, `hidden_code`, `reuse`, `pytest`,
`pytest_py311`, `pytest_py313`, `pytest_windows`, `codeql_python`,
`codeql_actions`, `pack`, `actionlint` and `protocol_conformance`. It is
skipped if any of them failed or was cancelled, or was skipped without
being unplanned or reused. `core_gate` waits for `validator` and judges
every core job.

For a fold PR, `si4ai validate preflight --repo R --pr N --sha SHA`
checks the latest pull request run of each workflow on that exact head SHA,
its jobs, the caller's `ci_gate`, and other checks and statuses. It exits
2 when CI failed and 3 when CI has not started or is pending, before recording
the review as running. Green results from an earlier merge queue or push
on the same commit do not count. Wake Validator for the final pass only
after fold CI is green.

## Verdict comment

Alongside posting the `validator` commit status on each PR Pass or
Fail, the validator posts a short, public-safe verdict evidence summary
comment on the PR.

- **Fixed schema.** The comment is a compact 4-line summary: the
  verdict, the exact head sha, a summary of CI, targeted tests, mutants
  and hygiene, and warnings or deficiencies (or `none`).
- **One comment per reviewed head sha.** Earlier shas are not
  overwritten, so a Fail, a push and a later Pass stay intact as
  history.
- **Status links to the comment.** The validator posts the PR comment
  first, then passes its `html_url` as `target_url` on the `validator`
  commit status for that exact head sha.
- **Public-safe pre-post hygiene gate.** The posting script checks the
  comment before posting and blocks personal names, `/workspace` paths,
  hostnames, IPs, emails, secrets, and internal mill letter or card IDs
  (`letter #N`, `mail #N`, card IDs).
- **Merge gate unchanged.** The `validator` commit status remains the
  sole machine-enforced merge gate. The PR comment is durable evidence,
  not a separate gate.

Gardener's informational remeasure comment on release, fold and bump
PRs is described in [release-flow.md](release-flow.md#gardener-pr-remeasure-comment).

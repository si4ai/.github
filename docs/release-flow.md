# Release flow

How work reaches `main` in any si4ai repo. One release branch per
release, CI as the gate on every merge onto it, and one validator Pass
on the whole branch before it folds into `main`. Pair with
[validator-pass.md](validator-pass.md) for the validator status check.
Tag, publish and install stay in each repo's own ship docs.

## End-to-end pipeline diagram

```mermaid
flowchart TD
    PR[PR opened or synced] --> SELECT[select: gate_plan.py select + plan]
    PR_EDIT[PR title or body edited] --> SELECT
    SELECT --> REUSE[reuse-pass v2: job, input_hash, os, py, scope_mode]
    REUSE -->|hit on same input hash| GATE[ci_gate: verifies plan and reuse via API]
    REUSE -->|miss| COMMON[Common scoped checks: pytest, split codeql_python / codeql_actions, pack, hygiene, hidden_code, pr_text, actionlint]
    REUSE -->|miss| CUSTOM[Repo-specific suites: sql_book, SPIN protocol_conformance, readme_ledger, offline]
    SELECT -->|release/* PR or fold into main| OS[pytest_os: windows-latest, macos-latest, ubuntu-24.04-arm via rco 0.4.10]
    OS -->|runner started and passed| OS_FP[Record v2 reuse-key fingerprint]
    OS_FP --> GATE
    OS -->|runner started and failed| OS_RED[os_gate fails red]
    OS -->|runner unavailable before start| OS_DEFER[os_gate notice: defer to off-peak schedule]
    OS_DEFER --> GATE
    OFFPEAK[Off-peak schedule or manual workflow_dispatch] --> OS
    COMMON --> GATE
    CUSTOM --> GATE
    GATE --> VAL[Validator Pass + validator_carry across doc or bump commits]
    VAL --> MQ[Merge queue or fold release/X.Y.Z into main]
    MQ --> TAG[Tag vX.Y.Z on passed main]
    TAG --> REL[release_build.yml: ci_check=passed proves ci_gate passed, zero test reruns]
    REL --> PASSGATE[release_pass_gate.yml: proves Validator Pass]
    PASSGATE --> PYPI[publish-pypi: PyPI Trusted Publishing]
    PYPI --> INSTALL[Host installs: aws-mill, box, desktop host + canonical skill copies]
    INSTALL --> CLOSE[Gardener remeasure or Release closes shipped cards]
```

## Name the release first

Before any work starts, name the release it will go in. Create that
release branch (for example `release/X.Y.Z`). Every card merge goes onto
that branch, not onto `main`.

Push the branch and its merge queue appears on its own: the
`release_queue` workflow creates the ruleset `merge queue release/X.Y.Z`
when the branch is created, and removes it after the release folds into
`main`. Nothing to set by hand. See [release-queue.md](release-queue.md),
which also has the manual commands if a repo has not adopted the workflow
yet.

Until the `RELEASE_RULESET_CLIENT_ID` and `RELEASE_RULESET_APP_KEY`
secrets are set on a repo, the fallback is a hand copy of the previous
release's queue ruleset, which needs the human's yes.

## The branch-fold loop

The validator does nothing in this loop. They are out until the very
end. CI is the gate: CI works better automated.

- rco exists to save tokens before a merge. If rco works, merging costs
  no tokens.
- The builder plans the merge order with rco. That is on the builder.
- CI runs only the tests that rco says are necessary.
- If a PR's merge order depends on another PR, keep it a draft.
- If it has no merge-order dependency, let it auto-merge onto the release
  branch once CI passes.
- Before arming auto-merge, read the target's ruleset and confirm it
  requires the always-running checks. On a release branch, arm with
  `gh pr merge N --auto` and no method flag, so the ruleset chooses the
  merge method.
- Folds onto the release branch are merge commits, no squash.

When a bug or a miss gets through, fix the CI tests so they catch it next
time. Do not add a review step back into the merge loop.

## Runners

GitHub-hosted runners are shared org-wide. On the free plan the org can
run 20 jobs at once across all repos. Keep at most 7 runs per repo in
flight, except temporarily when the human grants the whole pool.

## macOS checks run outside the blocking pipeline

`pytest_macos` is not part of the blocking gate (`ci_gate` or
`release.yml`). GitHub's free hosted `macos-latest` (`arm64`) runner
pool can be congested, and GitHub cancels a queued job after 15 minutes
when no hosted runner is acquired ("The job was not acquired by Runner
of type hosted even after multiple attempts"). That cutoff is GitHub's
and does not depend on the job's own `timeout-minutes: 60`.

A `pytest_macos` job left in the blocking plan stalls release folds and
PyPI publishing while it waits on that pool. So `pytest_macos` is
removed from the plan lists in `ci/gate.toml`. The job definition may
stay in `ci.yml`, unscheduled, or be called from a workflow outside the
pipeline.

### Out-of-pipeline macOS check (`macos-check.yml`)

A separate workflow, `.github/workflows/macos-check.yml`, runs the macOS
tests for the-mill, repo-context-optimizer and md2xarticle. It is not
required by `ci_gate` or by any branch or tag ruleset, so a red or
cancelled macOS run never blocks a merge, a fold or a publish.

- **Triggers.** A staggered off-peak nightly `schedule`, when GitHub's
  free macOS pool is quiet: the-mill at 11:00 UTC (3:00 AM PT), cron
  `0 11 * * *`; repo-context-optimizer at 11:20 UTC (3:20 AM PT), cron
  `20 11 * * *`; md2xarticle at 11:40 UTC (3:40 AM PT), cron
  `40 11 * * *`. A manual `workflow_dispatch` runs it on demand.
- **Only when needed.** A small pre-check job, `check_needed`, on
  `ubuntu-latest` reads the earlier `macos-check.yml` runs on `main`
  through the GitHub API and compares their head sha with the current
  head sha of `main`. On `schedule`, if that sha already has a
  successful run, the `macos-latest` job is skipped completely and no
  macOS runner is used. On `workflow_dispatch`, the pre-check is
  bypassed and the macOS job always runs.
- **3-try cap.** On `schedule`, if the unchanged head sha of `main`
  already has 3 earlier completed runs that ended in failure,
  cancellation or timeout, the pre-check skips the macOS job
  (`retry_cap_reached`) instead of retrying every night. A new commit
  on `main` starts the count again, and a manual `workflow_dispatch`
  still runs the macOS job.

GitHub runs `schedule` and `workflow_dispatch` workflows only from the
default branch, so the workflow becomes active for nightly and on-demand
runs once it is on `main`. It reaches `main` through the normal release
branch fold, with the validator Pass on that fold. A fold that carries
only this workflow is workflow-only: no version bump and no PyPI
publish follows it. `pytest_macos` is already out of the blocking
`ci/gate.toml` plans.

### Runner-unavailable deferral and manual OS runs

All three OS runners in `pytest_os.yml` (`windows-latest`, `macos-latest`,
and `ubuntu-24.04-arm`) try to run when selected, but a runner-queue stall
never blocks merges: when `defer_unavailable: true` is set and a runner
cannot be acquired before the job starts, `os_gate` skips with a notice so
the off-peak nightly schedule catches it. Real test failures on a runner that
did start always fail `os_gate` red.

Any suite, especially Windows, macOS, or Linux ARM64, can also be triggered
manually via `workflow_dispatch`. Every passing manual or off-peak OS run
records a v2 `reuse-key` fingerprint so follow-up PR, `merge_group`, fold,
and push runs skip that unchanged test automatically.


## The CI gate must not hold a runner

Never use a polling gate that holds a runner. On 2026-12-04, 18 polling
gates filled the org's concurrent-job limit, so the test jobs they were
waiting on never got runners: a deadlock, with 80 runs queued.

Each workflow ends with a `ci_gate_signal` job (`if: always()`,
5-minute timeout) that runs `ci/ci_gate.py --once --publish-check`. The
job starts only after the other jobs in that workflow have finished, and
it must not wait on other workflows while it holds a runner.

## Merge-queue batching

Every merge-queue ruleset uses `grouping_strategy` ALLGREEN,
`max_entries_to_merge` 4, `min_entries_to_merge` 1,
`min_entries_to_merge_wait_minutes` 1, and `max_entries_to_build` 2.

As of 2026-12-04 these values are live on the-mill (`main` and
`release/0.8.20`) and repo-context-optimizer (`main` and the per-release
queue rulesets, including `release/0.2.2`). They are planned, not yet
applied, on si4ai/.github `main`.

## Ordering the queue with rco (being built)

Mill card 1477. Put non-overlapping PRs next to each other in the
queue, and hold overlapping or dependent ones until the batch ahead
lands. Each batch then runs the union of its PRs' selected tests. This
is being built.

## Per-language test selection (being built)

A one-language change runs no other language's tests. Shared engine
code selects languages by an engine-output fingerprint: only languages
whose fingerprint changes run their tests. The full suite runs only at
the Validator Pass on the fold. This is being built.

## A rate limit fails red

A GitHub API rate limit fails the gate red. The message must say it is
a rate limit and give the reset time. Do not wait the limit out in the
job. The fix is fewer API calls: slower polls if any remain, cached
results for a finished run, and no one `gh run watch` process per open
PR at the same time.

## Windows tests and the Validator pass on main

Any merge into `main`, whether a release-branch fold or anything else,
runs the Windows test job and the Validator pass. A Windows failure
blocks that merge. Card PRs and merge-queue runs into `release/**` skip
Windows.

Linux tests catch functionality. Windows catches only platform issues:
paths and drive letters, case-insensitive compares, CRLF line endings,
file locking on delete or rename, the default cp1252 encoding, and
differences in processes and shell quoting.

Prefer landing PRs, Dependabot included, through the release-branch
fold rather than straight into `main`. This is a preference, not a
`dependabot.yml` rule.

repo-context-optimizer added the Windows job in commit `4a3110d` on
2026-12-03 (card 1225), as an advisory job. On merges into `main` the
job is a block, not advisory.

On md2xarticle, the Validator pass is done by the `grok-bot` desk.

### Adoption

| Repo | Windows job | Notes |
| :--- | :--- | :--- |
| si4ai/.github | being added | A Windows job that runs only on merges into `main`, and blocks them. |
| si4ai/the-mill | being added | A Windows job that runs only on merges into `main`, and blocks them. |
| si4ai/repo-context-optimizer | yes (`pytest_windows`) | The CI change that limits the job to `main` and makes it blocking is being built separately. |
| si4ai/md2xarticle | yes (`pytest_windows` and `package_windows`) | Windows runs only when the PR or merge-group base is `main`, and a failure blocks that merge. The required check names stay `pytest (windows-latest, ...)` and `package (windows-latest, 3.11)`. The release ruleset no longer requires the Windows checks. The Validator pass is done by the `grok-bot` desk. |
| si4ai/grokbot-wake-relay | being added | A Windows job that runs only on merges into `main`, and blocks them. |

A repo that already requires the Windows check names on `release/**`
must drop those names from the release ruleset before Windows is
skipped there. Do not skip the job while the ruleset still requires it.
si4ai/md2xarticle's release ruleset has already dropped those names.

## Dependabot PRs

A workflow rerun keeps the original event payload, so `pr_text` and
`check_pack` re-read the old PR text. Push a fresh commit to retrigger
those checks on the current text. When a lock file bump lands, check
that it does not drop setuptools or pip.

Prefer to retarget Dependabot PRs onto the open release branch so they
land with the fold, rather than opening them straight to `main`.

## Mill seat invites

Seat invites for mill desks use the project roster (`the-mill`), not
the Office roster.

## the-mill pre-release before the fold (from 0.8.23)

the-mill needs a complete install to test, so some bugs show only after
the ship. Starting with 0.8.23, each the-mill release adds a pre-release
step before its fold into `main`. This is for the-mill only for now.

There are no rc branches. The rc work stays on the plain `release/X.Y.Z`
branch.

1. The release desk bumps the version on `release/X.Y.Z` to `X.Y.Zrc1`
   (a PR onto the release branch).
2. Validator gives a Pass at that release-branch head. A Pass is tied to
   the code at a sha: whichever comes first, an rc publish or the fold
   into `main`, needs it. Nothing is tagged before it.
3. The release desk tags `vX.Y.ZrcN` on the passed release-branch head.
   the-mill `release.yml` reruns CI, runs the release pass gate and
   publishes the rc to real PyPI through trusted publishing. An rc tag
   is accepted only from a commit on `origin/release/X.Y.Z`; a final
   `vX.Y.Z` tag still needs `main`. PyPI does not list a pre-release as
   the latest version, and pip skips pre-releases unless the version is
   pinned or `--pre` is passed.
4. The rc is installed with the pin, `the-mill==X.Y.ZrcN`, because
   `mill update` has no `--pre`. It goes on the normal the-mill hosts:
   the shared aws office, which everyone uses, and the dev wall host.
   There is no separate staging office.
5. gardener dogfoods and measures the rc there. A bug is fixed on the
   release branch and the next rc (`rc2`, `rc3`, ...) goes through the
   same sequence: bump, validator Pass at that head, tag, publish,
   install, measure. Using up version numbers is fine.
6. Only after gardener confirms an rc do the final bump to `X.Y.Z`, the
   fold into `main` and the final ship happen.

A Validator Pass carries over from one sha to a later one, rc to rc and
rc to final alike, only across changelog files (`CHANGELOG*.md`,
`changelog.d/**`) and lines that differ only by the old version string
swapped for the new one. Any other change, including doc or skill
wording, needs a fresh Pass. See
[release-pass-gate.md](release-pass-gate.md).

Every other product (repo-context-optimizer, md2xarticle and the rest)
keeps its current flow, with no rc: gardener confirms from the
release-branch head before PyPI. No repo uses TestPyPI; it is dropped
everywhere.

## One validator Pass, then fold into main

The validator Pass is pinned to a version label. Any merge into `main`
needs that Pass, together with the Windows job. Prefer to do this once
per release, on the release-branch fold. If a PR lands on `main` alone,
it still needs both.

## No PyPI publish without a Validator Pass

Every build published to PyPI, a pre-release tag (`v0.8.23rc1`, from its
release branch) or a final tag (`v0.8.23`, on main), needs a Validator Pass at
that code. The reusable `release_pass_gate.yml` runs before `publish_pypi` and
fails unless a Pass sits on the tagged commit, or on an ancestor when every
changed file is a changelog file or differs only by the old release version
replaced with the new one, line by line. Any other change needs a fresh Pass.
See [release-pass-gate.md](release-pass-gate.md).

## Standard product pipeline

the-mill, repo-context-optimizer and md2xarticle share one pipeline
shape. Only the test jobs differ, listed in each repo's `ci/gate.toml`.

- **One `ci.yml`.** A `select` job plans the jobs with the shared
  `tools/gate_plan.py` and the repo's `ci/gate.toml`. The last job,
  `ci_gate` (`needs:` every job, `if: always()`), runs the shared judge.
  Rulesets require `ci_gate` (and `validator` on `main`), not each job.
- **Into main only.** `into_main` jobs (Windows and the full suites) are
  planned only for a pull request, queue entry or push onto `main`.
- **Release tag.** `release.yml` no longer calls `ci.yml` at the tag:
  `release_build.yml` proves `ci_gate` already passed on this tree
  (`ci_check: passed`) and reruns zero tests before PyPI publish.
- **Reuse skip.** A skipped planned job counts only with evidence: the
  caller passes the `reuse-pass` outputs `passed` and `keys` to the judge
  as [reuse-pass.md](reuse-pass.md) shows. A bare skip is red.
- **Shared baseline jobs.** hygiene, pr_text, hidden_code, CodeQL (python
  and actions), actionlint, the rco dogfood, the role trailer where the
  repo uses it, and the shared validator caller (pinned by sha, enforced
  only into `main`, permissions `contents: read`, `pull-requests: read`,
  `statuses: read`).
- **Pack jobs.** `.github/workflows/pack.yml`, called once from `ci.yml`
  with the distribution and CLI names, runs `build_pack` (sdist and
  wheel, dated by the commit, hash-locked build tools), `check_pack`
  (`tools/check_pack.py` on the dist and the git tree, with the
  `SI4AI_PACK_*` profile) and `cli_smoke` (the wheel in a fresh venv from
  a cwd outside git; `<cli> --version` must print the installed
  version). `strict: false` makes `check_pack` report only, for a product
  that still has findings to clean up.
- **Release.** Each product's `release.yml` calls its own `ci.yml` at the
  tag, then `.github/workflows/release_verify.yml` (tag on `main`, dist is
  exactly the tagged wheel and sdist, `check_pack` again), then publishes
  with trusted publishing from its own `publish_pypi` job. The PyPI
  publisher is bound to that file and environment. Never upload by hand
  and never with twine.
- **Per repo.** Test lists stay in each repo. Only the-mill has the SQL
  and no-SQL suites; RCO keeps its own validator checks as fold jobs.

## hybrid-classifier

hybrid-classifier uses the same release branch flow as
repo-context-optimizer. Its first release is `0.1.0`.

- **Rulesets.** `main`, `release` (`release/**`, repository admin may
  bypass) and `release tags` (`v*`), copied from the live
  repo-context-optimizer rulesets. `main` requires a pull request,
  `ci_gate` and the merge queue. The validator Pass on a merge into
  `main` is still required by the release desk before the fold.
- **CI.** One `ci.yml` with the pytest matrix (3.10 to 3.13), `package`
  (sdist and wheel, `twine check`, CLI smoke) and `hygiene`, joined by
  `ci_gate`. It has no `ci/gate.toml`, pack jobs or Windows job yet.
  `ci.yml` gained `workflow_call` so `release.yml` can run it at a tag.
- **Release.** `release.yml` publishes to PyPI by trusted publishing
  through the `pypi` environment, after the shared release pass gate.
  `release_queue.yml` creates and removes the per-branch merge-queue
  ruleset, pinned to the same `si4ai/.github` sha as the other repos.
- **Ruleset sync.** Managed by the shared sync with an empty override
  (`tools/rulesets/overrides/hybrid-classifier.json`). The templates
  differ from the live repo-context-optimizer rulesets today: the
  `main` template also requires the `validator` status, and the
  `release` template sets `do_not_enforce_on_create: true`. A sync
  dry run plans those two changes for both repos, so do not apply the
  sync to hybrid-classifier until that drift is settled.
- **No pre-release.** Like repo-context-optimizer, no rc step.

## agent-efficiency-dashboard

agent-efficiency-dashboard (`aed`) uses the same release branch flow
as repo-context-optimizer and hybrid-classifier. Its first release is
`0.1.0`.

- **CI.** One `ci.yml` with the pytest matrix (3.10 to 3.13), the
  shared `pytest_os` workflow, `package` (sdist and wheel,
  `twine check`, `aed` cli smoke), `hygiene`, `hidden_code`,
  `pack`, `pr_text` and `codeql`, joined by `ci_gate`. It has no
  `ci/gate.toml` yet. `ci.yml` has `workflow_call` so
  `release.yml` can run it at a tag.
- **Release.** `release.yml` mirrors hybrid-classifier: a
  `workflow_dispatch` from `main` builds and verifies only, and a
  `v*` tag push on `main` reruns `ci.yml`, checks the tag against
  the built version, builds the sdist and wheel, and publishes to PyPI
  by trusted publishing through the `pypi` environment, after the
  shared release pass gate. Never upload by hand and never with twine.
- **Pre-ship remeasure.** Like repo-context-optimizer and
  hybrid-classifier, no rc step: gardener remeasures from the
  `release/X.Y.Z` head before the fold into `main` and before PyPI.
- **Rulesets.** `main`, `release` (`release/**`) and `release tags`
  (`v*`) are not set up on this repo yet, and it has no
  `release_queue.yml` yet. Until they are, the release desk checks
  `ci_gate` and the validator Pass by hand before each merge and fold.
- **PRs onto `main`.** Any PR that lands on `main` alone, such as a
  CI or docs change outside a release fold, needs a validator Pass.

## Shared pypi release workflow

the-mill, repo-context-optimizer, hybrid-classifier, md2xarticle and
agent-efficiency-dashboard each carry their own copy of the release
build, verify and publish steps in `.github/workflows/release.yml`.
The shared copies live here:

- `.github/workflows/release_build.yml`: a reusable workflow with the
  build and verify steps. Inputs cover what differs per repo: the dist
  source (built here, or the dist ci built, as in the-mill), the shared
  tools checkout, install, test, dist check, wheel smoke and extra verify
  commands, the version check (`files` or `metadata`), pre-release tags
  on `release/X.Y.Z` (the-mill), the dry-run-from-main check, and when
  the `dist` artifact is uploaded (`always`, `tag` or `never`).
- `actions/publish-pypi/action.yml`: a composite action with the publish
  steps: download the `dist` artifact, refuse unless the
  `gh-action-pypi-publish` image digest matches the pin, then run the
  official image by that digest through
  `actions/publish-pypi/container/action.yml`. The upstream
  `pypa/gh-action-pypi-publish` action derives its image name from
  `github.action_repository` and `github.action_ref`; nested in another
  composite, those name the outer action. Do not nest it. The docker
  action keeps trusted publishing and PEP 740 attestations.
- `workflow-templates/release.yml`: the thin caller for a new repo.

The `publish_pypi` job stays in each repo's own `release.yml`. PyPI
trusted publishing takes the workflow file name from the OIDC
`job_workflow_ref` claim. When a job runs inside a reusable workflow,
that claim names the reusable workflow, and PyPI does not support
reusable workflows in another repo
([troubleshooting](https://docs.pypi.org/trusted-publishers/troubleshooting/),
"Reusable workflows on GitHub";
[warehouse#11096](https://github.com/pypi/warehouse/issues/11096)). A
publish job inside `release_build.yml` would present
`si4ai/.github`'s file and be refused. A composite action runs as steps
of the caller's job, so `job_workflow_ref` stays the repo's
`release.yml`.

**No test reruns at the tag.** By default (`ci_check: passed`),
`release_build.yml` does not run tests. Before it builds, it runs
`tools/release_ci_passed.py`, which proves that the required `ci_gate`
check already passed on the tagged commit's git tree: the fold into
`main`, its merge-queue run, or the push to `main`. The tree is the code
fingerprint the `reuse-pass` gates key on ([reuse-pass.md](reuse-pass.md)),
so a squash, rebase or merge commit with the same tree counts. Only
`ci_gate` runs from `merge_group` or `push` events of this repository's own
branches count, and the newest conclusive one must be a success. When no
such pass is found, or the newest one failed, the build fails with the
reason and runs no tests. A rate limit or API error fails red with its
reset time. The wheel and sdist build, `twine check`, the repo's dist and
smoke checks, and trusted publishing are unchanged. `ci_check: rerun`
restores the old behavior of running the caller's `test_command`.

The `release.yml` template for new repos has no `ci` job that calls
`ci.yml` at the tag, so a new repo gets this default. A repo that moves
over drops its `ci` call at the tag the same way, and grants the `build`
call `actions: read` and `checks: read` for the lookup.

A repo moves over with one PR onto its release branch that replaces the
`build`/`verify` job with a call to `release_build.yml` and the
`publish_pypi` steps with the `publish-pypi` action, both pinned to one
si4ai/.github commit sha, and removes the `ci` job that reruns `ci.yml`
at the tag. The `pass_gate` call stays as it is. Check the move with a
`workflow_dispatch` dry run from `main` before the next tag.

## Gardener PR remeasure comment

On release, fold and bump PRs, gardener posts a remeasure comment as
`si4ai-gardener[bot]`. The comment is informational only and is never a
merge-gate status. Gardener posts at most one comment per reviewed sha.

The comment uses a compact fixed schema:

- verdict: `CLEAN`, `PASS WITH WARNINGS` or `FAIL`.
- measurement type: `tool-level`, `cold-agent` or `unmeasured`.
- `measured_sha` and `pr_head_sha`: note a bump-only diff, or flag the
  comment stale if code changed.
- a summary of checks and timings.
- non-blocking nits, or `none`.

It uses the same public-safe pre-post hygiene scanner as the validator
(see the verdict comment in
[validator-pass.md](validator-pass.md#verdict-comment)): no personal
names, `/workspace` paths, hostnames, IPs, emails, secrets, or internal
mill letter or card IDs.

Timing: do not open an early draft fold PR just to host a comment. If a
PR already exists at the measured sha, comment right away. Otherwise
post on the fold PR (`release/X.Y.Z` into `main`) once the release desk
opens it.

## Outcome remeasure, card closing and issue handoff

We remeasure outcomes, and gardener is the primary desk that
remeasures.

- **Card closing.** Gardener closes cards that require a remeasure once
  verified. The release desk closes all other shipped cards in the
  release scope at post-ship.
- **Issue handoff.** Any bugs or shortcomings surfaced by CI, a
  validator Pass or a remeasure are handed off to the owning builder
  (builder, gardener for docs and skills, `wall-ui`, typesetter,
  `grok-tui` and others).

## Where a release bug gets fixed

Guidance, not a gate. It depends on when the repo can remeasure.

- Repos that remeasure before the ship (repo-context-optimizer,
  hybrid-classifier and the rest): fix a bug found in remeasure or
  validation on the release branch, before that release ships.
- Repos that must ship and install to remeasure (the-mill): a blocker
  found in the rc1 remeasure, before the final tag is cut, gets an rc2
  fix through the pre-release steps above. Once the final tag is cut,
  or after ship and install, fix the bug in the next release; do not
  re-tag or re-publish.

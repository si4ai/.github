# Release flow

How work reaches `main` in any si4ai repo. One release branch per
release, CI as the gate on every merge onto it, and one validator Pass
on the whole branch after the fold PR's CI is green. Pair with
[validator-pass.md](validator-pass.md) for the validator status check.
Tag, publish and install stay in each repo's own ship docs.

## End-to-end pipeline diagram

These diagrams show the shared pipeline merged in si4ai/.github at
`643eeed1`. `agent-efficiency-dashboard`, `hybrid-classifier` and
`repo-context-optimizer` use the shared CI stack on `main`. `the-mill`
uses it on `release/0.9.7` and `md2xarticle` on `release/0.2.1`; their
`main` branches keep the older callers until those release branches fold.
Each product repo pins its own shared-workflow commit. See
[ci-setup.md](ci-setup.md).

### Shared CI

```mermaid
flowchart TD
    PR["open or sync PR"] --> CALL["thin repo ci.yml calls shared ci-core.yml"]
    PR --> PRT["separate pr_text.yml: pr_text / event"]
    PR_EDIT["PR title or body edited"] --> PRT
    CALL --> SELECT["select: gate_plan.py plan + check_pins + check_drift"]
    CALL --> PRE["fast pre-CI: strict hygiene + hidden_code"]
    SELECT --> REUSE["reuse v2: job, input_hash, os, Python minor version, scope"]
    REUSE -->|hit| VALJOB
    REUSE -->|miss| HEAVY
    PRE -->|pass| HEAVY
    PRE -->|fail| COREGATE["core_gate: verifies plan and reuse via API"]
    HEAVY["Linux pytest 3.10 or full 3.10/3.11/3.13 matrix, codeql_python, codeql_actions, pack"]
    REUSE -->|Windows planned and miss| WIN["ci-core pytest_windows"]
    PRE -->|pass, Windows planned| WIN
    WIN -->|tests passed| WINKEY["Record Windows reuse key"]
    WINKEY --> VALJOB
    HEAVY --> VALJOB
    SELECT --> LIGHT["actionlint when planned"]
    LIGHT --> VALJOB
    PRE -->|pass| CONFORM["protocol_conformance"]
    SELECT --> CONFORM
    CONFORM --> VALJOB["validator when planned: last, after all core CI"]
    VALJOB --> COREGATE
    COREGATE --> CUSTOM["Repo-specific suites when planned and pre-CI passed: sql_book, SPIN protocol_conformance, readme_ledger, offline"]
    CUSTOM --> GATE["ci_gate in the caller; merge queue rechecks PR text"]
    COREGATE --> GATE
    OFFPEAK["daily off-peak schedule or manual workflow_dispatch"] --> OS["separate non-blocking pytest-os.yml calls pytest_os.yml"]
    OS --> OSR["Windows, macOS and Linux ARM64"]
    OSR --> OSGATE["os_gate; outside ci_gate and rulesets"]
    GATE --> MERGE["Builder merges card onto release branch via merge queue or direct merge"]
    PRT --> MERGE
```

### Release and handoffs

Every handoff between desks is an explicit AWS mill mail
(`mill send` or `mill reply`).

```mermaid
flowchart TD
    AGREE["human agrees the release lineup"] --> CUT["Release cuts release/X.Y.Z"]
    CUT --> BUILD["Builder merges card PRs onto the release branch through shared CI"]
    BUILD --> HANDOFF["Builder mails the green release-branch head to remeasure desk"]
    HANDOFF -->|the-mill installed rc, rco| GM["Gardener: Loop-1 agent UX remeasure"]
    HANDOFF -->|aed| AM["Auditor: dogfood aed"]
    HANDOFF -->|hc| BM["Boxwatch: dogfood hc on real classifier packs"]
    GM -->|GO| READY["Release: dogfood GO"]
    AM -->|GO| READY
    BM -->|GO| READY
    GM -->|HOLD| BUILD
    AM -->|HOLD| BUILD
    BM -->|HOLD| BUILD
    READY --> STAMP["Release bumps version and stamps CHANGELOG.md with si4ai changelog: rco security scan + classifier provenance"]
    STAMP --> OPENFOLD["Release opens fold PR release/X.Y.Z into main FIRST"]
    OPENFOLD --> FOLDCI["Wait for 100% fold CI green: Windows, full Python matrix, pack, hygiene, CodeQL, protocol_conformance, all other checks"]
    FOLDCI -->|failure| BUILDFIX["Builder fixes onto release/X.Y.Z"]
    BUILDFIX --> FOLDCI
    FOLDCI -->|all green| VAL["Validator runs LAST: one independent Pass on the fold PR head SHA"]
    VAL -->|Pass| FOLD["Release merges fold PR into main"]
    FOLD --> MAIN["Push to main: full scope, reuse matching passes"]
    MAIN --> PREFLIGHT["si4ai ship preflight: CI drift fails closed"]
    PREFLIGHT --> TAG["Release tags vX.Y.Z on passed main"]
    TAG --> REL["release_build.yml: ci_check=passed proves ci_gate passed on exact tree, zero test reruns"]
    TAG --> PASSGATE["release_pass_gate.yml: checks Validator Pass"]
    REL --> PYPI["Repo release.yml publish_pypi: digest-pinned actions/publish-pypi"]
    PASSGATE --> PYPI
    PYPI --> PUB["Release: GitHub Release and host installs"]
    PUB --> POST["Release announces by AWS mill mail and closes non-remeasured shipped cards"]
    PUB --> POSTA["Auditor: upgrade aed on the shared box and remeasure outcomes"]
    PUB --> POSTH["Boxwatch: switch to new hc and dogfood real classifier packs"]
    GM -->|GO| GC["Gardener closes remeasured the-mill and rco cards"]
    POSTA -->|verified| AC["Auditor closes verified aed cards"]
    POSTA -->|regression| BUILD
    POSTH -->|bugs or regressions| BUILD
```

The fold into `main` and the post-merge push run the same CI as the pull
request above, with the full Python matrix. Release and Auditor give input
on the pipeline from their own roles; Validator gives the final pass.

## Release pipeline order

Every si4ai repo follows this order for a final release:

1. Builder lands all release PRs onto `release/X.Y.Z`, each merged with
   green PR CI.
2. The product dogfood or pre-ship outcome desk (Gardener, Boxwatch or
   Auditor, see [per-repo owners](#outcome-remeasure-owners)) gives GO on
   `release/X.Y.Z`.
3. Release bumps the version and `CHANGELOG.md`, then opens the fold PR
   `release/X.Y.Z` into `main` **FIRST** (`si4ai ship fold-pr`). Release
   waits for **100% fold CI green** (`si4ai ci wait`), including
   `pytest_windows`, the full Python 3.10/3.11/3.13 matrix, `pack`,
   `hygiene`, CodeQL, `protocol_conformance`, repo-specific checks,
   `pr_text` and `ci_gate`. Only unplanned jobs and skips backed by
   proven reuse are acceptable skips. If any check fails, especially a
   fold-only check, Builder fixes it onto `release/X.Y.Z` and fold CI
   re-runs until green **before** Validator is woken.
4. **Validator runs LAST**, on the 100%-CI-green fold PR head SHA.
   Release wakes Validator only after step 3. Validator starts with
   `si4ai validate preflight --repo R --pr N --sha SHA`, which refuses
   the review unless that fold PR's CI is green, and performs a single RC
   pass. If the fold PR head changes, wait for that new head's CI to be
   green before any new validation.
5. Once Validator posts PASS on that exact head SHA, Release
   enqueues or merges the fold PR, tags `vX.Y.Z`, and publishes to PyPI.

In `ci-core.yml`, the `validator` job waits for every other core CI job
and runs, when planned, only if each one succeeded or was intentionally
skipped. `core_gate` then judges all of them, including `validator`.
Repo-specific caller jobs and the separate `pr_text` workflow also finish
before the Validator desk starts; `si4ai validate preflight` checks the
fold PR's complete set of workflows.

## Roles, approvals and mail handoffs

Once the human agrees to a release lineup, the desks run that release
without further intermediate approvals: queue and merge green PRs, resolve
merge conflicts and CI failures, hand the finished branch to the repo's
remeasure desk, and hold the release to fix remeasure issues when Release
has not started. New schema or index changes still need the human's
review first.

Send explicit AWS mill mail (`mill send`, or `mill reply` within a
thread) to the next desk at every transition. Include the repo, branch,
exact commit SHA and the next action.

| Role | Responsibility |
| :--- | :--- |
| Release | cuts release branches, bumps versions, stamps `CHANGELOG.md` with the central generator, folds into `main`, tags, publishes to PyPI and GitHub Releases, and closes non-remeasured shipped cards. |
| Builder | implements cards, merges them onto the release branch, fixes CI failures and conflicts, and fixes bugs found by verification or remeasures. |
| Validator | independent Pass: verifies `pytest`, CI, wheel and `twine`, SPIN, and the merge gate for every repo. |
| Gardener | Loop-1 agent UX remeasures for `the-mill` and `repo-context-optimizer`; closes its remeasured cards on GO. |
| Auditor | dogfoods `agent-efficiency-dashboard` and runs its post-release outcome remeasure; closes verified shipped `aed` cards or files regressions. |
| Boxwatch | real-outcome dogfooding and remeasures for `hybrid-classifier` across real classifier packs on each new `hc` release. |

| Transition | AWS mill mail |
| :--- | :--- |
| Release cuts `release/X.Y.Z` | Release to Builder: the release branch is ready. |
| Card PRs are merged and CI is green | builder desk to the per-repo remeasure desk and Release. |
| fold PR CI is green | Release to Validator: fold PR and exact head SHA for the final Pass. |
| validation finished | Validator to the requesting desk and Release: Pass or failure. |
| remeasure finished | remeasure desk to Release and Builder: GO, or HOLD with the findings. |
| Release published and installed | Release to the per-repo remeasure desk (`si4ai ship announce`). |
| Post-release regression | remeasure desk to Builder and Release with the findings. |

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
- CI runs the tests that rco says are necessary. A code change for which
  rco selects zero tests falls back to full pytest.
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

## OS checks run outside the blocking pipeline

`pytest_macos` and `pytest_linux_arm64` are not part of the blocking gate
(`ci_gate` or `release.yml`). `ci-core.yml` does not implement either job;
planning one there fails closed.

GitHub's free hosted `macos-latest` (`arm64`) runner pool can be
congested, and GitHub cancels a queued job after 15 minutes when no
hosted runner is acquired ("The job was not acquired by Runner of type
hosted even after multiple attempts"). That cutoff is GitHub's and does
not depend on the job's own `timeout-minutes: 60`. Moving these checks
out of the blocking pipeline keeps a slow runner from stalling a release
fold or a PyPI publish.

### Daily shared OS check (`pytest-os.yml`)

Every current and future product repo copies
[`workflow-templates/pytest-os.yml`](../workflow-templates/pytest-os.yml)
to `.github/workflows/pytest-os.yml`, alongside the `ci.yml` and
`pr_text.yml` templates, with all three at the same pinned
si4ai/.github commit. It calls the reusable
`.github/workflows/pytest_os.yml` with `daily_os_check: true`.

- **Daily schedule.** The template runs at 10:00 UTC (2:00 AM PT,
  3:00 AM PDT), cron `0 10 * * *`. A scheduled run covers Windows
  (`windows-latest`), macOS (`macos-latest`) and Linux ARM64
  (`ubuntu-24.04-arm`) with the full suite. `daily_os_check: true` makes
  every scheduled run include both macOS and Linux ARM64.
- **Manual dispatch.** `workflow_dispatch` runs all three by default, or
  the `os` chosen (`windows`, `macos`, `linux_arm64`), with `scope`
  `full` (default) or `selected`. The template default Python versions
  are `3.10` and `3.13`.
- **Non-blocking.** `os_gate` reports real test failures as red, but this
  workflow is not part of `ci_gate` and is not required by branch or tag
  rulesets. A red or cancelled run never blocks a merge, a fold or a
  publish.

When migrating a repo, delete its legacy macOS-only `macos-check.yml` to
avoid duplicate runs. `tools/check_drift.py` also accepts the unified
caller under the existing `macos-check.yml` filename when it runs both
macOS and Linux ARM64 without a legacy pre-check.

GitHub runs `schedule` and `workflow_dispatch` workflows only from the
default branch, so the workflow becomes active for daily and on-demand
runs once it reaches `main` through the normal release branch fold.
`the-mill` `main` still has its legacy macOS-only `macos-check.yml` until
`release/0.9.7` folds.

### Runner-unavailable deferral and manual OS runs

`ci-core.yml` runs its blocking Windows job itself and records each
Windows reuse key after that leg's tests succeed.

The separate `pytest_os.yml` supports `windows-latest`, `macos-latest`,
and `ubuntu-24.04-arm`. When `defer_unavailable: true` is set and a runner
cannot be acquired before the job starts, `os_gate` skips with a notice so
the off-peak nightly schedule catches it. Real test failures, a failed
download of per-leg status artifacts, and missing leg records fail
`os_gate` red. `ci-core.yml` does not implement `pytest_macos` or
`pytest_linux_arm64`; planning either one there fails closed.

Any suite can also be triggered manually via `workflow_dispatch`.
Scheduled and manual runs execute fresh. Every passing manual or off-peak
OS run in `pytest_os.yml` records a v2 `reuse-key` fingerprint so
follow-up PR, `merge_group`, fold, and push runs can skip that unchanged
test.


## The CI gate must not hold a runner

Never use a polling gate that holds a runner. On 2026-12-04, 18 polling
gates filled the org's concurrent-job limit, so the test jobs they were
waiting on never got runners: a deadlock, with 80 runs queued.

Migrated repos end `ci-core.yml` with `core_gate` and their thin
`ci.yml` with one `ci_gate` job (`if: always()`, 5-minute timeout). It
starts only after the jobs it needs have finished and does not hold a
runner while waiting. Older callers may still use a `ci_gate_signal`
job that runs `ci/ci_gate.py --once --publish-check`; the same rule
applies to it.

## Merge-queue batching

Every merge-queue ruleset uses `grouping_strategy` ALLGREEN,
`max_entries_to_merge` 4, `min_entries_to_merge` 1,
`min_entries_to_merge_wait_minutes` 1, and `max_entries_to_build` 2.

As of 2026-12-04 these values are live on the-mill (`main` and
`release/0.8.20`) and repo-context-optimizer (`main` and the per-release
queue rulesets, including `release/0.2.2`). They are planned, not yet
applied, on si4ai/.github `main`.

## Ordering the queue with rco

`tools/queue_batch.py` selects armed, non-draft PRs for the merge queue.
It asks `rco merge-check --order` which PRs overlap, keeps a group that
does not overlap itself or the queued PRs, and holds the rest with the
`queue-hold` label. It is a dry run by default; `--apply` makes the
changes. See [ci-setup.md](ci-setup.md#queue-batching).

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
blocks that merge. In `ci-core.yml`, targeted Windows tests also run on
`release/*` when `ci/gate.toml` plans them there.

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
| si4ai/.github | `fixtures_windows` and `core_fixture` on Windows | Both run on pull requests, merge-queue entries and pushes into `main`, and block through `ci_gate`. |
| si4ai/agent-efficiency-dashboard | `core / pytest_windows` | thin `ci.yml`, separate `pr_text.yml` and daily `pytest-os.yml` on `main`. |
| si4ai/hybrid-classifier | `core / pytest_windows` | `ci/gate.toml` plans Windows on `release/**` and `main`. |
| si4ai/the-mill | `core / pytest_windows` and repo-specific `mill_windows` on `release/0.9.7` | Shared stack and daily `pytest-os.yml` on `release/0.9.7`; `main` keeps the older caller until that fold. |
| si4ai/repo-context-optimizer | `core / pytest_windows` | thin `ci.yml`, separate `pr_text.yml` and daily `pytest-os.yml` on `main`. |
| si4ai/md2xarticle | On `main`, `pytest_windows` and `package_windows` on folds into `main` | Shared stack on `release/0.2.1`; `main` keeps the older caller until that fold. The Validator pass is done by the `grok-bot` desk. |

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
2. After the CI checks for that rc are green, Validator gives a Pass at
   that release-branch head for the pre-release. A Pass is tied to the
   code at a sha: whichever comes first, an rc publish or the fold into
   `main`, needs it. Nothing is tagged before it. The final release still
   follows the [release pipeline order](#release-pipeline-order): any
   final Validator review starts only after the final fold CI is green.
3. The release desk tags `vX.Y.ZrcN` on the passed release-branch head.
   The release workflow on that branch runs the release pass gate and
   publishes the rc to real PyPI through trusted publishing. An rc tag
   is accepted only from a commit on `origin/release/X.Y.Z`; a final
   `vX.Y.Z` tag still needs `main`. PyPI does not list a pre-release as
   the latest version, and pip skips pre-releases unless the version is
   pinned or `--pre` is passed.
4. The rc is installed with the pin, `the-mill==X.Y.ZrcN`, because
   `mill update` has no `--pre`. It goes on the normal the-mill hosts:
   the shared aws office, which everyone uses, and the dev wall host.
   There is no separate staging office.
5. Gardener runs the Loop-1 agent UX remeasure of the rc there. A bug is fixed on the
   release branch and the next rc (`rc2`, `rc3`, ...) goes through the
   same sequence: bump, validator Pass at that head, tag, publish,
   install, measure. Using up version numbers is fine.
6. Only after Gardener gives an rc GO do the final bump to `X.Y.Z`, the
   fold into `main` and the final ship happen.

A Validator Pass carries over from one sha to a later one, rc to rc and
rc to final alike, only across changelog files (`CHANGELOG*.md`,
`changelog.d/**`) and lines that differ only by the old version string
swapped for the new one. Any other change, including doc or skill
wording, needs a fresh Pass. See
[release-pass-gate.md](release-pass-gate.md).

Every other product (repo-context-optimizer, md2xarticle and the rest)
keeps its current flow, with no rc: the repo's remeasure desk
([per-repo owners](#outcome-remeasure-owners)) takes the release-branch head
before PyPI. Auditor and Boxwatch also remeasure after each new release
ships. No repo uses TestPyPI; it is dropped everywhere.

## Open the fold PR, then one validator Pass, then merge into main

The validator Pass is pinned to a version label. Any merge into `main`
needs that Pass, together with the Windows job. Prefer to do this once
per release, on the release-branch fold, after all of the fold PR's CI is
green ([release pipeline order](#release-pipeline-order)). If a PR lands
on `main` alone, it still needs both, and Validator reviews it only after
its CI is green.

## No PyPI publish without a Validator Pass

Every build published to PyPI, a pre-release tag (`v0.8.23rc1`, from its
release branch) or a final tag (`v0.8.23`, on main), needs a Validator Pass at
that code. The reusable `release_pass_gate.yml` runs before `publish_pypi` and
fails unless a Pass sits on the tagged commit, or on an ancestor when every
changed file is a changelog file or differs only by the old release version
replaced with the new one, line by line. Any other change needs a fresh Pass.
See [release-pass-gate.md](release-pass-gate.md).

## Standard product pipeline

Migrated product repos share one pipeline shape. Only the test jobs
differ, listed in each repo's `ci/gate.toml`.

- **Thin `ci.yml`.** The repo's `ci.yml`
  ([`workflow-templates/ci.yml`](../workflow-templates/ci.yml)) calls
  `si4ai/.github/.github/workflows/ci-core.yml` at a pinned SHA and adds
  repo-specific jobs. The last job, `ci_gate` (`if: always()`), runs the
  shared judge. Every current and future product repo uses all three
  templates at the same pin: `ci.yml`, `pr_text.yml` and `pytest-os.yml`.
  Fix a shared CI bug in si4ai/.github, then roll the new pin out to
  every repo.
- **Separate PR text.** The repo's `pr_text.yml` calls the shared
  `si4ai/.github/.github/workflows/pr_text.yml` and checks PR titles and
  bodies. It has its own concurrency group. `ci.yml` runs on PR `opened`,
  `synchronize` and `reopened`; `pr_text.yml` also runs on `edited` and
  `ready_for_review`. Editing a title or body therefore does not cancel
  or rerun code CI. On `merge_group`, the caller's `ci_gate` checks the
  latest PR text again.
- **Required checks.** Rulesets require `ci_gate` and `pr_text / event` (and
  `validator` on `main`), not each job. Update each repo's ruleset in
  lockstep with its thin-caller PR.
- **Python versions.** Ordinary feature PRs run Linux Python 3.10.
  Dependency and `pyproject.toml` changes, folds into `main`,
  merge-queue runs and pushes into `main`, and scheduled or manual runs
  use 3.10, 3.11 and 3.13. Builder owns a red `main` caused by a
  3.11-only or 3.13-only break.
- **Into main only.** `into_main` jobs are planned only for a pull
  request, queue entry or push onto `main`.
- **Ship preflight.** `si4ai ship preflight` runs the deterministic
  drift check (`si4ai ci check-drift`) and fails closed on any drift.
  There is no bypass flag. The compact preflight line prints the drift
  result and the `CHANGELOG.md` status (`ok`, `unstamped`, or `missing`).
- **Shared changelog & security provenance.** Before the bump PR and the
  `v*` tag, Release uses the central generator
  `tools/changelog_generate.py` to stamp the version's changelog entry.
  The tag workflows do not generate the changelog themselves. Stamp
  `CHANGELOG.md` with `si4ai changelog --repo <checkout> --version <ver> --write`
  (passing `--security-json` and/or `--rco-scan-json` when scan and
  artifact provenance files are produced). `si4ai changelog` creates
  `CHANGELOG.md` if missing, replaces an existing `## Unreleased` or
  `## TBD (upcoming)` block cleanly, prepends above prior stamped releases,
  and is idempotent on re-run. Every stamped `## <version> - <YYYY-MM-DD>`
  entry includes a `### security & provenance` block recording:
  1. `rco` security scan version, outcome, finding counts, and exact scan
     classifier artifacts (name, artifact ID, manifest SHA-256, mode).
  2. `hc` / `hc-runtime` version, bundle signature/manifest verification
     status, and shipped/referenced classifier bundles (name, artifact ID,
     manifest SHA-256, mode).
  Unavailable fields are emitted explicitly as `not recorded` or `none`.
  Verify at bump time with `si4ai changelog --repo <checkout> --version <ver> --check`
  or `si4ai ship bump-pr --require-changelog`. Both checks fail unless that version's entry
  contains the four fields of a complete `### security & provenance` block.
  Auto-discovery of shipped bundles scans only `src/` and repo-root Python
  packages, skipping test, fixture, scratch, artifact and build directories.
  Re-running for an existing version preserves its stamped date and
  provenance; pass `--date` to change the date, or `--security-json` /
  `--rco-scan-json` to update provenance.
- **Release tag.** The current template `workflow-templates/release.yml`
  does not call `ci.yml` at the tag: `release_build.yml` proves
  `ci_gate` already passed on this tree (`ci_check: passed`) and reruns
  zero tests before PyPI publish. In parallel, `release_pass_gate.yml`
  checks the Validator Pass. The repo's own `publish_pypi` job waits for
  both and uses the digest-pinned `actions/publish-pypi`.
- **Reuse skip.** A skipped planned job counts only with evidence:
  `core_gate` passes the `reuse` outputs `passed` and `keys` to the
  judge as [reuse-pass.md](reuse-pass.md) shows. A bare skip is red.
- **Shared baseline jobs.** `ci-core.yml` runs hygiene, hidden_code and
  the pin and drift checks first, then the planned test, CodeQL (python
  and actions), pack, actionlint and protocol conformance jobs. When
  planned, `validator` runs last, only after those jobs succeeded or were
  intentionally skipped, and before `core_gate`.
  PR text runs in the separate workflow.
- **Pack jobs.** The `pack` job in `ci-core.yml` builds the sdist and
  wheel, dated by the commit, and runs `tools/check_pack.py` on the dist.
  An empty `dist_name` skips it. `pack_strict: false` makes
  `check_pack` report only, for a product that still has findings to
  clean up. Legacy callers and some repos also use
  `.github/workflows/pack.yml`, which runs `build_pack`, `check_pack`
  and `cli_smoke` (the wheel in a fresh venv from a cwd outside git;
  `<cli> --version` must print the installed version).
- **Release.** A legacy caller runs `.github/workflows/release_verify.yml`
  (tag on `main`, dist is exactly the tagged wheel and sdist,
  `check_pack` again) instead of `release_build.yml`. In both cases the
  repo publishes with trusted publishing from its own `publish_pypi` job
  in `.github/workflows/release.yml`. The PyPI publisher is bound to that
  file and environment. Never upload by hand and never with twine.
- **Per repo.** Test lists stay in each repo. Only the-mill has the SQL
  and no-SQL suites; RCO keeps its own validator checks as fold jobs.

## hybrid-classifier

hybrid-classifier uses the same release branch flow as
repo-context-optimizer. Its first release is `0.1.0`.

- **Rulesets.** `main`, `release` (`release/**`, repository admin may
  bypass) and `release tags` (`v*`), copied from the live
  repo-context-optimizer rulesets. `main` requires a pull request,
  `ci_gate` and the merge queue. The validator Pass on a merge into
  `main` is still required by the release desk before merging the fold PR, after fold CI is green.
- **CI.** On `main`, a thin `ci.yml` calls `ci-core.yml`, with separate
  `pr_text.yml` and daily non-blocking `pytest-os.yml` workflows.
  `ci/gate.toml` plans the shared tests, Windows, `pack`, CodeQL and
  `protocol_conformance` jobs, joined by `ci_gate`.
- **Release.** `release.yml` calls `release_build.yml` and
  `release_pass_gate.yml`, then publishes to PyPI by trusted publishing
  through the `pypi` environment.
  `release_queue.yml` creates and removes the per-branch merge-queue
  ruleset, pinned to the same `si4ai/.github` sha as the other repos.
- **Ruleset sync.** Managed by the shared sync with an empty override
  (`tools/rulesets/overrides/hybrid-classifier.json`). Run a dry run and
  review the planned changes before applying a sync
  ([rulesets-sync.md](rulesets-sync.md)).
- **No pre-release.** Like repo-context-optimizer, no rc step. Boxwatch
  dogfoods `hc` from the release-branch head before the fold and again
  whenever a new `hc` release ships, using real classifier packs. Release
  mails Boxwatch after publishing so it can switch to the new release.
  Boxwatch sends bugs, regressions and outcome differences back to
  Builder.

## agent-efficiency-dashboard

agent-efficiency-dashboard (`aed`) uses the same release branch flow
as repo-context-optimizer and hybrid-classifier. Its first release is
`0.1.0`.

- **CI.** On `main`, a thin `ci.yml` calls `ci-core.yml`, a separate
  `pr_text.yml` checks PR text, and the daily non-blocking `pytest-os.yml`
  runs Windows, macOS and Linux ARM64. All three use the same pin.
  `ci/gate.toml` plans the jobs. aed has no merge queue, so the canary reports
  merge-queue push reuse as `N/A (no merge queue)`.
- **Release.** On `main`, `release.yml` calls `release_build.yml` and
  `release_pass_gate.yml`, then publishes with `actions/publish-pypi`
  through the `pypi` environment. A `workflow_dispatch` from `main` is a
  dry run: build and verify only. Never upload by hand and never with
  twine.
- **dogfooding and remeasure.** Like repo-context-optimizer and
  hybrid-classifier, no rc step. Auditor dogfoods `aed` from the
  `release/X.Y.Z` head before the fold into `main` and before PyPI. After
  each release ships, Auditor upgrades `aed` on the shared box,
  remeasures real outcomes, and closes verified shipped `aed` cards or
  files regressions.
- **Rulesets.** `main`, `release` (`release/**`) and `release tags`
  (`v*`) are not set up on this repo yet, and it has no
  `release_queue.yml` yet. Until they are, the release desk checks
  `ci_gate` and the validator Pass by hand before each merge and fold.
- **PRs onto `main`.** Any PR that lands on `main` alone, such as a
  CI or docs change outside a release fold, needs a validator Pass.

## Shared pypi release workflow

Every product repo keeps its own `.github/workflows/release.yml`. A
current caller delegates build and verify to the shared workflow below;
older copies still carry their own build, verify and publish steps.
The shared copies live here:

- `.github/workflows/release_build.yml`: a reusable workflow with the
  build and verify steps. Inputs cover what differs per repo: the dist
  source (built here, or the dist ci built, as in the-mill), the shared
  tools checkout, install, test, dist check, wheel smoke and extra verify
  commands, the version check (`files` or `metadata`), pre-release tags
  on `release/X.Y.Z` (the-mill), the dry-run-from-main check, and when
  the `dist` artifact is uploaded (`always`, `tag` or `never`).
  A repo with several packages calls this workflow once per package.
  `pre_build_command` (default empty) runs a bash command before the build,
  `build_dir` (default `.`) selects the package directory, and
  `artifact_name` (default `dist`) names the uploaded artifact. Each call
  still writes to `dist/` on its own runner, so `twine check`, both version
  checks and the dist and smoke commands are unchanged. With
  `require_pyproject`, the workflow checks `<build_dir>/pyproject.toml`
  after the pre-build command. A `build_dir` other than `.` requires the
  default `build_command`. The publish job passes the same artifact name
  to `publish-pypi` as `artifact`. For example, `build_runtime` uses
  `pre_build_command: python tools/build_runtime_pkg.py`,
  `build_dir: runtime_pkg` and `artifact_name: dist-runtime`.
- `.github/workflows/release_pass_gate.yml`: a reusable workflow that
  checks the `validator` success status (`validator_pass`) for the tagged
  commit before publishing. The template calls it alongside
  `release_build.yml`, and `publish_pypi` needs both.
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

### Tag checks for release callers

- The current `release.yml` callers on the-mill and
  repo-context-optimizer use the shared `release_build.yml` and
  `release_pass_gate.yml`. With the default `ci_check: passed`, the build
  requires a successful `ci_gate` on the same tree.
- A repo that needs to rerun tag tests can set `ci_check: rerun` and
  supply `test_command`. Keep `publish_pypi` in each repo's own
  `release.yml`, because PyPI OIDC requires it. Run a
  `workflow_dispatch` dry run from `main` before changing a caller.

## Outcome remeasure owners

| Repo | Owner | Outcome remeasure | Card closing |
| :--- | :--- | :--- | :--- |
| `the-mill`, `repo-context-optimizer` (`rco`) | Gardener | Loop-1 agent UX A/B remeasures against real outcomes: docs, skills, `--help`, and error recovery in at most one retry. Uses subagents for now. the-mill is measured on the installed rc; rco from the release-branch head. | Gardener closes its remeasured cards on GO. |
| `agent-efficiency-dashboard` (`aed`) | Auditor | dogfoods `aed`. After each release, upgrades `aed` on the shared box and remeasures against the real-outcome workflow. | Auditor closes verified shipped `aed` cards or files regressions. |
| `hybrid-classifier` (`hc`) | Boxwatch | dogfoods `hc` end to end on real classifier packs and reports bugs, regressions and outcome differences. Release notifies Boxwatch whenever a new `hc` release ships so Boxwatch can switch to it. | remeasure cards stay open until Boxwatch reports; Release closes non-remeasured shipped cards. |
| `md2xarticle` and other products | Gardener | Gardener confirms the release-branch head, as before this split. | Gardener closes cards that require its remeasure once verified. |

Across all repos, **Validator** owns `pytest`, CI, wheel and `twine`,
SPIN and merge-gate verification, and gives the independent Pass.
Outcome remeasures do not replace that Pass and are not merge-gate
statuses.

## Gardener PR remeasure comment

On release, fold and bump PRs for the repos Gardener remeasures, gardener posts a remeasure comment as
`si4ai-gardener[bot]`. The comment is informational only and is never a
merge-gate status. Gardener posts at most one comment per reviewed sha.

The comment uses a compact fixed schema:

- verdict: `CLEAN`, `PASS WITH WARNINGS` or `FAIL`.
- measurement type: `cold-agent-ab`, or `unmeasured` with the reason.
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

## Gardener remeasure scorecard

Every Gardener remeasure compares Loop-1 agent UX on the candidate with
the prior PyPI release. Gardener uses subagents for now and reports each
part in the remeasure comment above.

1. **Task completion.** Agents complete new and changed tasks using the
   docs, skills and `--help`.
2. **Error recovery.** An agent recovers from a misuse or refused-flag
   error within at most one retry, using `--help` and the error text.
3. **Token efficiency.** Compare the tokens, messages and tool calls the
   agents need to complete the same tasks.
4. **Docs, skill and `--help` parity.** Docs, each shipped skill
   (`mill-desk` for the-mill) and each command's `--help` match the
   shipped flags, with no stale steps.

A part that does not apply to the release is reported as not
applicable, with the reason, rather than left out. A regression in any
part is a finding handed to the owning desk.

## Outcome remeasure, card closing and issue handoff

The [per-repo owner](#outcome-remeasure-owners) remeasures each repo's
outcomes.

- **Card closing.** Gardener closes remeasured `the-mill` and `rco` cards
  on GO. Auditor closes verified shipped `aed` cards after its
  post-release remeasure, or files regressions. For `hc`, leave remeasure
  cards open until Boxwatch reports on the release. The release desk
  closes all other shipped cards in the release scope at post-ship with
  `si4ai ship close-cards`, passing each card that still needs a remeasure
  as `--remeasure-card`. Those cards remain open; the command reports
  them under the existing `left_for_gardener` field, regardless of which
  desk owns the remeasure.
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

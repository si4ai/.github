# CI setup

How CI is wired in the si4ai repos. This page describes the shared CI
merged in si4ai/.github at `643eeed1`. Product repos that have not adopted
it still run their older callers (see "What each repo runs"). It does not
repeat the release flow: see [release-flow.md](release-flow.md) for how
work reaches `main`, [reuse-pass.md](reuse-pass.md) for skipping jobs that
already passed, and [validator-pass.md](validator-pass.md) for the
Validator status check.

## Shared core CI and thin callers

Each migrated repo has a thin `.github/workflows/ci.yml`, copied from
[`workflow-templates/ci.yml`](../workflow-templates/ci.yml). Its `core`
job calls the reusable `.github/workflows/ci-core.yml` at a full commit
SHA. The repo caller keeps only its repo-specific jobs (SQL, SPIN and
similar suites) and the final `ci_gate`. Fix a CI bug in the shared
workflow here, then roll the new pin out to every repo.

1. **Fast pre-CI gate.** `select`, `hygiene` and `hidden_code` start
   together. `select` plans the jobs and also runs `check_pins` and
   `check_drift`. `hygiene` scans the commit range with
   `tools/check_hygiene.py --strict`, and `hidden_code` runs
   `tools/check_hidden_code.py`. `reuse` looks up earlier passes after
   `select`. If a pre-CI check fails, no test, CodeQL or pack job starts.
2. **Heavy jobs.** Linux `pytest` (3.10), `pytest_py311`,
   `pytest_py313`, `pytest_windows`, `codeql_python`, `codeql_actions`
   and `pack` run when planned and not reused. `actionlint` also depends
   on `select`. When `actionlint` is not
   installed, its job installs a pinned version and verifies its sha256.
   When planned, `validator` runs after all of these jobs and the shared
   `protocol_conformance` job, only if every one succeeded or was
   intentionally skipped.
3. **Core gate.** `core_gate` (`if: always()`) runs
   `tools/gate_plan.py judge --core-only` and proves reused skips again.
   A planned core job that `ci-core.yml` does not implement, such as
   `pytest_macos` or `pytest_linux_arm64`, fails the gate; it is never
   dropped silently.
   `core_gate` also judges the shared `protocol_conformance` job directly.
   That job runs `rco conform` (repo-context-optimizer >= 0.5.0) in every
   caller. A repo with no `conformance.toml` at its root skips it and stays
   green. With a manifest, it checks every protocol (`--tier release`) on a
   release fold into `main`, a merge queue or push on `main`, a `v*` tag,
   `workflow_dispatch` and `schedule`. On other events, including ordinary PRs
   into `release/*`, it runs `--tier pr --base <event base>` only when a
   `.pml` model, another declared model, one of its includes, or
   `conformance.toml` changed; otherwise the whole check is skipped.
   It installs `spin` and `gcc` only when a non-legacy protocol uses the
   `spin` backend and one of those inputs changed, or on dispatch, schedule,
   or when no comparison is available. Other folds and main events run the
   remaining static conformance checks without SPIN.
   The job is not added to the plan or to `CORE_JOBS`, so a repo
   that still runs its own `protocol_conformance` job keeps its plan,
   caller gate and drift check unchanged until the pin rollout removes
   that job. `tools/protocol_conform.py decide` makes the choice.
4. **Repo-specific jobs and `ci_gate`.** In the caller template, a custom
   job waits for `core` and runs when `pre_ci_ok` is `true` and the
   plan names it. The caller's `ci_gate` (`if: always()`) runs
   `tools/gate_plan.py judge --caller`: it is green only when the core
   succeeded, `core_ok` is `true`, and every custom job matches the plan.

The hygiene classifier is opt-in and **shadow-only**. Give
`tools/check_hygiene.py` `--shadow-log PATH` to write redacted candidate
records, optionally with `--shadow-model PATH` to score them. Shadow
logging is off by default, `ci-core.yml` does not enable it, and it never
changes hygiene findings or exit codes. Deterministic strict hygiene with
the shared allow-list remains the blocking check. Allow-list
entries in `tools/common_allow.txt` carry inline reason comments.

### Separate PR text workflow

Copy [`workflow-templates/pr_text.yml`](../workflow-templates/pr_text.yml)
to the repo's `.github/workflows/pr_text.yml`, at the same SHA as
`ci.yml`. It calls the shared `.github/workflows/pr_text.yml`.

`ci.yml` listens for pull requests that are `opened`, `synchronize` or
`reopened`, plus `merge_group`, pushes to `main` and manual dispatch.
Only `pr_text.yml` also listens for `edited`, and it has its own
concurrency group. Editing a PR title or body therefore never cancels or
reruns code CI. The required checks for a migrated repo are `ci_gate` and `pr_text / event`.
On `merge_group`, `ci_gate` checks the latest title and body again
before merging. A legacy `ci.yml` that still receives an `edited` event
plans the same jobs as any other run of that commit.

## One rule for every job: skip at the job, never at the workflow

A required check must always report. A workflow that does not start
leaves its required check missing, and a missing check blocks the merge
until someone reruns it. So every workflow starts on every pull request,
merge-queue entry and push to `main`, and each job decides for itself
with a job-level `if:`. A job that is skipped that way reports SKIPPED,
and GitHub counts SKIPPED as passing for a required check.

## Path map: file pattern to the check that verifies it

In `ci-core.yml`, the `select` job runs `tools/gate_plan.py select`,
`scope` and `plan`. It diffs the pull request (or queue entry, or push)
against its base and matches the changed paths to `ci/test-select.toml`.
It combines those flags with the event rules in `ci/gate.toml` and writes
one JSON `plan` list. Each later job runs when the plan names it. The
supported keys are listed at the top of `tools/gate_plan.py`; `[path_map]`,
`[code_buckets]` and `[job_inputs]` in `ci/test-select.toml` map files to
tests, define code changes and define each job's input files.

Some legacy callers and si4ai/.github itself still use the older
selector below, whose outputs are one `job=true|false` flag per job:

| repository | selector in the older caller | path file |
| :--- | :--- | :--- |
| the-mill | `ci/test_select.py` | `ci/test-select.toml` |
| repo-context-optimizer | `ci/test_select.py` | `ci/test-select.toml` |
| md2xarticle | `ci/test_select.py` | `ci/test-select.toml` |

The map is a list of `[[rule]]` tables. Each has `paths` (globs, where
`**` is zero or more directories) and `jobs`. A changed file selects the
union of the jobs of every rule it matches. A file that matches no rule
selects nothing and is never an error (docs, README, LICENSE). A job name
the selector does not know is an error, so a typo cannot silently turn a
check off. Shared example from rco:

| Changed path | Selects |
| :--- | :--- |
| `src/**/*.py`, `tests/**/*.py`, `tools/**/*.py`, `pyproject.toml` | `pytest` |
| `src/**`, `pyproject.toml`, `MANIFEST.in`, `LICENSE` | `package` (build the sdist and wheel, run the installed wheel) |
| `ci/test-select.toml`, `.github/workflows/ci.yml`, `.github/workflows/validator.yml` | `config_tamper` (the map and workflows are watched so a change cannot hide a skip) |
| `src/**`, `tools/**`, `ci/**`, `.github/**`, `tests/**` | `hidden_code_report` |
| `src/**` | `notice_report`, `diff_affected_report` |

A first push of a branch (an all-zero base) and `workflow_dispatch` select
every job. A selector that fails (bad map, git error) must fail closed:
the job that depends on it fails or runs, it does not skip.

Checks about the pull request itself, not the code, are not in the map and
always run: PR text (`pr_text`), hygiene, the role trailer on commits.
The map change that adds a file pattern goes in the same PR that adds the
file.

## Tests: run only what `rco tests` selects

When a change touches code, `tools/gate_plan.py select` asks `rco tests`
(rco 0.4.10) for the tests that cover it and runs those together with any
tests mapped by `[path_map]`. If `rco tests` returns zero tests or fails,
or no selector ran, the planner falls back to the full pytest suite.
Changed tests with no code change run those tests. Deleted test files are removed from the selected tests; if every selected test was deleted, the full suite runs. Non-code changes keep
`pytest_mode=none` unless they map to a test.

Before a heavy job starts, `reuse` looks for an earlier pass with the
same fingerprint through the GitHub API. A proven earlier pass skips that
job. See [reuse-pass.md](reuse-pass.md).

## Python versions and reuse policies

| Event or change | Linux Python versions when pytest is planned |
| :--- | :--- |
| Ordinary feature PR onto `release/*` | 3.10 only (`pytest`) |
| Change to `pyproject.toml`, packaging files, dependencies or lockfiles | 3.10, 3.11, 3.13 |
| Release fold into `main`, `merge_group` into `main`, push to `main` | 3.10, 3.11, 3.13 |
| Off-peak `schedule` and manual `workflow_dispatch` (`suite` `auto` or `all`) | 3.10, 3.11, 3.13 |

The dependency and lockfile list is `PYTHON_MATRIX_GLOBS` in
`tools/change_class.py`. A repo may override the extra matrix jobs with
`python_matrix` in `ci/gate.toml`. The caller template has no `schedule`
trigger; add one to the caller's `ci.yml` to run the full Linux matrix
off-peak. A fallback from zero selected tests uses the same Python
versions: 3.10 on an ordinary PR, the full matrix when a trigger above
applies.

- **Policy #2.** A post-merge `push` reuses passing jobs with the same
  fingerprint, including those from `merge_group`, when the newest
  conclusive run for that fingerprint passed. A push to `main` keeps full
  scope and only full passes satisfy it.
- **Policy #3.** A direct pull request into `main` from the same repo may
  reuse earlier passes. Pull requests from forks never reuse and run fresh.

## Windows: blocks merges when planned

Linux tests catch functionality. Windows catches only platform issues:
paths and drive letters, case-insensitive compares, CRLF line endings,
file locking on delete or rename, the default cp1252 encoding, and
process and shell quoting.

In `ci-core.yml`, `pytest_windows` runs when the plan names it, normally
through `into_main` (a pull request, merge-queue entry or push onto
`main`) or `into_release` (targeted `release/*` checks). The Linux
`select` job computes which Windows tests apply and passes those tests
to Windows. If no Windows test applies, `pytest_windows` is left out
of a non-full plan. Full scope runs the full suite. The default Windows
matrix is Python 3.10 and 3.13 (`python_versions`).

Each Windows leg checks its own reuse key first. A leg that runs fresh
records its reuse key only after its tests succeed. The job has no
`continue-on-error`, so a Windows failure fails `core_gate` and the
required `ci_gate`.

Do not skip Windows on `release/**` while that ruleset still requires the
Windows check names. Drop the names from the release ruleset first, or the
pull request waits for a check that never runs.

## The Validator pass runs only on merges into `main`

A Validator pass measures a whole release branch once, after Release has
opened the fold PR into `main` and every fold CI check is green
([release pipeline order](release-flow.md#release-pipeline-order)). It is not part of the card loop. The `validator` status is
required by the `main` ruleset only. The release ruleset does not require
it. Jobs that belong to the pass (rco's `readme_ledger` and full pytest
run) start only for a pull request from `release/**` into `main` or a
manual dispatch, never for a card pull request or a push to a release
branch. A repo whose Validator is another desk, such as md2xarticle, does
not need the si4ai Validator check on `main`.

## Pins

- Every `uses:` line is a full 40-hex commit sha with the release tag in a
  trailing comment. A tag is mutable; a sha is not. No
  `pull_request_target`, and no self-hosted runner on a public repo.
- Checkouts use `persist-credentials: false`.
- Shared workflows from this repo are called at a full sha, and the
  workflow checks its own script out at that same sha.
- Tool installs in the-mill are hash-pinned: a pinned pip wheel with its
  sha256, then a lock file in `tools/ci-lock/` installed with
  `--require-hashes`. Local `dist/` installs use `--no-deps
  --no-build-isolation` so they fetch nothing. Tag runs use no pip cache.
- Dependabot raises the action pins. Prefer to land those bumps through
  the release-branch fold.

## Rulesets

Every repo with release branches has a `release` ruleset on
`refs/heads/release/**`, and a `main` ruleset on the default branch.

| Rule | `main` | `release/**` |
| :--- | :--- | :--- |
| Pull request required (no direct push) | yes | yes |
| No force-push (`non_fast_forward`) | yes | yes |
| No deletion | yes | yes |
| Required checks | the repo's list, including `validator` | `ci_gate` only before migration; `ci_gate` and `pr_text / event` with the thin caller |

The `release/**` ruleset keeps a bypass for the repository admin role. It
is for repair, not for routine merges.

When a repo adopts the thin caller, Release updates its branch rulesets
in lockstep: `ci_gate` replaces any old individual job names, and
`pr_text / event` becomes a required check. For repos not yet migrated,
this ruleset change is **planned** and happens with that repo's rollout.
macOS checks stay outside required checks.

Required checks must be ones that always report. `ci_gate` is the check
that always runs: it is published at the end of the workflows on the sha
and counts a job that is SKIPPED as passing and a job that is failed or
cancelled as red.

**Arm auto-merge only after reading the target branch's ruleset and
confirming it requires `ci_gate` (or the always-running checks).** Without
a required check, auto-merge merges at once. Arm with
`gh pr merge N --auto` and no method flag, so the ruleset picks the merge
method. If a PR depends on another PR's merge order, keep it a draft.

### One merge-queue ruleset per release branch

The queue rule is a separate ruleset named `merge queue release/X.Y.Z`
whose only target is `refs/heads/release/X.Y.Z` and which has no bypass.
Push the branch first, then create the ruleset. A queue ruleset that is
active before the branch exists blocks the first push. To reuse a name,
disable the ruleset, push, then enable it again.

Settings, the same on every queue ruleset: merge method MERGE, grouping
`ALLGREEN`, `max_entries_to_merge` 4, `min_entries_to_merge` 1,
`min_entries_to_merge_wait_minutes` 1, `max_entries_to_build` 2,
`check_response_timeout_minutes` 60. Save the ruleset's JSON before any
change, and keep red merges blocked while you edit.

### Queue batching

GitHub batches only entries that sit next to each other and fails the
whole batch when one is red. `ci/queue_batch.py` (rco, card 1477) decides
who sits next to whom. It reads the armed, non-draft pull requests into
one branch and asks `rco merge-check --order` which touch the same code. It
keeps a group that does not overlap itself or what is already queued, and
holds the rest by turning auto-merge off and adding the `queue-hold`
label. A later run arms a held PR once nothing ahead of it overlaps. If
rco gives no answer for a pair, the pair counts as overlapping. Default
is a dry run. It never merges or force-pushes.

## Runners

GitHub-hosted runners are shared across the org (20 jobs at once on the
free plan). Keep at most 7 hand reruns in flight per repo, unless the
human grants the whole pool for a while. Never hold a runner while waiting
on another job.

## A rate limit fails red, with the reset time

If the GitHub API answers 429, or a 403 that says it is a rate limit (it
carries `x-ratelimit-remaining: 0`, a `Retry-After`, or says so in the
body), the gate fails at once. The message says it is a rate limit and
gives the reset time. It does not wait the limit out and does not retry.
A 403 for a missing permission is not a rate limit and is reported as
that.

## The CI gate

`ci-core.yml` ends with `core_gate`, and the thin caller ends with one
`ci_gate` job (`if: always()`, 5-minute timeout). Neither polls or holds
a runner while waiting for other jobs. si4ai/.github itself runs its own
`.github/workflows/ci.yml` with one `ci_gate` job that needs every other
job. Some unmigrated repos still use an older `ci_gate_signal` job or
`ci_gate.py --wait`; those remain only until that repo migrates.

## Repo-specific suites and common checks

Every migrated repo inherits the common checks from
`.github/workflows/ci-core.yml` through its thin caller
(`select`, `reuse`, `pytest`, `pytest_py311`, `pytest_py313`,
`pytest_windows`, split `codeql_python` and `codeql_actions`, `pack`,
`hygiene`, `hidden_code`, `actionlint`, `validator`, and `core_gate`).

Repos with their own custom suites (such as `the-mill` MySQL `sql_book` or
SPIN `protocol_conformance`, `repo-context-optimizer` `readme_ledger` and
`config_tamper`, or `md2xarticle` `offline`) plug them into the same
planner and gate in three places:

1. `ci/gate.toml`: register the job under `flagged` (or `[fold]`).
2. `ci/test-select.toml`: declare the job's trigger globs (`[[rule]]`) and
   input-hash globs (`[job_inputs]`), plus any `[path_map]` overrides
   (for example mapping `.github/workflows/release.yml` to its workflow unit
   test so a change to only that file runs only that test).
3. `.github/workflows/ci.yml`: add the job with `needs: core`, guarded by
   `needs.core.outputs.pre_ci_ok == 'true'` and
   `contains(fromJSON(needs.core.outputs.plan || '[]'), '<job>')`, and list
   it in `ci_gate.needs`.

## Drift checks, triage and repeatable verification

### Deterministic drift check

`si4ai ci check-drift` (`tools/check_drift.py`) compares a repo's
`.github/workflows/ci.yml` with the shared contract. It uses no
classifier. It reports drift when:

- `ci.yml` does not call `ci-core.yml` exactly once at a full commit SHA,
  or the si4ai/.github pins across workflows differ;
- `ci.yml` duplicates a common job, defines a local `package` job, or
  defines a blocking macOS job;
- `ci.yml` listens for `edited` while `pr_text.yml` exists;
- `ci/gate.toml` is missing, or names a core job that `ci-core.yml` does
  not implement;
- custom jobs in `ci.yml` and `ci/gate.toml` differ, or `ci_gate` is
  missing or does not need `core` and every custom job.

`ci-core.yml` runs this check in `select` by default (`check_drift`;
only this repo's live fixture turns it off). `si4ai ship preflight`
also runs it on a repo that has `.github/workflows/ci.yml`, and fails
closed on any drift. There is no bypass flag. The compact preflight line
prints `drift=...`. A repo on an older caller must migrate before shipping with
the updated CLI.

### Diagnose failures

`si4ai ci triage <run-id>` or `si4ai ci triage --pr N --repo OWNER/REPO`
is a read-only summary of failed CI jobs. Add `--job` for one job, or
`--json` for machine-readable output.

### Permanent live fixtures

si4ai/.github keeps a permanent live runner fixture, `core_fixture`, in
its own `.github/workflows/ci.yml`. It calls this repo's own
`ci-core.yml` on every pull request, merge-queue entry and push to
`main`, using `ci/core-fixture-gate.toml`:

- Linux runs `tests/test_ci_core_fixture.py` on Python 3.10.
- Windows runs the same tests on Python 3.10 for pull requests,
  merge-queue entries and pushes into `main`.
- The `pack` fixture builds `tests/fixtures/pack_repo` in a fresh
  temporary git repo and runs strict `tools/check_pack.py`.

The fixture and the unit tests make CI changes verify themselves before a
new pin rolls out.

### Canary

`si4ai ci canary` (`tools/ci_canary.py`) repeats up to five checks on a
product repo: drift is clean, a failed pre-CI run skipped heavy jobs,
editing PR text ran `pr_text` without cancelling `ci.yml`, a docs-only
PR skipped heavy jobs while `ci_gate` passed, and a post-merge push to
`main` reused `merge_group` with no test reruns. Pass the runs with
`--pre-ci-run`, `--edit-pr`, `--docs-run`, `--merge-sha`, plus `--repo`
and `--root`. When the merged commit has no `merge_group` run, the push
check reports `N/A (no merge queue)`.

## OS tests, runner deferral, and manual runs

`ci-core.yml` runs Windows itself. The separate shared
`.github/workflows/pytest_os.yml` covers `pytest_windows`
(`windows-latest`), `pytest_macos` (`macos-latest`), and
`pytest_linux_arm64` (`ubuntu-24.04-arm`), using `rco tests --os`
(rco 0.4.10). Legacy callers use it directly; migrated repos can use it
from a separate scheduled or manual workflow
(`workflow-templates/pytest-os.yml`).

- Every current and future product repo must copy three templates at the
  same pin: `workflow-templates/ci.yml`, `workflow-templates/pr_text.yml`
  and `workflow-templates/pytest-os.yml` into `.github/workflows/`.
  `tools/check_drift.py` fails when any part of this stack is missing or
  misconfigured.
- The separate `.github/workflows/pytest-os.yml` sets
  `daily_os_check: true`. Each daily off-peak schedule then runs both
  macOS and Linux ARM64, as well as Windows unless the caller disables it.
  Manual dispatch runs all three by default or a selected target. It is
  outside `ci_gate` and never blocks a merge, fold or release.
  When migrating an existing repo, replace its legacy `macos-check.yml`
  with this template and remove the old file to avoid duplicate runs.
  `check_drift.py` also accepts the same unified caller saved under the
  existing `macos-check.yml` filename, provided it runs both macOS and
  Linux ARM64 without a legacy pre-check.
- In `pytest_os.yml`, if a runner cannot be acquired before the job starts
  and `defer_unavailable: true` is set, `os_gate` logs a notice and
  defers that OS check to the off-peak schedule. A real test failure fails
  `os_gate` red. If downloading the per-leg status artifacts fails, or a
  required leg record is missing, `os_gate` also fails red.
- Every passing OS job in `pytest_os.yml`, including manual
  `workflow_dispatch` and off-peak `schedule` runs, records a v2
  `reuse-key` fingerprint for follow-up runs.
- The thin caller accepts `workflow_dispatch` inputs `suite` (`auto`,
  `all`, or a job name) and `os_scope` (`selected` or `full`). A separate
  `pytest-os.yml` accepts `os`, `scope`, `python_versions` and
  `defer_unavailable`.

## What each repo runs

| Repo | Shared `ci-core.yml` rollout | Repo-specific suites | Validator pass |
| :--- | :--- | :--- | :--- |
| `agent-efficiency-dashboard` | Shared stack on `main`: thin `ci.yml`, separate `pr_text.yml` and daily `pytest-os.yml`. No merge queue. | CLI smoke checks | none required by a ruleset |
| `the-mill` | Shared stack on `release/0.9.7`; `main` keeps the older caller until that fold | `pytest_sql` / `sql_book`, `protocol_select` (SPIN), `mill_cli_smoke` | `validator` and `validator_pass` |
| `repo-context-optimizer` | Shared stack on `main` | `readme_ledger`, `config_tamper`, `protocol_select` | Validator Pass required by Release to merge the fold PR, after fold CI is green |
| `hybrid-classifier` | Shared stack on `main` | `protocol_conformance` | Validator Pass required by Release to merge the fold PR, after fold CI is green |
| `md2xarticle` | Shared stack on `release/0.2.1`; `main` keeps the older caller until that fold | `offline` | Validator pass by the `grok-bot` desk |
| `si4ai/.github` | Own `ci.yml`; calls its local `ci-core.yml` as the live `core_fixture` | workflow and policy fixture suite | none (merges on green CI) |

Each repo's own workflow files carry its current pin. Release and Auditor
give input for the parts they own; Validator gives the final pass.

## Change classes and filter tradeoffs

`tools/gate_plan.py select` narrows a change only when it is proven narrow
(`tools/change_class.py`). Selection is recall-biased: a wrong skip can merge
a regression, while a wrong run only costs runner time. Unknown application
code, a selector that did not run, an rco error, an unknown rco select mode,
and shared pins that cannot be compared all keep the broader plan.

- Pin-only: every changed line moves a `si4ai/.github` commit SHA in
  `.github/workflows/**` or `.github/si4ai-pin`. The shared commits are
  compared in the `.si4ai-github` checkout. A publish/release-only shared
  change plans workflow lint and the pin check; a change to only
  `tools/run_os_pytest.py` plans a pytest collection smoke run; anything else
- Docs-only: `docs/**` and Markdown outside `tests/`, excluding packaged root
  files such as `README.md` and `LICENSE`, plan doc and hygiene checks only.
  Tests a repo maps to a doc in `[path_map]` still run. `verify/spin/**`,
  protocol docs (`docs/protocol*`), and wake and hold code are never
  docs-only.
- Spin-only: `verify/spin/**` plans the spin/protocol jobs and their mapped
  tests, not CodeQL or packaging.
- Zero selected tests: when a code bucket is touched and `rco tests` returns
  zero tests, `gate_plan.py` falls back to full `pytest` (Python 3.10 on
  ordinary PRs, full 3.10/3.11/3.13 matrix when full-matrix policy applies).
  Non-code changes (docs-only or pin-only) keep `pytest_mode=none`.
- Policy #1 red-`main` ownership: if a Python 3.11 or 3.13-only break surfaces
  on `main` after passing single-version 3.10 PR CI, **Builder** owns fixing
  the red `main` branch promptly.
- Hygiene shadow scorer: the personal-name hygiene classifier is opt-in
  (`--shadow-log` / `--shadow-model`) and runs in **shadow-only** mode
  (advisory logging, never gating) until parity is proven on `the-mill` pack
  data.

`tools/check_pins.py` is a blocking check, so it is precision-biased: it fails
only when a `si4ai/.github` reference is not one shared full commit SHA.

OS test applicability (`rco tests --os windows`) is computed once in the
Linux `select` job. When no Windows tests apply, `pytest_windows` is left out
of the plan. When the outer selection succeeded, `pytest_os.yml` skips its own
select runner and uses the passed result (`preselected`).

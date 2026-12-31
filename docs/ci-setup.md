# CI setup

How CI is wired in the si4ai repos. This page describes what the-mill and
repo-context-optimizer (rco) run today. It does not repeat the release
flow: see [release-flow.md](release-flow.md) for how work reaches `main`,
and [validator-pass.md](validator-pass.md) for the Validator status check.

Last read against the workflows of the-mill (`release/0.8.20`, the branch
that folds into `main` next) and rco (`release/0.2.3`) on 2026-12-04.

## One rule for every job: skip at the job, never at the workflow

A required check must always report. A workflow that does not start
leaves its required check missing, and a missing check blocks the merge
until someone reruns it. So every workflow starts on every pull request,
merge-queue entry and push to `main`, and each job decides for itself
with a job-level `if:`. A job that is skipped that way reports SKIPPED,
and GitHub counts SKIPPED as passing for a required check.

## Path map: file pattern to the check that verifies it

A `select` job runs first. It diffs the pull request (or queue entry, or
push) against its base, matches the changed paths to a map file, and
writes one `job=true|false` output per path-selected job. Each later job
has `needs: select` and `if: needs.select.outputs.<job> == 'true'`.

| Repo | Selector | Map |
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

The pytest job does not run the whole suite. It runs
`ci/run_selected_tests.py`, which asks `rco tests` for the tests that
cover the changed code and runs those, and nothing when none apply. rco
also records the tree that passed (an artifact named `rco-passed-<digest>`),
and the job looks for that record first: a tree that already passed on its
pull request is not run again on the queue entry or the push to `main`.
Tests run once per change.

The full suite runs in three places only: the Windows job on a merge into
`main`, the fold of a release branch into `main`, and a manual dispatch.

Selection by the changed language (a one-language change runs no other
language's tests) is being built.

## Windows: on merges into `main` only, and it blocks there

Linux tests catch functionality. Windows catches only platform issues:
paths and drive letters, case-insensitive compares, CRLF line endings,
file locking on delete or rename, the default cp1252 encoding, and
process and shell quoting.

The Windows job runs the full suite, not a selected subset, when the
gate plan names it (`into_main` in `ci/gate.toml`): a pull request whose
base is `main`, a merge-queue entry whose base is `refs/heads/main`, or
the push to `main` after the merge. The job reads the plan from `select`
rather than deciding for itself, so it runs exactly when `ci_gate`
expects it. Card pull requests and queue runs into `release/**`, and
pushes to other branches, skip it at the job level. It has no
`continue-on-error`. The required check that blocks the merge is the one
that covers it: `ci_gate` where a gate is the required check (the-mill,
rco), or the Windows check name itself in the `main` ruleset.

Do not skip Windows on `release/**` while that ruleset still requires the
Windows check names. Drop the names from the release ruleset first, or the
pull request waits for a check that never runs.

Where each repo stands is in the last table on this page.

## The Validator pass runs only on merges into `main`

A Validator pass measures a whole release branch once, at the fold into
`main`. It is not part of the card loop. The `validator` status is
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
| Required checks | the repo's list, including `validator` | `ci_gate` only (the-mill, rco) |

The `release/**` ruleset keeps a bypass for the repository admin role. It
is for repair, not for routine merges.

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

## The gate design is under trial

Today each of the-mill and rco ends a workflow with a one-shot signal job
(`ci_gate_signal`, `if: always()`, 5-minute timeout) that reads the jobs
API once and publishes the required `ci_gate` check. It exits at once if
other workflows on the sha are still running. This is the version in
use. It has had edge-case bugs: results mixed across waves of the same
sha, a main-only job that had not run counted as red, and a last-signal
race from lag in the jobs API.

A single workflow with one `ci_gate` job that has `needs:` on every other
job is under trial on rco. Until the trial result is in, the gate code
is not copied to other repos and this page does not describe the gate
steps. md2xarticle still runs its older gate that waits for the jobs
(`ci_gate.py --wait`).

## Repo-specific suites and common checks

Every repo inherits the common checks from `workflow-templates/ci.yml`
(`select`, `reuse`, `pytest`, `pytest_windows`, split `codeql_python` and
`codeql_actions`, `pack`, `hygiene`, `hidden_code`,
`actionlint`, `validator`, and `ci_gate`).

Repos with their own custom suites (such as `the-mill` MySQL `sql_book` or
SPIN `protocol_conformance`, `repo-context-optimizer` `readme_ledger` and
`config_tamper`, or `md2xarticle` `offline`) plug them into the same
planner and reuse gate in three places:

1. `ci/gate.toml`: register the job under `flagged` (or `[fold]`).
2. `ci/test-select.toml`: declare the job's trigger globs (`[[rule]]`) and
   input-hash globs (`[job_inputs]`), plus any `[path_map]` overrides
   (for example mapping `.github/workflows/release.yml` to its workflow unit
   test so a change to only that file runs only that test).
3. `.github/workflows/ci.yml`: add the job guarded by
   `contains(fromJSON(needs.select.outputs.plan || '[]'), '<job>')` and list
   it in `ci_gate.needs`.

PR title and body edits (`pull_request` action `edited`) run only the
separate `pr_text` workflow from `workflow-templates/pr_text.yml`.
They do not cancel or restart code CI. On `merge_group`, `ci_gate`
checks the latest title and body before merging.
Zero-test safety ensures that if a code bucket is touched and no code-test
selector ran, or the selector returns zero tests or errors, `gate_plan.py`
falls back to full `pytest` rather than passing on zero tests or on only the
tests mapped by `[path_map]` for other changed files.

## OS tests, runner deferral, and manual runs

The shared `.github/workflows/pytest_os.yml` covers all three OS runners:
`pytest_windows` (`windows-latest`), `pytest_macos` (`macos-latest`), and
`pytest_linux_arm64` (`ubuntu-24.04-arm`), using `rco tests --os` (pinned
to `0.4.10`).

- Targeted `pytest_windows` runs on `release/*` PRs (`into_release`) as
  well as folds into `main` (`into_main`).
- Every OS runner job tries to run on the PR or fold first. If a runner
  cannot be acquired before the job starts (queue stall or runner
  unavailable) and `defer_unavailable: true` is set, `os_gate` logs a
  notice and defers that OS check to the off-peak nightly schedule instead
  of blocking merges. A real test failure on a runner that did start always
  fails `os_gate` red.
- Every passing OS job, including manual `workflow_dispatch` and off-peak
  `schedule` runs, records a v2 `reuse-key` fingerprint so follow-up PR,
  `merge_group`, fold, and push runs skip it automatically.
- Any test suite, and especially Windows, macOS, or Linux ARM64 OS suites,
  can be run manually via `workflow_dispatch` on `ci.yml` (`suite`,
  `os_scope`, `python_versions`) or `pytest-os.yml` (`os`, `scope`,
  `python_versions`, `defer_unavailable`).

## What each repo runs

| Repo | Path-selected jobs | `rco tests` | OS tests | Repo-specific suites | Validator pass |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `the-mill` | yes | selector picks suites | `pytest_windows` + off-peak `macos-check` | `pytest_sql` / `sql_book`, `protocol_select` (SPIN), `mill_cli_smoke` | `validator` status, `main` ruleset |
| `repo-context-optimizer` | yes | yes | `pytest_os` (Windows + off-peak `macos-check`) | `readme_ledger`, `config_tamper`, `protocol_select` | `validator` status, `main` ruleset |
| `hybrid-classifier` | migrating to template | yes | `pytest_os` + off-peak `macos-check` | classifier accuracy and protocol checks | `validator` status |
| `agent-efficiency-dashboard` | migrating to template | yes | `pytest_os` + off-peak `macos-check` | CLI smoke checks | none (no ruleset yet) |
| `md2xarticle` | yes | yes | `pytest_windows`, `package_windows`, off-peak macOS | `offline` | `validator_pass` |
| `si4ai/.github` | yes | no | `fixtures_windows` | workflow and policy fixture suite | none (merges on green CI) |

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
  keeps the path-selected plan.
- Docs-only: `docs/**` and Markdown outside `tests/`, excluding packaged root
  files such as `README.md` and `LICENSE`, plan doc and hygiene checks only.
  Tests a repo maps to a doc in `[path_map]` still run.
- Spin-only: `verify/spin/**` plans the spin/protocol jobs and their mapped
  tests, not CodeQL or packaging.
- Zero selected tests: when a code bucket is touched and `rco tests` returns
  zero tests, `gate_plan.py` falls back to full `pytest` (Python 3.10 on
  ordinary PRs, full 3.10/3.11/3.13 matrix when `python_matrix_full=true`).
  Non-code changes (docs-only, pin-only, or OS-no-tests) keep `pytest_mode=none`.
- Policy #1 red-`main` ownership: if a Python 3.11 or 3.13-only break surfaces
  on `main` after passing single-version 3.10 PR CI, **Builder** owns fixing
  the red `main` branch promptly.
- Hygiene shadow scorer: the personal-name hygiene classifier runs in
  **shadow-only** mode (advisory logging, never gating) until parity is proven
  on `the-mill` pack data.

`tools/check_pins.py` is a blocking check, so it is precision-biased: it fails
only when a `si4ai/.github` reference is not one shared full commit SHA.

OS test applicability (`rco tests --os windows`) is computed once in the
Linux `select` job. When no Windows tests apply, `pytest_windows` is left out
of the plan. When the outer selection succeeded, `pytest_os.yml` skips its own
select runner and uses the passed result (`preselected`).

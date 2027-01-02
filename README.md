# si4ai/.github

Shared checks, the org-default PR template, and the guide for a new public
si4ai repo. Repos call these workflows; they do not copy them.

Bugs and requests: https://github.com/si4ai/.github/issues

## What is here

| Path | What it is |
| --- | --- |
| `.github/workflows/pr_text.yml` | Reusable PR and issue text scan (title, body, comments on post and edit; daily sweep). Fails on a hit. |
| `.github/workflows/hygiene.yml` | Reusable hygiene report on the commit range and, unless `scan_pr_text: false`, the PR title and body. Report only unless `strict: true`. |
| `.github/workflows/validator_carry.yml` | Reusable check `validator_carry`: carries the Validator App's Pass to a commit with the same tree on the same pull request. See `docs/validator-carry.md`. |
| `.github/workflows/release_pass_gate.yml` | Reusable gate before the PyPI publish: fails unless a Validator Pass covers the tagged commit, on that sha or on an ancestor with only changelog files and release version swaps changed. See `docs/release-pass-gate.md`. |
| `.github/workflows/release_queue.yml` | Reusable per-release merge-queue ruleset: creates `merge queue release/X` when a release branch is created, deletes it after the release folds into main. Needs a GitHub App token (see `docs/release-queue.md`). |
| `.github/workflows/rulesets_sync.yml`, `tools/rulesets/` | Shared repo rulesets: release, main and tag templates plus one override file per repo, applied by `tools/rulesets_sync.py` (dry run by default, never deletes). Needs the same GitHub App token as `release_queue.yml`. See `docs/rulesets-sync.md`. |
| `.github/pull_request_template.md` | Org-default PR template (brief, claims, evidence, done check, risks, changelog). GitHub uses it for any repo that has no template of its own. |
| `.github/actions/reuse-pass`, `.github/actions/reuse-key` | Composite actions: skip a test job only when an identical run already passed (`tools/reuse_pass.py`). See `docs/reuse-pass.md`. |
| `tools/` | The scripts the workflows run, including `tools/changelog_generate.py` (`si4ai changelog`) for shared `CHANGELOG.md` generation with per-release `rco` security scan and `hc` classifier artifact provenance. |
| `tests/` | Fixture tests for those scripts; `ci.yml` runs them. |
| `docs/release-flow.md` | How work reaches main: a release branch per release, CI as the gate on each merge onto it, one validator Pass on the whole branch after the fold PR's CI is green. |
| `docs/ci-setup.md` | How CI is wired: the path map and job-level skips, selected tests, Windows on merges into main, pins, rulesets and the merge queue, and the gate under trial. |
| `docs/release-queue.md` | The per-release merge queue ruleset, its app token, how a repo adopts it, and the capped auto-re-arm after a merge-queue eviction. |
| `docs/processes/` | team habits: the mill card lifecycle and the front-half intake process (`intake.md`). |

`tools/check_pr_text.py` and `tools/check_validator_pass.py` live only
here: the-mill calls these workflows and runs its tests against this
copy at the pin (the-mill card 1336, PR #535 onto `release/0.8.19`). The other scripts are still copies.
Fix one of those upstream first, then copy it here.

`tools/docs_only.py` matches the-mill `release/0.8.19` (`5112bf7c`).

`tools/gate_plan.py` is the single-workflow gate (repo-context-optimizer
card 1485): `plan` in a caller's select job, `judge` in its `ci_gate` job.
It lives only here. A caller checks this repo out at its pin and keeps
only its job lists in `ci/gate.toml`; the key list is in the script's
docstring; `into_main` lists jobs planned only for a pull request,
merge group or push onto main. `judge` counts a job reuse-pass skipped as
passed only when it proves the skip again (`docs/reuse-pass.md`).
`tools/queue_batch.py` (card 1477) chooses which armed pull
requests enter a merge queue together; run it from a clone of the caller.
Both are moved from repo-context-optimizer, with the-mill's identical
`queue_batch.py`; their tests are in `tests/`.

## Range scripts through one action

`actions/range-scan` is a composite action that runs a script from this
repo's `tools/` over the commit range of the event (pull request: merge
base to head; merge queue: base to head; push: before to sha). The caller's
job keeps its own id, so a required check name does not change; the caller
checks its repo out with `fetch-depth: 0` first:

```yaml
      - uses: si4ai/.github/actions/range-scan@<40-hex sha>
        with:
          script: check_role_trailer.py
          # args: --strict   # fail on a finding; default is report only
```

`tools/check_role_trailer.py` (moved from repo-context-optimizer) reports
commits with no known `Role:` trailer; the roles come from `roles` in the
caller's `ci/hygiene.toml`. A bot-authored commit may omit the trailer.

## Git hooks from one copy

`templates/githooks/hook` is the one pre-commit and commit-msg shim. A
repo copies it unchanged to `.githooks/pre-commit` and
`.githooks/commit-msg` and sets `git config core.hooksPath .githooks` once.
It reads the sha from the repo's own `uses: si4ai/.github/...@<sha>` lines
(they must agree), fetches this repo at that sha into
`.git/si4ai-shared/<sha>` the first time, and runs `tools/hook.py`. The
cache is inside `.git`, so nothing is tracked or ignored. Offline with no
cache it fails closed; `git commit --no-verify` is the bypass and CI still
runs every rule. A pin bump needs no hook change.

Which scanner a repo's hook runs is one line in its `ci/hygiene.toml`:
`hook_scanner = "hygiene"` (default; `check_hygiene.py --staged --strict`)
or `"pack"` (`precommit_hygiene.py`, the check_pack rules, with a
commit-msg scan). `SI4AI_CHECK_ROOT` names the repo for check_pack and
precommit_hygiene when they run from a cache and not from a `tools/`
folder inside the repo; the hook sets it.
`tools/check_pack.py` is that copy plus `command`, `json`,
`newtonsoft`, the rco product, language, and role desk words, and every rco language name (shipped and upcoming)
(the human's call: product and command names pass mid-line), until the
same words land upstream. `swift` is an asset suffix, so a SwiftPM
manifest name is not an email. It also has the-mill `release/0.8.20`
drift: the `8.4.13.1` product-version address and the `dependabot`,
`america` and `angeles` desk words.

The allow lists are data, not code: `tools/common_allow.txt` is the
shared list for check_pack (and so pr_text), read through
`tools/common_allow.py`. Its `[anywhere]` section (the old
`DESK_WORD_ALLOWLIST`) passes mid-line in pack and PR text;
`[line_start]` (the old `tools/hygiene_words.txt`) passes only at a line
or sentence start, a heading or a title; `[address]` holds exact product
versions shaped like an IP. File scans (`check_hygiene`) read only entries marked `# check_hygiene`
from this list, plus each repo's own word file (`words_file` in
`ci/hygiene.toml`, plus `words`). Add a word to the common list only
when more than one repo needs it in pack or PR text.

| File | Copied from | sha256 |
| --- | --- | --- |
| `tools/check_pr_text.py` | lives here; moved from the-mill (card 1336) | `78105dd3...` |
| `tools/check_validator_pass.py` | lives here; moved from the-mill (card 1336) | `3e5bb9aa...` |
| `tools/check_pack.py` | the-mill `5112bf7c`, plus `command`, `json`, `newtonsoft`, rco desk words, and rco language names; `swift` asset suffix; the-mill `release/0.8.20` address allow; word lists moved to `tools/common_allow.txt` | see git |
| `tools/docs_only.py` | the-mill `5112bf7c` | `e6863fc3...` |
| `tools/common_allow.txt` | lives here: the-mill `5112bf7c` desk words and `tools/hygiene_words.txt`, plus rco desk words, rco language names and the-mill `release/0.8.20` words | see git |
| `tools/check_hygiene.py` | repo-context-optimizer `4570220d`, plus `swift` asset suffix | `546a1468...` |

## Turn on the shared checks in a new public repo

Pin `uses:` to a full commit sha of this repo's main, never a branch or
tag. Each workflow checks out this repo at that same sha
(`job.workflow_sha`), so the pin covers the scripts too. Dependabot's
`github-actions` updates bump the pin like any other action.

`.github/workflows/pr_text.yml` in the caller:

```yaml
name: pr_text
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
  issues:
    types: [opened, edited]
  issue_comment:
    types: [created, edited]
  schedule:
    - cron: "17 6 * * *"
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: pr-text-${{ github.event_name }}-${{ github.event.pull_request.number || github.event.issue.number || github.run_id }}
  cancel-in-progress: true
jobs:
  pr_text:
    permissions:
      contents: read
      issues: read
      pull-requests: read
    uses: si4ai/.github/.github/workflows/pr_text.yml@<40-hex sha>
```

A job in the caller's `ci.yml`, with the caller's own pull_request, push
and merge_group triggers:

```yaml
  hygiene_report:
    permissions:
      contents: read
    uses: si4ai/.github/.github/workflows/hygiene.yml@<40-hex sha>
    # with:
    #   strict: true   # fail on any finding; default false is report only
```

For a caller based on `workflow-templates/ci.yml`, copy
`workflow-templates/pr_text.yml` and `workflow-templates/pytest-os.yml`
in the same change, using the same pin. Every existing and future product
repo needs all three workflows; the daily off-peak workflow runs macOS and
Linux ARM64 outside `ci_gate`, and `tools/check_drift.py` enforces the full stack. That CI template runs
`gate_plan.py plan --separate-pr-text` and passes `scan_pr_text: false` to
hygiene; the separate workflow passes `hygiene_mode: strict` to pr_text,
which reports one result using both rule sets. Its merge-queue
`ci_gate` checks the latest PR text and fails closed on API errors.
Add `pr_text / event` to the required checks after installing that workflow
to block a PR with failing text before it enters the merge queue. Existing
callers keep their previous behavior until they migrate.

What each check reads from the caller:

- pr_text: the shared `tools/common_allow.txt`, the caller's word file,
  plus every lower-case word in the caller's tree, as in the-mill.
- hygiene: the caller's optional `ci/hygiene.toml` (roles, words_file,
  words) and that words file, plus the technical entries marked
  `# check_hygiene` in the shared `tools/common_allow.txt`. Optional keys `exclude`,
  `marks_allowed`, `deny_list`, `selftest_fixture` and `addresses` support a
  whole-tree scan (`--tree`), typographic marks under a prefix, an
  optional deny-list file, exact product-version or test addresses, and `--selftest` against a planted fixture
  that lives in the caller (default `tools/testdata/hygiene_plant.txt`).
  With `--tree --base`, commit messages in the range are scanned too,
  matching md2xarticle's current job. This repo's own hygiene job stays
  a range report; no required check changes.

A Title-case word that the caller never uses in lower case reads as a
name. Keep a words file in the repo (the path is `words_file` in
`ci/hygiene.toml`, often `ci/hygiene_words.txt`; start from
repo-context-optimizer's list) and make sure it lists the template
headings: brief, claims, evidence, done, check, risks, changelog.

## Required checks and the merge queue

Set these with a branch ruleset on main (repo-context-optimizer's is the
model):

- Block deletion and force pushes; require a pull request (0 approvals,
  dismiss stale approvals); allowed merge methods merge and squash.
- Required status checks, strict (branch up to date): the repo's own test
  jobs (for example `pytest`, `spin`) and `hidden_code_report`.
- Merge queue: merge method MERGE (merge commits are the default),
  grouping ALLGREEN, build up to 5, merge 1 to 5, no wait, 60 minute
  check timeout.
- Do not make the legacy `pr_text` workflow required: it does not run in the
  merge queue. The separate workflow from `workflow-templates/pr_text.yml`
  does run there, and its check is `pr_text / event`.
  `hygiene_report` is required only if the caller sets `strict: true`.

The validator measures each PR and merges through the queue. Builder
never merges to main.

## Releases

Each repo keeps its own release flow for now:

- the-mill: `docs/dev/RELEASE-FLOW.md`.
- repo-context-optimizer: `release.yml`, a `v*` tag on main publishes to
  PyPI through trusted publishing.

The Python build, tag and PyPI release moves here only when a third repo
needs it. Non-Python repos will not call it.

## Classifiers

`hygiene_personal_names` (v0001) is a **shadow-only, opt-in** classifier for
mid-line title-case name tokens. It runs only inside a local
`tools/check_hygiene.py` invocation when shadow logging is enabled, using the
standard library in `tools/hygiene_shadow.py`. CI workflows, git hooks and
default local runs do not enable it. This repository uses no classifier live.
The classifier test fixture under `tests/fixtures/hygiene_shadow/` exists only
for parity tests.

```sh
python3 tools/check_hygiene.py --root . --tree --shadow-log ../hygiene-shadow.jsonl
python3 tools/check_hygiene.py --root . --tree --shadow-log ../hygiene-shadow.jsonl --shadow-model ../hygiene_personal_names/v0001
```

- `--shadow-log PATH` or `HYGIENE_SHADOW_LOG`: append redacted JSONL records.
  Off by default. A command-line flag overrides its environment variable.
- `--shadow-model PATH` or `HYGIENE_SHADOW_MODEL`: optional artifact directory
  containing `manifest.json`, `head.json`, `calibrator.json` and `profiles.json`.
  Without a model, records are still written and the classifier fields are null.
  The scorer supports the 23 signals of cycle 1 and the 28 signals of cycle 4.
- `--shadow-cycle-id ID` or `HYGIENE_SHADOW_CYCLE_ID`: optional value for the
  `cycle_id` field, which is separate from `hc_artifact_version`. Otherwise
  `cycle_id` comes from the model metadata or its declared signals, such as
  `cycle_1` or `cycle_4`, and is empty when unknown or unscored.

Records are local and must not be committed or uploaded. Use a path outside the
repository, under its `.git` directory, or in an ignored file. A scanned file,
commit message or pull-request field that trips a hard rule (secrets, emails,
home paths, addresses or the deny list) produces no shadow records. Shadow
errors never change hygiene findings or the exit code. The static allow list
and the static heuristic remain the active check across all history.

The precision profile is precision-biased: it flags technical words less often,
at the cost of missing some personal names. On its first locked test it raised
precision from 0.389 to 0.760 while recall dropped from 1.000 to 0.911. Those
positive examples were synthetic, so shadow data is collected before any
decision to replace the static heuristic.

## Shared checks, one page each

Each has its own page under `docs/`:

- `docs/hidden-code.md`: the hidden-code report with the action-pin check.
- `docs/validator-pass.md`: the validator gate for the merge queue.
- `docs/codeql.md`: CodeQL code scanning.
- `docs/dependabot.md`: the Dependabot template and how a repo adopts it.
- `docs/release-queue.md`: the per-release merge queue ruleset, its app token, and how a repo adopts it.
- `docs/github-helpers.md`: compact GitHub helpers `si4ai ci wait`, `si4ai pr status`, and `si4ai ci bump-pin`.

Test suites, readme ledger and claims, RCO pack checks and the-mill SQL
tests stay in each repo.

## si4ai CLI (card 1652)

`si4ai` runs the shared release and validator scripts from any directory,
with their sibling modules, so no script has to be copied alone.
Install it editably from a checkout of this repo:

```sh
python -m pip install -e <si4ai/.github checkout>
si4ai ship --help                 # tools/release_ship.py
si4ai validate preflight --help   # tools/validator_preflight.py
si4ai validate post --help        # tools/validator_post.py
si4ai ci triage --help            # tools/ci_triage.py
si4ai ci wait --help              # tools/gh_helper.py
si4ai pr status --help            # tools/gh_helper.py
si4ai ci bump-pin --help          # tools/gh_helper.py
```

v1 has four verbs, `ship`, `validate`, `ci` and `pr` (`test` waits for v2).
Each verb passes its arguments to the wrapped script unchanged.

- Token: when neither `GH_TOKEN` nor `GITHUB_TOKEN` is set, `si4ai` mints
  `GH_TOKEN` once with the desk token helper. The helper is
  `GH_APP_TOKEN_SCRIPT` when set, else `mill-git/gh-app-token.sh` under
  `XDG_CONFIG_HOME` (default `~/.config`). The desk role comes from
  `SI4AI_GH_APP_ROLE`, else from a git `user.name` of the form
  `si4ai-<role>[bot]`. A missing helper, role or token stops the command
  with exit 2 and a message that names the fix. `--help` needs no token.
- tw: outside tw, `si4ai` runs the script as `tw -- python <script> ...`,
  so the tw output cap stays on. Inside a tw run (`MILL_TW_WATCH` set) it
  runs the script directly, so tw is never wrapped twice. If tw is not on
  PATH outside tw, the command stops with exit 2. `--help` does not use tw.
- Receipt: after each verb, `si4ai` writes one line to stderr:
  `tool=<ship|validate> version=<cli version> head_sha=<sha>`. `head_sha`
  is HEAD of the git checkout in the working directory, else HEAD of the
  si4ai/.github checkout, else `none`. The line holds nothing else.

- Local telemetry: each `si4ai` invocation appends one JSON line to
  `${XDG_STATE_HOME:-~/.local/state}/aed/telemetry.jsonl` (Windows:
  `%LOCALAPPDATA%\aed\telemetry.jsonl`, fallback
  `~/.local/state/aed/telemetry.jsonl`). Set `AED_TELEMETRY_PATH=off` (or
  `0`, `false`, `none`) to disable it, or set it to a path to write there
  instead (the first non-empty entry separated by the platform path separator).
  Records contain `ts`, `tool`, `tool_version`, `cmd`, `exit_code`,
  `duration_ms`, `shown_bytes`, `raw_bytes`, `agent` and `host`.
  `cmd` contains only known command names, never arguments or options.
  `agent` comes from `AED_AGENT`, then `MILL_DESK`, or is empty.
  Byte counts cover output written directly by `si4ai`; wrapped scripts
  inherit stdout, and their output is not counted. Records stay local and
  are not sent anywhere. Telemetry write failures are ignored and do not
  change output or the exit code.

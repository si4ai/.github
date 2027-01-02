# Skip a test job that already passed

A test job is skipped only when an identical run already passed. The rule
lives here, once, for every si4ai repo: `tools/reuse_pass.py`, called through
the composite actions `reuse-pass` (the lookup) and `reuse-key` (the record),
and `tools/ci_gate_jobs.py` (how a gate reads a job's attempts). A repo keeps
no copy. The shared `.github/workflows/ci-core.yml` calls `tools/reuse_pass.py`
directly with v2 keys.

## The fingerprint

A job records its fingerprint in the name of one step, which the jobs API
shows. A later run recomputes it and skips only on an exact match.

### Per-job input hash (v2, recommended)

Pass `input-hash: "true"` (or `--input-hash`) to key reuse by
`(job, input_hash, os, py_version, scope_mode)`:

| Part | Where it comes from |
| --- | --- |
| job | the planned job name, such as `pytest` or `codeql_python` |
| input | sha256 over the names and bytes of tracked files matching the job's globs in `ci/test-select.toml` `[job_inputs]` (or built-in defaults) |
| os | the runner OS and architecture |
| py | the Python minor version the job runs (`3.10`, `3.11`, `3.13`), no patch version |
| scope | `selected`, `full`, or `mapped` |

Why per-job input hashing matters: editing a doc changes the whole git tree,
but leaves `pytest` and `codeql_python` input hashes unchanged so they reuse
their earlier pass. The default `pytest` inputs include `tools/**`,
`.github/workflows/**`, `.github/actions/**`, `workflow-templates/**`, and
`tools/ci-lock/**`, so a tool, workflow, action, or lock change runs pytest
again. Keying on `scope`
ensures a `selected` pass on a feature PR never satisfies a `full` fold or
matrix check, and a Python 3.12 pass never masks 3.13 or Windows.

The lookup runs on Python 3.10 and computes the keys for 3.10, 3.11 and
3.13 without starting the other interpreters. An empty or missing key
never authorizes reuse.

Built-in `[job_inputs]` defaults cover `pytest`, `pytest_windows`,
`pytest_macos`, `pytest_linux_arm64`, `codeql_python`, `codeql_actions`,
`pack`, and `actionlint`. Repo-specific jobs (such as `sql_book`,
`protocol_conformance`, `readme_ledger`, or `offline`) declare their own
input globs under `[job_inputs]` in `ci/test-select.toml`.

### Whole-tree fingerprint (v1, legacy)

Callers that have not yet opted into `input-hash: "true"` keep the original
v1 key: `job`, `os`, `image`, `py`, whole git `tree`, workflow `wf`,
`lock`, and `base`. Any file change invalidates every v1 job.

## The earlier run is read back through the API

The lookup counts a check run only when all of this holds, and never trusts a
cache or an artifact a job wrote:

- it is the newest conclusive result for that job name (success, failure and
  timed_out decide; cancelled, skipped and unfinished runs are ignored, so a
  newer failure overrides an older pass and a newer cancelled run does not hide it);
- its workflow run is in this repository, from this repository's own branch
  (not a fork), never `pull_request_target`;
- for v1 keys, the earlier event must be `pull_request`, `merge_group`, or
  `push` in the caller workflow;
- for v2 keys, the earlier event may be `pull_request`, `merge_group`,
  `push`, `workflow_dispatch`, or `schedule`, so manual runs and off-peak
  scheduled OS runs (Windows, macOS, Linux ARM64) record their v2 fingerprint
  on success and let follow-up PR, restarted `merge_group`, fold, and push
  runs skip that unchanged test automatically;
- the job concluded success and its step list has the recorded key with
  conclusion success.


## Fingerprint-indexed lookup

The lookup indexes conclusive results by fingerprint. For each job it uses the
newest conclusive result of that exact fingerprint. An unrelated run of the same
job name on another branch does not hide an older matching pass, and a newer
failure of the same fingerprint still blocks reuse. `ci_gate` uses the same
lookup. Workflow-run discovery reads the target workflow, plus the OS workflows
that record v2 keys, so skipped release-queue and PR-text runs do not fill the
history window. API reads are cached within one lookup.

The v2 input hash uses canonical Git blob content, with CRLF normalized to LF
for text, so a Windows checkout hashes the same as Linux.

pack and CodeQL ignore the pytest scope label. A recorded full OS pass can
satisfy a selected OS lookup; a selected OS pass does not satisfy a full lookup.
The lookup matches the exact job name, a reusable-workflow job such as
`core / codeql_python` or `core / pack`, and a legacy child such as
`codeql_python / analyze (python)`. For `pack`, it prefers a direct `pack`
or `core / pack` result. Only when there is none does it use the legacy
`pack / build_pack` children; then pack is reused only when `build_pack`,
`check_pack` and `cli_smoke` all passed for that fingerprint.

Each OS matrix leg can look up its own earlier pass inside `pytest_os.yml`.
One reuse-pass call can cover several Python versions with `job-python-versions`.

`pytest_windows` in `ci-core.yml` is a matrix. `--leg-reuse` writes the leg's
v2 `key`, and the leg records that key as a step name only after its tests
pass (or it is not reused). The `reuse` job skips the whole Windows matrix
only when every version in `python_versions` (`REUSE_OS_PYTHON_VERSIONS`)
has a newest conclusive pass for that fingerprint. One failed or missing leg
means the matrix runs, and each leg still skips itself when its own earlier
pass matches.

`pytest_os.yml` copies `reuse_pass.py` and `_toml_compat.py` together into
`RUNNER_TEMP` before it deletes the shared checkout. Copying `reuse_pass.py`
alone made the fingerprint steps fail with `No module named '_toml_compat'`.

## Never skips

A run never skips DURING `workflow_dispatch`, `schedule` or
`pull_request_target`, or during a pull request from a fork (or with an
unknown head repo or base branch). Manual and off-peak scheduled runs
always execute fresh and record their v2 fingerprint when they pass.
Exception: an OS matrix leg (`--leg-reuse` in `ci-core.yml` `pytest_windows`
and in `pytest_os.yml`) on a `schedule` run may skip when the same v2
fingerprint already passed. A scheduled leg whose inputs changed runs again.

**Policy #3.** A pull request from the same repository may reuse matching
passes, including a direct pull request into `main`. `--never-base` is an
optional base branch where non-fold pull requests never skip; its default
is empty, and `ci-core.yml` passes an empty value. If a caller sets it to
`main`, only a full-scope release fold (`release/* -> main`) may still
reuse there.

A release fold PR into `main` (`release/* -> main`) uses full scope, so
only a passed `scope=full` run for the exact same
`(job, input_hash, os, py_version)` satisfies it.

**Policy #2.** `gate_plan.py scope` computes the scope the same way for a
post-merge `push` and a `merge_group`. A push therefore reuses the green
`merge_group` run when the tree and its keys are identical. A push to
`main` keeps `scope=full`; it is not lowered to the scope of a selected
or single-version pull request. If there is no matching full pass, for
example on a repo without a merge queue whose pull request ran only
selected tests, the push runs the full checks. Only exact matching keys
and the newest conclusive run for that key decide reuse; a newer failure
blocks reuse. A collection smoke run (`pytest_mode=smoke`) is labeled
`scope=selected`. The policy decides before any API call.

## Errors are red

A rate limit or any API error fails the lookup job with the reason, and with
the reset time for a rate limit. Nothing waits or retries. A failed lookup
leaves the heavy jobs skipped and the required wrapper checks red.

## Calling it

```yaml
  reuse:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      actions: read
      checks: read
      pull-requests: read
    outputs:
      passed: ${{ steps.reuse.outputs.passed }}
      keys: ${{ steps.reuse.outputs.keys }}
    steps:
      - id: reuse
        uses: si4ai/.github/.github/actions/reuse-pass@<full sha>
        with:
          jobs: pytest codeql_python codeql_actions pack
          python-version: "3.10"
          input-hash: "true"
          scope-mode: ${{ needs.select.outputs.scope_mode }}
```

The heavy job adds `needs: reuse` and
`if: fromJSON(needs.reuse.outputs.passed).pytest == ''`, records its key
with `reuse-key` (`input-hash: "true"`), and the gate verifies every
claimed reuse skip through the API. A recorded key counts only when the
whole job succeeded. In `ci-core.yml`, each Windows leg records its key
after its tests succeed.

## The shared gate proves a reused skip again

A caller on `ci-core.yml` needs no wrapper job. The core workflow's
`core_gate` passes the reuse job's outputs to `gate_plan.py judge --core-only`;
a legacy caller passes them to its own `ci_gate`. The judge counts
a skipped planned job as passed only when it proves the skip again:

- the reuse job succeeded and the event may skip at all (the same policy as
  above: same-repository pull requests, including direct ones into `main`,
  `merge_group` and `push` may reuse a matching fingerprint; forks,
  dispatches, schedules and `pull_request_target` never count a skip);
- `passed` links the job to an earlier workflow job and `keys` gives its key;
- a fresh lookup finds that same run as the newest conclusive result for the
  job, a success, with that key step.

A newer failure, a failed or other-fingerprint run, a missing link or key, or
any lookup error (a rate limit included) leaves the job not passed and the
gate red. A skipped job with no link is red as before. Without `REUSED` the
judge makes no API call.

```yaml
  reuse:
    # as above, plus:
    outputs:
      passed: ${{ steps.reuse.outputs.passed }}
      keys: ${{ steps.reuse.outputs.keys }}
  ci_gate:
    needs: [select, reuse, pytest_a]   # every job
    if: always()
    permissions:
      contents: read
      actions: read
      checks: read
      pull-requests: read
    steps:
      # check out si4ai/.github at its pin into .si4ai-github, then:
      - env:
          NEEDS: ${{ toJSON(needs) }}
          PLAN: ${{ needs.select.outputs.plan }}
          REUSED: ${{ needs.reuse.outputs.passed }}
          REUSE_KEYS: ${{ needs.reuse.outputs.keys }}
          GH_TOKEN: ${{ github.token }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha || github.sha }}
          EVENT_NAME: ${{ github.event_name }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
          PR_BASE_REF: ${{ github.event.pull_request.base.ref }}
          PR_HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}
        run: python3 .si4ai-github/tools/gate_plan.py judge
```

The example above is for a legacy caller that wires `reuse` in its own
`ci.yml`. Plan `reuse` in `always` so the judge expects it to run. Each
Windows matrix leg in `ci-core.yml` checks reuse separately with
`reuse_pass.py --leg-reuse`.

## Gates read attempts

`ci_gate_jobs.collapse()` gives a gate one verdict per job name over every
attempt (jobs API `filter=all`): the newest attempt, unless it is cancelled or
skipped and an older one was conclusive; then the newest conclusive one. A
newer failure still wins; a newer running attempt keeps the gate waiting.

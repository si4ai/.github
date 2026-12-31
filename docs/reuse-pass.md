# Skip a test job that already passed

A test job is skipped only when an identical run already passed. The rule
lives here, once, for every si4ai repo: `tools/reuse_pass.py`, called through
the composite actions `reuse-pass` (the lookup) and `reuse-key` (the record),
and `tools/ci_gate_jobs.py` (how a gate reads a job's attempts). A repo keeps
no copy.

## The fingerprint

A job records its fingerprint in the name of one step, which the jobs API
shows. A later run recomputes it and skips only on an exact match.

### Per-job input hash (v2, recommended)

Pass `input-hash: "true"` (or `--input-hash`) to key reuse by
`(job, input_hash, os, py_version, scope_mode)`:

| Part | Where it comes from |
| --- | --- |
| job | the job name, as its check run is named |
| input | sha256 over the names and bytes of tracked files matching the job's globs in `ci/test-select.toml` `[job_inputs]` (or built-in defaults) |
| os | the runner OS and architecture |
| py | the exact Python version the job runs |
| scope | `selected`, `full`, or `mapped` |

Why per-job input hashing matters: editing a doc changes the whole git tree,
but leaves `pytest` and `codeql_python` input hashes unchanged so they reuse
their earlier pass. The default `pytest` inputs include `tools/**`,
`.github/workflows/**`, `.github/actions/**`, `workflow-templates/**`, and
`tools/ci-lock/**`, so a tool, workflow, action, or lock change runs pytest
again. Keying on `scope`
ensures a `selected` pass on a feature PR never satisfies a `full` fold or
matrix check, and a Python 3.12 pass never masks 3.13 or Windows.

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
Reusable-workflow check names such as `codeql_python / analyze (python)` and
`pack / build_pack` match the caller job. pack is reused only when build_pack,
check_pack and cli_smoke all passed for that fingerprint.

Each OS matrix leg can look up its own earlier pass inside `pytest_os.yml`.
One reuse-pass call can cover several Python versions with `job-python-versions`.

## Never skips

A run never skips DURING `workflow_dispatch`, `schedule`,
`pull_request_target`, a non-fold pull request onto `never-base` (default
`main`), or a pull request from a fork. Manual and off-peak scheduled runs
always execute fresh and record their v2 fingerprint when they pass.

A release fold PR into `main` (`release/* -> main`) may reuse an earlier v2
pass only when `scope_mode == "full"` matches a passed `scope=full` run for
the exact same `(job, input_hash, os, py_version)`. A restarted or re-queued
`merge_group` and a `push` to `main` reuse matching passes automatically.
The policy decides before any API call.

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
          python-version: "3.12"
          input-hash: "true"
          scope-mode: ${{ needs.select.outputs.scope_mode }}
```

The heavy job adds `needs: reuse` and
`if: fromJSON(needs.reuse.outputs.passed).pytest == ''`, records its key
after checkout and setup-python with `reuse-key` (`input-hash: "true"`),
and `ci_gate` verifies every claimed reuse skip through the API.

## The shared gate proves a reused skip again

A caller on the single-workflow gate (`tools/gate_plan.py`) needs no wrapper
job. Its `ci_gate` job passes the reuse job's outputs to `judge`, which counts
a skipped planned job as passed only when it proves the skip again:

- the reuse job succeeded and the event may skip at all (the same policy as
  above, so pull requests onto main, forks, dispatches and `pull_request_target`
  never count a skip, while `merge_group` and `push`/`tag` may reuse a matching
  tree fingerprint);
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

Plan `reuse` in `always` so the judge expects it to run. Only a job without a
matrix can be reused this way (its needs key is its check run name).

## Gates read attempts

`ci_gate_jobs.collapse()` gives a gate one verdict per job name over every
attempt (jobs API `filter=all`): the newest attempt, unless it is cancelled or
skipped and an older one was conclusive; then the newest conclusive one. A
newer failure still wins; a newer running attempt keeps the gate waiting.

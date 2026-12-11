# Skip a test job that already passed

A test job is skipped only when an identical run already passed. The rule
lives here, once, for every si4ai repo: `tools/reuse_pass.py`, called through
the composite actions `reuse-pass` (the lookup) and `reuse-key` (the record),
and `tools/ci_gate_jobs.py` (how a gate reads a job's attempts). A repo keeps
no copy.

## The fingerprint

A job records its fingerprint in the name of one step, which the jobs API
shows. A later run recomputes it and skips only on an exact match:

| Part | Where it comes from |
| --- | --- |
| job | the job name, as its check run is named |
| os | the runner OS and architecture |
| image | the runner image name and version |
| py | the exact Python the job runs |
| tree | the tree of the tested checkout (for a pull request, GitHub's merge of head and base) |
| wf | the blob sha of the workflow file |
| lock | a hash of the lock or constraints files |
| base | the pull request base sha (which tests were selected) |

Any code change changes the tree, so a changed file always runs fresh. An
empty part (a self-hosted runner with no image version) makes no key, and the
job runs.

## The earlier run is read back through the API

The lookup counts a check run only when all of this holds, and never trusts a
cache or an artifact a job wrote:

- it is the newest conclusive result for that job name (success, failure and
  timed_out decide; cancelled, skipped and unfinished runs are ignored, so a
  newer failure overrides an older pass and a newer cancelled run does not hide it);
- its workflow run is in this repository, from this repository's own branch
  (not a fork), with event `pull_request` (never `pull_request_target`), in the
  caller workflow;
- the job concluded success and its step list has the recorded key with
  conclusion success.

Where it looks: the head commit and the pull request's other commits that
have the head's tree. The API has no index from a tree to commits, so a pass
elsewhere is not found and the job runs (the safe side).

## Never skips

An event other than `pull_request` (merge group, push, tag, dispatch), a pull
request onto the `never-base` branch (default `main`, so a fold into main runs
every job fresh), and a pull request from a fork. The policy decides before any
API call.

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
    steps:
      - id: reuse
        uses: si4ai/.github/.github/actions/reuse-pass@<full sha>
        with:
          jobs: pytest_a pytest_b
          python-version: "3.12"
```

The heavy job adds `needs: reuse` and
`if: fromJSON(needs.reuse.outputs.passed).pytest_a == ''`, records its key
after checkout and setup-python with `reuse-key`, and the required check
(a small wrapper job) accepts `skipped` only when the output holds a link.

## Gates read attempts

`ci_gate_jobs.collapse()` gives a gate one verdict per job name over every
attempt (jobs API `filter=all`): the newest attempt, unless it is cancelled or
skipped and an older one was conclusive; then the newest conclusive one. A
newer failure still wins; a newer running attempt keeps the gate waiting.

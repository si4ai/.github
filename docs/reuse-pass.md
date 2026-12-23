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
| base | the pull request base sha (which tests were selected), or `none` on `merge_group` / `push` |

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
  (not a fork), with event `pull_request`, `merge_group` or `push` (never `pull_request_target`), in the
  caller workflow;
- the job concluded success and its step list has the recorded key with
  conclusion success.

Where it looks: on a pull request, the head commit and the pull request's other
commits that have the head's tree; on `merge_group` and `push` (including `v*`
release tags, where no `PR_NUMBER` exists), the head commit plus recent same-repo
workflow runs whose `head_commit.tree_id` matches the fingerprint tree. The API
has no global index from a tree to commits, so a pass outside those candidates
is not found and the job runs (the safe side).

## Never skips

`workflow_dispatch`, `pull_request_target`, `schedule`, a pull request onto
the `never-base` branch (default `main`, so a fold PR onto main runs every
job fresh), and a pull request from a fork. Once `merge_group` passes on a
tree, `push` to `main` and `push` of a `v*` tag on that exact same tree can
reuse the passing heavy jobs without rerunning them. The policy decides before
any API call.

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

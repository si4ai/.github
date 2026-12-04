# Release flow

How work reaches `main` in any si4ai repo. One release branch per
release, CI as the gate on every merge onto it, and one validator Pass
on the whole branch before it folds into `main`. Pair with
[validator-pass.md](validator-pass.md) for the validator status check.
Tag, publish and install stay in each repo's own ship docs.

## Name the release first

Before any work starts, name the release it will go in. Create that
release branch (for example `release/X.Y.Z`). Every card merge goes onto
that branch, not onto `main`.

Push the branch first, then create its per-branch merge-queue ruleset.
If the ruleset already exists, disable it, push the branch, then
re-enable the ruleset. Creating or leaving the ruleset active first
blocks the push.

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

## The CI gate must not hold a runner

`ci_gate` must not poll while it holds a runner. A gate that waits in a
loop takes a runner for the whole wait. On 2026-12-04, 18 polling gates
filled the org's concurrent-job limit, so the test jobs they were
waiting on never got runners: a deadlock, with 80 runs queued.

The gate should be a final job in the same workflow, with `needs:` on
the test jobs and `if: always()`, or a separate workflow that starts on
`workflow_run` completion. It must not start until the jobs it checks
have finished. If gates need a rerun, rerun a few at a time, after the
tests have finished, so the gates do not fill the runner limit again.

## A rate limit fails red

A GitHub API rate limit fails the gate red. The message must say it is
a rate limit and give the reset time. Do not wait the limit out in the
job. The fix is fewer API calls: slower polls if any remain, cached
results for a finished run, and no one `gh run watch` process per open
PR at the same time.

## Dependabot PRs

A workflow rerun keeps the original event payload, so `pr_text` and
`check_pack` re-read the old PR text. Push a fresh commit to retrigger
those checks on the current text. When a lock file bump lands, check
that it does not drop setuptools or pip.

## Mill seat invites

Seat invites for mill desks use the project roster (`the-mill`), not
the Office roster.

## One validator Pass, then fold into main

The validator Pass is pinned to a version label. Before the release
branch folds into `main`, the entire release branch needs that Pass.
It is done once. Then the release branch folds into `main`.

One Pass per release, not one per PR, is what keeps the flow token
efficient.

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

## Runners

GitHub-hosted runners are shared org-wide. On the free plan the org can
run 20 jobs at once across all repos. Keep at most 7 runs per repo in
flight, except temporarily when the human grants the whole pool.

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

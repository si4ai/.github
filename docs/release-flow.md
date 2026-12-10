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

Push the branch and its merge queue appears on its own: the
`release_queue` workflow creates the ruleset `merge queue release/X.Y.Z`
when the branch is created, and removes it after the release folds into
`main`. Nothing to set by hand. See [release-queue.md](release-queue.md),
which also has the manual commands if a repo has not adopted the workflow
yet.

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
- Folds onto the release branch are merge commits, no squash.

When a bug or a miss gets through, fix the CI tests so they catch it next
time. Do not add a review step back into the merge loop.

## One validator Pass, then fold into main

The validator Pass is pinned to a version label. Before the release
branch folds into `main`, the entire release branch needs that Pass.
It is done once. Then the release branch folds into `main`.

One Pass per release, not one per PR, is what keeps the flow token
efficient.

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

## The branch-fold loop

The validator does nothing in this loop. They are out until the very
end. CI is the gate: CI works better automated.

- rco exists to save tokens before a merge. If rco works, merging costs
  no tokens.
- The builder plans the merge order with rco. That is on the builder.
- CI runs only the tests that rco says are necessary.
- CI never reruns tests on code that already passed. This is an rco
  feature (`rco tests --record` and `--passed`, rco 0.1.9 or later),
  keyed on the git tree, so it holds for squash, rebase and merge
  commits, the merge queue, and the push after a merge. Same tree as a
  green run: no tests. Changed since a green tree (the base moved, or
  other PRs are ahead in the queue): only the tests `rco tests` picks
  for that diff. No green tree found: the usual selection. A repo
  adopts it with `rco init --ci-tests`; see rco's adopting guide.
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

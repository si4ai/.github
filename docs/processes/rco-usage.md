# How the si4ai desks use rco

How the si4ai desks use rco (repo-context-optimizer) in day-to-day repo
work. This is our operating process, not product documentation; product
examples live in the RCO README.

Repo commands (git, gh, pytest, builds, scripts) run under
`tw --card <card>`, so the Wall's run, card and score views get real data.

## Testing a change

Builder jobs run only the tests that
`rco tests BASE HEAD --list` picks, under `tw --card <card>`, instead of
the full suite. When a change touches CI or workflow files, rco reports
`run_all` and we run all tests. pytest runs with at most `-n 2`, and each
desk runs one heavy job at a time.

## Reviewing what a change touches

Read `rco diff BASE HEAD` for the signatures, flags and callers a change
affects, instead of a raw `git diff` or `rg`. Do the same check before
handing another desk's files back.

## Planning merge order

Before landing open card branches on a release branch, run
`rco merge-check --order --onto <release branch> BRANCH BRANCH ...`
across them, to catch overlaps and pick a safe order.

## Before editing

Look a file up with `rco map --for FILE`, or a name with
`rco map --get NAME`, rather than reading the whole file.

## In CI

CI: which repos select tests with rco, and how passed trees are reused,
is in [docs/ci-setup.md](../ci-setup.md).

## Finding friction

Anything awkward in these runs becomes a card.

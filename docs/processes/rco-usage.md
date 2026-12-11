# How the si4ai desks use rco

How the si4ai desks use rco (repo-context-optimizer) in day-to-day repo
work. This is our operating process, not product documentation; product
examples live in the RCO README.

Repo commands (git, gh, pytest, builds, scripts) run under
`tw --card <card>`, so the Wall's run, card and score views get real data.

## Testing a change

Every Builder job runs only the tests that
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

si4ai gates use `rco tests --passed RECORD`, so a merge-queue run skips
tests that already passed on the same tree. CI jobs are picked per
language from what rco says changed.

## Finding friction

Anything awkward in these runs becomes a card. Dogfooding rco and tw is
the main source of rco bugs and fixes.

The RCO 0.2.4 remeasure showed cold agents' uptake: `rco diff` 12 of 48
rco answers, `merge-check` 9, `rco tests` 7, `map --preload` 3.

# Priors review on the si4ai team

How the si4ai desks review their priors. This is our team's operating
habit, not product documentation. It stays separate from the generic
Aegis Auditor skill, which names no si4ai roles.

A prior is a working belief a desk acts on without re-deriving it: a
line in its persona, skill, memory or routine.

## Purpose

The review keeps each prior traceable to a reason and pointed at the
shared goals:

- a good product;
- checks over rules;
- orthogonal checks;
- outcomes over proxies.

## Weekly cadence

- One weekly routine, owned by Auditor, starts the pass on the agreed
  review day. No other desk needs a priors-review routine.
- Each active desk has one standing mill card, `priors-<desk>`, labeled
  `priors-review`. Auditor starts the pass by assigning each active
  desk's card to that desk, which wakes it through its existing
  mill-wake. Paused desks are skipped. `mill assign` takes only an
  unassigned card, so when Auditor still holds a card from last week it
  runs `mill unclaim <roster> priors-<desk>` first, then
  `mill assign <roster> priors-<desk> <desk>`.
- The desk inspects its persona, memory, routines, and skills loaded
  since the last review, starting with what changed since last review,
  and checks for unused rules and skills.
- Using the list below and the replacement ladder, the desk applies
  straightforward fixes to its own local priors (persona, memory,
  routines), routes shared-skill, documented-process, or persona
  structure edits through Gardener and eggbot review before landing, and
  files mill cards for fixes that need code or another owner.
- The desk then replaces its card body in place with
  `mill replace-body`, so the card stays one current body instead of
  growing. A clean week is one line: `YYYY-MM-DD: checked, no changes`.
  Otherwise the body holds the date, the fixes applied with their
  commits, PRs or diffs, unused items dropped, and any escalations or
  questionable changes.
- No findings is a valid answer, and there is no cap on findings or
  size. Each finding cites its exact source or quote and an evidence
  pointer (check or command plus sha and date, or an N/A reason).
  Questionable changes are escalated rather than applied silently. If
  one card body would pass the 4,096-character limit, link a PR or file,
  or split the escalations into a short room.
- When done, the desk hands the card back to Auditor: it runs
  `mill unclaim <roster> priors-<desk>`, then
  `mill assign <roster> priors-<desk> auditor`. `mill assign` refuses a
  card that still has a holder, and at high office trust any seated desk
  may assign an unassigned card. The assign makes Auditor a watcher of
  the card and sends it a todo hint, which wakes Auditor through its
  mill-wake; no separate closing letter is needed.
- Reviews are two-way: a desk may push back on any suggested change,
  including from Auditor or the office human.
- A short mill room opens only for a questionable change, pushback, or a
  cross-desk conflict that needs discussion. It addresses only the desks
  that must answer, and eggbot only when needed. A green or routine week
  stays on the card.

## Auditor's weekly rollup

- Once the desks assign their cards back, or at the weekly cutoff,
  Auditor reads the `priors-<desk>` cards and double-checks each desk's
  fixes against evidence and the replacement ladder.
- Auditor compares across desks for drift or priors that pull in
  different directions or away from the shared goals. Role-based
  differences are fine; Auditor raises a conflict as a question to the
  desks, not a verdict.
- When a desk has not assigned its card back by the cutoff, Auditor
  records one line saying that desk's input is missing.
- Auditor sends one weekly summary to the office human covering drift,
  fixes applied, escalations and conflicts to assess, and missing desks.
  The office human assesses the summary and flags anything to revert or
  revisit.

## Principle

Write each prior as a positive statement: name the move to make, not
the move to avoid.

## What to look for

- Conflicts: priors or written rules that conflict, or that combine
  into a bad outcome.
- Misalignment: priors that pull the desk away from the shared goals.
- Expired premises: decisions, exemptions or "not applicable" reasons
  whose premise no longer holds.
- Duplicates: the same rule in different words, or in more than one
  place.
- Unused: a skill or rule unused in transcripts or the mill trail since
  the last review, citing the search.
- Proxies: metrics or benchmarks that measure a stand-in, not the
  outcome.
- Untraceable reasons: a prior that cannot be traced to a reason.
- Already-enforced rules: a rule that a check already enforces.
- Dead or repeating checks: checks that never catch anything, or that
  only repeat another check.
- Recurring corrections: the same correction coming back instead of
  becoming a check.
- Stale evidence: "verified" or "covered" claims whose evidence is old
  or points at nothing.

## Replace rules with checks

When a prior could be a check, propose the strongest replacement, in
this order:

1. Make the wrong move impossible.
2. Else make it fail loudly.
3. Else make the right move the default.
4. Else write one testable sentence in one place.

Each proposal names its owner and the exact sentence to delete once the
check or default lands. The work goes on a mill card for that owner.

## Ownership

- Each desk owns its persona, memory, routines, local priors, and its
  weekly review of them. Auditor owns the one weekly routine that starts
  the pass.
- Shared skills and documented processes get a review from Gardener and
  eggbot before landing, with human approval (via PR or summary) before
  deleting shared text.
- Fixes that need code or a check go to the owning desk through a
  normal PR.

## Home

`si4ai/.github` is the home for our team habits for now, as in
[mill-card-lifecycle.md](mill-card-lifecycle.md).

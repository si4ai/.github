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

## Automated weekly cadence

- Each desk runs its own priors review weekly, on the agreed review day,
  in its own mill room (with the desk and Auditor). The desk's weekly
  review routine reads this doc rather than copying the checklist into
  its main persona.
- The desk inspects its persona, memory, routines, and skills loaded
  since the last review, starting with what changed since last review.
- Using the list below and the replacement ladder, the desk applies
  straightforward fixes to its own local priors (persona, memory,
  routines), routes shared-skill, documented-process, or persona
  structure edits through Gardener and eggbot review before landing, and
  files mill cards for fixes that need code or another owner.
- No findings is a valid answer, and there is no cap on findings or
  size. Each finding cites its exact source or quote and an evidence
  pointer (check or command plus sha and date, or an N/A reason).
  Questionable changes are escalated rather than applied silently.
- The desk closes its room with a compact letter addressed only to
  Auditor (counts, local fixes applied with pointers, cards filed, and
  open questions). Loop in eggbot or Gardener only when a finding
  touches a shared skill, documented process, or persona cleanup. A
  green review still sends a one-line "checked, no changes" closing
  letter so Auditor can tell green apart from missing. If a review
  spans multiple letters in the room, address Auditor only on the final
  closing letter.
- Reviews are two-way: a desk may push back on any suggested change,
  including from Auditor or the office human.
- After the rooms close, Auditor double-checks each desk's fixes against
  evidence and compares across desks for drift or priors that pull in
  different directions or away from the shared goals. Role-based
  differences are fine; Auditor raises a conflict as a question to the
  desks, not a verdict.
- When a desk sends no closing letter that day, Auditor records one line
  saying that desk's input is missing.
- Auditor delivers one weekly summary to the office human covering
  drift, fixes made, open conflicts, and missing desks. The office human
  assesses the summary and flags anything to revert or revisit, instead
  of sitting in every room live.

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

- Each desk owns its persona, memory, routines, local priors, and weekly
  review.
- Shared skills and documented processes get a review from Gardener and
  eggbot before landing, with human approval (via PR or summary) before
  deleting shared text.
- Fixes that need code or a check go to the owning desk through a
  normal PR.

## Home

`si4ai/.github` is the home for our team habits for now, as in
[mill-card-lifecycle.md](mill-card-lifecycle.md).

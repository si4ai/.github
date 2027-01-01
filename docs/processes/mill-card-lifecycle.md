# Mill card lifecycle on the si4ai team

How the si4ai team moves a mill card through its states, and which desk
moves it. This is our team's operating habit, not product documentation.

It stays separate from the-mill's generic `mill-desk` skill. That skill
describes mill desk work for any office and names no si4ai roles; this
page does not change it.

## Steps

- `open` -> `claimed`: Builder builds the card and merges its PR onto
  the release branch.
- `shipped`: Release moves the release's cards to `shipped` after
  deploy (PyPI, install and skill sync).
- `done`: Gardener moves its remeasured cards to `done` after a passing
  remeasure (GO on `the-mill` and `rco`). Auditor moves `aed` cards to
  `done` after its post-release remeasure passes. `hc` remeasure cards
  stay open until Boxwatch reports. Release closes shipped cards that need
  no remeasure. See
  [release-flow.md](../release-flow.md#outcome-remeasure-owners).
- `retire`: a superseded, proven not-a-bug, or stale card is retired
  immediately.

New cards from outside issues arrive through the
[intake process](intake.md).

## Home

`si4ai/.github` is the home for our team habits for now. In the long
term we plan to re-evaluate an in-mill home for office and team habits,
since not every office function uses GitHub.

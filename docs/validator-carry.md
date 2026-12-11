# Carry the Validator Pass forward

When CI restarts and the code has not changed, the Validator's Pass counts
again without a second review. `tools/validator_carry.py`, called through the
reusable workflow `validator_carry.yml`, finds that earlier Pass and reports it.

## What counts

- Only a `validator` status in state success, created by `si4ai-validator[bot]`
  (login and type `Bot`, the Validator App 5431726). A status named `validator`
  from any other creator is ignored, even a look-alike login with a user type.
- Only on this pull request's own commits. The tool lists the pull request's
  commits and never searches the repo for a commit with a matching tree, so a
  Pass given for another pull request or another base is never reused. A pull
  request commit is an ancestor of the head by construction.
- A source commit has the same tree as the head (the default, `key: tree`), so
  an empty commit or a merge that brings in nothing keeps the Pass. A single
  switch, `key: sha`, narrows it to the head commit only.
- The newest Validator verdict across those commits decides: a newer failure
  overrides an older success.

## What it reports

A job named `validator_carry`, a context of its own and never `validator`
(the rulesets pin `validator` to the App, and this job posts no status). Its
log, step summary and outputs `carried` and `source_sha` name the source commit
the Pass came from, so the evidence still points at what the Validator measured.

On a pull request it reports `CARRIED` or `NONE` and passes either way, so a
pull request can wait for its Pass without a red check. A lookup error (rate
limit, API failure, a pull request with more commits than the API lists) fails
the job; it never defaults to success.

On merge_group it does nothing. The copy for a merge group is posted by the
Validator App itself, only when the group's tree equals the tree of the single
pull request head it passed; a group that bundles several pull requests gets
none and goes back to the Validator.

## Calling it

```yaml
  validator_carry:
    permissions:
      contents: read
      pull-requests: read
      statuses: read
    uses: si4ai/.github/.github/workflows/validator_carry.yml@<full sha>
    with:
      key: tree
```

Read-only permissions, no secrets. A required check on it is a ruleset change
and needs the owner's yes.

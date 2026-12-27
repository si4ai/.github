# CodeQL

`.github/workflows/codeql.yml` is the shared CodeQL reusable workflow:
one `analyze` job per language, `build-mode: none`, pinned
`actions/checkout` and `github/codeql-action` shas. Inputs:

- `languages`: a JSON list, default `["python", "actions"]`. Pass
  `["python"]` or `["actions"]` to split code scanning by input bucket,
  or `[]` to skip cleanly on docs-only changes.
- `run_python` / `run_actions`: booleans (default `true`) to gate each
  language without changing the caller matrix.
- `config-file`: a path in the caller's tree, default empty (the stock
  queries). The-mill passes `./.github/codeql/codeql-config.yml`, which
  swaps two stock clear-text queries for its own pack; those queries stay
  in the-mill.

## Split python and actions analysis

Change-scoped CI splits CodeQL into two independent jobs so workflow edits
do not rerun Python CodeQL, code edits do not rerun Actions CodeQL, and
docs-only edits run neither:

- `codeql_python`: calls `codeql.yml` with `languages: '["python"]'`,
  triggered and input-hashed on package source and `pyproject.toml`.
- `codeql_actions`: calls `codeql.yml` with `languages: '["actions"]'`,
  triggered and input-hashed on `.github/workflows/**`.

Where it runs today: `the-mill`, `repo-context-optimizer`,
`hybrid-classifier`, `agent-efficiency-dashboard`, `md2xarticle`, and
`si4ai/.github` all run CodeQL through this shared workflow. New repos
inherit the split `codeql_python` and `codeql_actions` jobs from
`workflow-templates/ci.yml`.

A standalone caller adds `.github/workflows/codeql.yml` for the weekly
and manual sweep:

```yaml
name: codeql
on:
  push:
    branches: [main]
  pull_request:
  merge_group:
  schedule:
    - cron: "17 6 * * 1"
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: codeql-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  codeql:
    permissions:
      contents: read
      security-events: write
    uses: si4ai/.github/.github/workflows/codeql.yml@<40-hex sha>
    # with:
    #   languages: '["python", "actions"]'
    #   config-file: ./.github/codeql/codeql-config.yml
```

Keep `merge_group` in the triggers if the check is required by a branch
ruleset, or the merge queue waits on it.

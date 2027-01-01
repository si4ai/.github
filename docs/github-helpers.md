# GitHub helpers: `si4ai ci wait`, `si4ai pr status`, `si4ai ci bump-pin`

Three compact GitHub helpers live in one module, `tools/gh_helper.py`, and run
through the `si4ai` CLI. They replace repeated raw `gh` calls whose JSON dumps
and polling loops cost agent turns.

| Command | Intent | Use it instead of |
| --- | --- | --- |
| `si4ai ci wait <pr\|run>` | Poll CI silently inside one process until it finishes, then print a short summary. On failure the `si4ai ci triage` excerpt is appended in the same call. | loops over `gh pr checks`, `gh run view`, `gh run watch` |
| `si4ai pr status [<pr>]` | Show one PR's merge readiness in about 10 lines: state, branches, head SHA, mergeable/merge state, review decision, check counts, failing or pending names, and one next action. | `gh pr view --json ...` plus `gh pr checks` |
| `si4ai ci bump-pin <sha>` | Rewrite every `si4ai/.github` pin in a repo's workflows (and `.github/si4ai-pin`) with one full SHA, optionally opening the pin-bump PR after `check_drift`, `check_pins`, and `check_hygiene --staged --strict` pass. | editing pins by hand in each repo |

All three print compact Markdown by default and accept `--format json` (or
`--json`) for scripts. Exit codes and every flag are in each command's
`--help`, and every error names the command that fixes it.

## Examples

```sh
si4ai ci wait 42                          # wait on PR 42 in the current repo
si4ai ci wait --run 53057920890 --repo si4ai/the-mill
si4ai pr status                           # the current branch's PR
si4ai pr status 42 --format json
si4ai ci bump-pin 1478f5f --dry-run       # short SHAs are resolved in si4ai/.github
si4ai ci bump-pin <40-char sha> --repos si4ai/the-mill,si4ai/hybrid-classifier --open-pr
```

```sh
si4ai ci wait --help
si4ai pr status --help
si4ai ci bump-pin --help
```

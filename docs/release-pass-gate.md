# The release pass gate

No build goes to PyPI without a Validator Pass at the code it ships. The
reusable workflow `release_pass_gate.yml` runs `tools/release_pass_gate.py`
before `publish_pypi`, for every `v*` tag: a pre-release (`v0.8.23rc1`, from
its release branch) and a final release (`v0.8.23`, on main).

## How a Pass is recorded

A Pass is a commit status named `validator`, state `success`, created by the
si4ai-validator GitHub App (login `si4ai-validator[bot]`, type `Bot`, App
5431726). It belongs to one commit sha. The App posts it on the pull request
head and, once the merge queue lands the pull request, a copy on the merge
commit on the target branch. The newest verdict on a sha decides, so a later
failure cancels an earlier success. A `validator` status from any other
creator, or with the right login and a user type, never counts. The merge gate
(`check_validator_pass.py`) and the carry check (`validator_carry.py`) read
the same record.

## What the gate does

1. Take the tag sha (the commit the tag points at).
2. Walk candidates nearest first: the tag sha, then its ancestors
   (`git rev-list --topo-order`, at most `max_candidates`, default 100).
3. For a candidate whose newest App verdict is success, list
   `git diff --raw passed..tag` and accept the Pass only when every changed
   file is one of:
   - a changelog file at the repo root: `CHANGELOG*.md`, or any file under
     `changelog.d/`
   - a file whose every changed line differs from its old line only by the old
     release version replaced with the new one, line by line, with no line
     added or removed (`0.8.21` to `0.8.22`, `0.8.23rc1` to `0.8.23`, a
     leading `v` counts). That is the pyproject version line, a `__version__`
     line and a doc version pin.
4. Anything else needs a fresh Pass at the new sha: code, config, tests,
   skills and docs wording (anything that changes behavior or how agents use
   the software). An added, removed or mode-changed file, a symlink and a
   submodule are never covered.

The old and new versions come from the version source at the passed sha and
at the tag sha: the literal `[project] version` of `pyproject.toml`, else the
module named by `[tool.setuptools.dynamic] version = { attr = "pkg.__version__" }`
(`src/pkg/__init__.py`, or `pkg/__init__.py`). The `version_files` input
overrides it (`pyproject.toml`, or a `.py` file with `__version__`; `none` for
changelog only). When the version cannot be read at both commits, or it did not
change, only changelog files carry.

## Fails closed, never silent

A rate limit, any API or git error, an odd tag name, a tag sha that is not in
the checkout, or no covering Pass fails the job. A rate limit names its reset
time. The log names the passed sha and every changed path with the rule that
allowed it or the reason it did not. The job summary and the outputs `passed`,
`passed_sha`, `exact` and `changed` carry the same.

## Calling it

```yaml
  pass_gate:
    if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')
    permissions:
      contents: read
      statuses: read
    uses: si4ai/.github/.github/workflows/release_pass_gate.yml@<full sha>
  publish_pypi:
    needs: [verify, pass_gate]
```

Read-only permissions, no secrets. The tag sha must be fetched with full
history; the workflow does that itself.

#!/usr/bin/env python3
"""validator_carry: carry the Validator's Pass forward when the code has not changed.

  python3 tools/validator_carry.py      (in GitHub Actions)

A pull request head that has no `validator` status of its own may still be
the code Validator already passed. This check looks through THIS pull
request's own commits only (never a search of the repo): a commit counts as a
source when it is one of the pull request's commits (so an ancestor of the
head) and, with key tree (the default), its tree equals the head's tree, or,
with key sha, it is the head itself. The newest `validator` status on those
commits, created by si4ai-validator[bot] (login and type "Bot", the Validator
App 5431726), decides: success carries the Pass, anything else carries
nothing. A status named `validator` from any other creator is ignored.

The result is a separate check with its own context name (the job is
validator_carry), never `validator`: the rulesets pin `validator` to the App,
and this job posts no status. It names the source sha in its log, step
summary and outputs. On pull_request it reports and passes either way
(CARRIED or NONE), as check_validator_pass.py does, so a pull request can wait
for its Pass without a red check; a lookup error (rate limit, API failure,
a pull request with more commits than the API lists) exits 1 and never
defaults to success. On merge_group it does nothing: the group copy is posted
by the Validator App itself, only when the group's tree equals the tree of the
single pull request head it passed, and that stays as it is.

Reads GITHUB_REPOSITORY, GH_TOKEN (statuses and pull requests read), EVENT_NAME,
PR_NUMBER, HEAD_SHA, and VALIDATOR_CARRY_KEY (tree or sha).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reuse_pass import ApiError, http_fetch  # noqa: E402  # shared API helper and rate-limit message

CONTEXT = "validator"
VALIDATOR_LOGIN = "si4ai-validator[bot]"
VALIDATOR_TYPE = "Bot"
KEYS = ("tree", "sha")
PAGE = 100
MAX_COMMIT_PAGES = 3  # the API lists at most 250 commits of a pull request
MAX_STATUS_PAGES = 5


def pr_commits(fetch: Callable[[str], object], repo: str, pr: str) -> list[dict]:
    commits: list[dict] = []
    for page in range(1, MAX_COMMIT_PAGES + 1):
        batch = list(fetch(f"/repos/{repo}/pulls/{pr}/commits?per_page={PAGE}&page={page}"))
        commits.extend(batch)
        if len(batch) < PAGE:
            return commits
    raise ApiError("pull request %s has more commits than the API lists; nothing is carried" % pr)


def candidates(commits: list[dict], head: str, key: str) -> list[str]:
    """The commits that may be a source: the head, or with key tree the head's tree."""
    trees = {c["sha"]: c["commit"]["tree"]["sha"] for c in commits}
    if head not in trees:
        raise ApiError("head %s is not one of the pull request's commits" % head[:12])
    if key == "sha":
        return [head]
    return [sha for sha in trees if trees[sha] == trees[head]]


def app_verdict(fetch: Callable[[str], object], repo: str, sha: str) -> dict | None:
    """The newest `validator` status on sha created by the Validator App, or None."""
    for page in range(1, MAX_STATUS_PAGES + 1):
        batch = list(fetch(f"/repos/{repo}/commits/{sha}/statuses?per_page={PAGE}&page={page}"))
        mine = [
            s for s in batch
            if s.get("context") == CONTEXT
            and (s.get("creator") or {}).get("login") == VALIDATOR_LOGIN
            and (s.get("creator") or {}).get("type") == VALIDATOR_TYPE
        ]
        if mine:
            return max(mine, key=lambda s: (s.get("created_at") or "", int(s.get("id") or 0)))
        if len(batch) < PAGE:
            return None
    raise ApiError("more than %d statuses on %s; the Validator verdict was not found" % (PAGE * MAX_STATUS_PAGES, sha[:12]))


def carry(fetch: Callable[[str], object], repo: str, pr: str, head: str, key: str = "tree") -> tuple[str, str]:
    """(source sha, '') when the Pass carries, ('', why) when nothing does."""
    if key not in KEYS:
        raise ApiError("VALIDATOR_CARRY_KEY must be tree or sha, not %r" % key)
    sources = candidates(pr_commits(fetch, repo, pr), head, key)
    verdicts = []
    for sha in sources:
        v = app_verdict(fetch, repo, sha)
        if v:
            verdicts.append((v.get("created_at") or "", int(v.get("id") or 0), sha, v))
    if not verdicts:
        return "", "no validator status from %s on the head or its same-%s commits of this pull request" % (VALIDATOR_LOGIN, key)
    _, _, sha, v = max(verdicts, key=lambda t: t[:2])
    if v.get("state") != "success":
        return "", "the newest Validator verdict on %s is %s" % (sha[:12], v.get("state"))
    return sha, ""


def main(env: dict[str, str] | None = None, fetch: Callable[[str], object] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    event = env.get("EVENT_NAME", "")
    out_path = env.get("GITHUB_OUTPUT")

    def emit(carried: bool, source: str, line: str) -> None:
        print(line)
        if out_path:
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write("carried=%s\nsource_sha=%s\n" % (str(carried).lower(), source))
        if env.get("GITHUB_STEP_SUMMARY"):
            with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write("### validator_carry\n\n" + line + "\n")

    if event != "pull_request":
        emit(False, "", "validator_carry: NONE: event %s is not decided here (the merge group copy is posted by the Validator App)" % (event or "none"))
        return 0
    repo, pr, head = env.get("GITHUB_REPOSITORY", ""), env.get("PR_NUMBER", ""), env.get("HEAD_SHA", "")
    if not (repo and pr and head and (env.get("GH_TOKEN") or fetch)):
        print("validator_carry: GITHUB_REPOSITORY, PR_NUMBER, HEAD_SHA and GH_TOKEN are required", file=sys.stderr)
        return 2
    key = env.get("VALIDATOR_CARRY_KEY", "tree") or "tree"
    get = fetch or (lambda path: http_fetch(path, env["GH_TOKEN"]))
    try:
        source, why = carry(get, repo, pr, head, key)
    except ApiError as exc:
        print("validator_carry failed: %s" % exc)
        return 1
    if source:
        emit(True, source, "validator_carry: CARRIED validator success from %s (same %s as head %s)" % (source, key, head))
    else:
        emit(False, "", "validator_carry: NONE: %s" % why)
    return 0


if __name__ == "__main__":
    sys.exit(main())

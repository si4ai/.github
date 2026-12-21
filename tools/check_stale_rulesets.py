#!/usr/bin/env python3
"""detect stale per-release merge-queue rulesets on GitHub repositories.

Lists any active repository branch ruleset named "merge queue release/<ver>"
whose release branch is already deleted, folded into main, or released with
no open pull requests targeting it. Read-only; never mutates rulesets.

Usage:
  python3 tools/check_stale_rulesets.py --repo OWNER/REPO [--repo ...] [--json]

Reads GITHUB_TOKEN (or GH_TOKEN). Exit 0 when clean, 1 when stale rulesets
are found, 2 on usage error. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_queue as rq  # noqa: E402

Api = Callable[[str, str, Optional[dict]], object]


class NotFoundError(RuntimeError):
    """HTTP 404 from the GitHub API."""


def github_api(token: str) -> Api:
    def call(method: str, path: str, body: Optional[dict]) -> object:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "si4ai-check-stale-rulesets",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(rq.API + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFoundError(path) from exc
            msg = exc.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"GitHub API {exc.code} on {path}: {msg}") from exc
    return call


def _branch_from_ruleset(rs: dict) -> str:
    if rs.get("target") != "branch":
        return ""
    name = str(rs.get("name") or "")
    if not name.startswith(rq.NAME_PREFIX):
        return ""
    branch = name[len(rq.NAME_PREFIX):]
    return branch if rq.valid_branch(branch) else ""


def _stale_reason(api: Api, repo: str, branch: str) -> str:
    """Return a non-empty reason when a release branch's merge-queue ruleset is stale, else ''."""
    owner = repo.split("/", 1)[0]
    enc_branch = urllib.parse.quote(branch, safe="")
    try:
        api("GET", f"/repos/{repo}/branches/{enc_branch}", None)
    except NotFoundError:
        return "branch does not exist"

    head_q = urllib.parse.quote(f"{owner}:{branch}", safe="")
    closed_folds = api(
        "GET",
        f"/repos/{repo}/pulls?state=closed&base={rq.FOLD_BASE}&head={head_q}&per_page=10",
        None,
    )
    if isinstance(closed_folds, list):
        for pr in closed_folds:
            if isinstance(pr, dict) and pr.get("merged_at"):
                return f"fold PR #{pr.get('number')} into {rq.FOLD_BASE} already merged"

    open_prs = api(
        "GET",
        f"/repos/{repo}/pulls?state=open&base={enc_branch}&per_page=1",
        None,
    )
    if isinstance(open_prs, list) and open_prs:
        return ""

    version = branch.removeprefix("release/")
    tag_name = "v" + version
    enc_tag = urllib.parse.quote(tag_name, safe="")
    try:
        api("GET", f"/repos/{repo}/git/ref/tags/{enc_tag}", None)
        return f"release tag {tag_name} exists and no open PRs target {branch}"
    except NotFoundError:
        pass

    cmp_data = api("GET", f"/repos/{repo}/compare/{rq.FOLD_BASE}...{enc_branch}", None)
    if isinstance(cmp_data, dict):
        ahead = int(cmp_data.get("ahead_by") or 0)
        behind = int(cmp_data.get("behind_by") or 0)
        if ahead == 0 and behind > 0:
            return f"branch has no commits ahead of {rq.FOLD_BASE} (behind_by={behind}) and no open PRs"
    return ""


def find_stale_rulesets(api: Api, repo: str) -> list[dict]:
    """Return stale release merge-queue rulesets in repo."""
    stale: list[dict] = []
    for rs in rq.list_rulesets(api, repo):
        if not isinstance(rs, dict):
            continue
        branch = _branch_from_ruleset(rs)
        if not branch:
            continue
        reason = _stale_reason(api, repo, branch)
        if reason:
            stale.append({
                "repo": repo,
                "id": rs.get("id"),
                "name": rs.get("name"),
                "branch": branch,
                "reason": reason,
            })
    return stale


def main(
    argv: list[str] | None = None,
    *,
    api: Api | None = None,
    env: dict[str, str] | None = None,
) -> int:
    env = dict(os.environ) if env is None else env
    ap = argparse.ArgumentParser(description="Check for stale release merge-queue rulesets.")
    ap.add_argument("--repo", action="append", default=[], help="Repository as OWNER/REPO (repeatable)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Print findings as JSON")
    args = ap.parse_args(argv)
    repos = list(args.repo)
    if not repos and env.get("GITHUB_REPOSITORY"):
        repos = [env["GITHUB_REPOSITORY"]]
    if not repos:
        print("usage: check_stale_rulesets.py --repo OWNER/REPO [--repo ...] [--json]", file=sys.stderr)
        return 2
    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or ""
    call = api or github_api(token)
    findings: list[dict] = []
    for repo in repos:
        findings.extend(find_stale_rulesets(call, repo))
    if args.as_json:
        print(json.dumps(findings, indent=2, sort_keys=True))
    elif findings:
        print(f"stale release rulesets found: {len(findings)}")
        for item in findings:
            print(f"  {item['repo']} ruleset {item['id']} ({item['name']}): {item['reason']}")
    else:
        print(f"stale release rulesets: 0 across {len(repos)} repo(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())

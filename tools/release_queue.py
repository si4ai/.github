#!/usr/bin/env python3
"""Per-release merge-queue ruleset, created and removed automatically.

A merge_queue rule must target one exact branch; it does not attach to a
release/** wildcard. So every release branch needs its own ruleset. This
script makes that ruleset when a release branch is created and deletes it
once the release has folded into main. Standard library only.

  release_queue.py plan  --event-name E --event-path F [--github-output F]
  release_queue.py apply --repo OWNER/REPO --action ensure|cleanup --branch release/X [--dry-run]
  release_queue.py ensure|cleanup --repo OWNER/REPO --branch release/X [--dry-run]

plan reads only the event JSON and prints what to do: create of a release
branch -> ensure; delete of a release branch -> cleanup; a merged pull
request from a same-repo release/X into main -> cleanup (the fold);
anything else -> none. It makes no API call, so the workflow mints the
app token only when there is work.

ensure creates the ruleset "merge queue <branch>" from
tools/release_queue_template.json, unless a ruleset with that name, or one
that targets exactly that ref, already exists (then it logs and does
nothing). cleanup deletes only a ruleset whose name is exactly
"merge queue <branch>", a branch ruleset owned by the repository itself
(not a tag ruleset, not one inherited from the organization), whose only
rule is merge_queue, and whose include list is exactly that one ref. Any other ruleset is never touched.

--dry-run still reads (GET) so it can tell create from skip, and prints the
write it would make instead of making it.

Reads GITHUB_TOKEN (or GH_TOKEN), an app installation token with
repository Administration write. The built-in workflow token cannot edit
rulesets.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

TEMPLATE = Path(__file__).resolve().parent / "release_queue_template.json"
FOLD_BASE = "main"
NAME_PREFIX = "merge queue "
# One literal branch under release/: no slash, no wildcard, no empty part.
BRANCH_RE = re.compile(r"release/[0-9A-Za-z][0-9A-Za-z._-]*")
PER_PAGE = 100
MAX_PAGES = 20
API = "https://api.github.com"

# Api(method, path, body or None) -> parsed JSON (None for an empty body).
Api = Callable[[str, str, Optional[dict]], object]


def valid_branch(name: object) -> bool:
    return isinstance(name, str) and bool(BRANCH_RE.fullmatch(name))


def ruleset_name(branch: str) -> str:
    return NAME_PREFIX + branch


def build_ruleset(branch: str) -> dict:
    body = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    body["name"] = ruleset_name(branch)
    body["conditions"] = {"ref_name": {"include": ["refs/heads/" + branch], "exclude": []}}
    return body


def plan(event_name: str, event: dict, repo: str) -> tuple[str, str, str]:
    """(action, branch, why) from the event alone. action is ensure, cleanup or none."""
    if event_name in ("create", "delete"):
        if event.get("ref_type") != "branch":
            return "none", "", "not a branch"
        branch = event.get("ref")
        if not valid_branch(branch):
            return "none", "", "not a release/ branch"
        return ("ensure" if event_name == "create" else "cleanup"), branch, event_name + " of a release branch"
    if event_name == "pull_request":
        pr = event.get("pull_request") or {}
        if event.get("action") != "closed" or pr.get("merged") is not True:
            return "none", "", "pull request not merged"
        if (pr.get("base") or {}).get("ref") != FOLD_BASE:
            return "none", "", "merged, but not into " + FOLD_BASE
        head = pr.get("head") or {}
        branch = head.get("ref")
        if not valid_branch(branch):
            return "none", "", "head is not a release/ branch"
        head_repo = (head.get("repo") or {}).get("full_name")
        if head_repo != repo:
            return "none", "", "head branch is from another repository"
        return "cleanup", branch, "release folded into " + FOLD_BASE
    return "none", "", "event " + event_name + " is not handled"


def list_rulesets(api: Api, repo: str) -> list[dict]:
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        batch = api("GET", f"/repos/{repo}/rulesets?per_page={PER_PAGE}&page={page}", None)
        if not isinstance(batch, list):
            raise RuntimeError("rulesets list is not a list")
        out.extend(batch)
        if len(batch) < PER_PAGE:
            return out
    raise RuntimeError("more than %d rulesets; refusing to guess" % (PER_PAGE * MAX_PAGES))


def include_refs(detail: dict) -> list:
    return ((detail.get("conditions") or {}).get("ref_name") or {}).get("include") or []


def ensure(api: Api, repo: str, branch: str, dry_run: bool, log: Callable[[str], None]) -> str:
    if not valid_branch(branch):
        raise ValueError("not a release branch: " + repr(branch))
    name = ruleset_name(branch)
    ref = "refs/heads/" + branch
    rulesets = list_rulesets(api, repo)
    for rs in rulesets:
        if rs.get("name") == name:
            log(f"skip: ruleset {rs.get('id')} named '{name}' already exists in {repo}")
            return "exists"
    for rs in rulesets:
        if rs.get("target") != "branch":
            continue
        detail = api("GET", f"/repos/{repo}/rulesets/{rs.get('id')}", None)
        if isinstance(detail, dict) and ref in include_refs(detail):
            log(f"skip: ruleset {rs.get('id')} ('{rs.get('name')}') already targets {ref} in {repo}")
            return "exists"
    body = build_ruleset(branch)
    if dry_run:
        log(f"dry-run: would POST /repos/{repo}/rulesets")
        log(json.dumps(body, sort_keys=True))
        return "would-create"
    made = api("POST", f"/repos/{repo}/rulesets", body)
    log(f"created: ruleset {(made or {}).get('id') if isinstance(made, dict) else '?'} '{name}' in {repo}")
    return "created"


def is_queue_only(detail: dict, branch: str) -> bool:
    rules = detail.get("rules")
    return (
        detail.get("name") == ruleset_name(branch)
        and detail.get("target") == "branch"
        and detail.get("source_type") == "Repository"
        and isinstance(rules, list)
        and len(rules) == 1
        and isinstance(rules[0], dict)
        and rules[0].get("type") == "merge_queue"
        and include_refs(detail) == ["refs/heads/" + branch]
    )


def cleanup(api: Api, repo: str, branch: str, dry_run: bool, log: Callable[[str], None]) -> str:
    if not valid_branch(branch):
        raise ValueError("not a release branch: " + repr(branch))
    name = ruleset_name(branch)
    matches = [rs for rs in list_rulesets(api, repo) if rs.get("name") == name]
    if not matches:
        log(f"skip: no ruleset named '{name}' in {repo}")
        return "absent"
    result = "kept"
    for rs in matches:
        rid = rs.get("id")
        detail = api("GET", f"/repos/{repo}/rulesets/{rid}", None)
        if not isinstance(detail, dict) or not is_queue_only(detail, branch):
            log(f"skip: ruleset {rid} is named '{name}' but is not a lone merge_queue rule on that one branch; left alone")
            continue
        if dry_run:
            log(f"dry-run: would DELETE /repos/{repo}/rulesets/{rid}")
            result = "would-delete"
            continue
        api("DELETE", f"/repos/{repo}/rulesets/{rid}", None)
        log(f"deleted: ruleset {rid} '{name}' in {repo}")
        result = "deleted"
    return result


def http_api(method: str, path: str, body: Optional[dict]) -> object:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", API) + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 (https api host)
            raw = r.read()
    except urllib.error.HTTPError as e:
        hint = " (the token needs repository Administration write)" if e.code in (403, 404) else ""
        raise RuntimeError(f"{method} {path} failed: HTTP {e.code}{hint}") from None
    return json.loads(raw) if raw else None


def say(msg: str) -> None:
    print("release_queue: " + msg, flush=True)


def write_output(path: Optional[str], action: str, branch: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"action={action}\nbranch={branch}\n")


def main(argv: Optional[list[str]] = None, api: Api = http_api) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    p.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    p.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    for name in ("apply", "ensure", "cleanup"):
        q = sub.add_parser(name)
        q.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
        q.add_argument("--branch", required=True)
        q.add_argument("--dry-run", action="store_true")
        if name == "apply":
            q.add_argument("--action", required=True, choices=["ensure", "cleanup"])
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        event = json.loads(Path(a.event_path).read_text(encoding="utf-8"))
        action, branch, why = plan(a.event_name, event, a.repo)
        say("plan: " + " ".join(x for x in (action, branch) if x) + f" ({why})")
        write_output(a.github_output, action, branch)
        return 0
    action = a.action if a.cmd == "apply" else a.cmd
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo):
        say("need --repo OWNER/REPO")
        return 2
    try:
        (ensure if action == "ensure" else cleanup)(api, a.repo, a.branch, a.dry_run, say)
    except (ValueError, RuntimeError) as e:
        say("error: " + str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

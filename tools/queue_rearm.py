"""Tool for capped auto-re-arm of pull requests evicted from a release merge queue (letter 7812).

A pull request armed for auto-merge can be dropped from the merge queue and
then sit idle for a long time with green CI. This tool looks at the open pull
requests of one repo and, for each one that was evicted for a reason that is
not about its code, arms auto-merge again, at most --max times per
(pull request, head sha).

Precision-biased: re-arm only on positive evidence of a transient, non-code
eviction. A missed re-arm (false negative) costs idle time that a desk can
still fix by hand. A wrong re-arm (false positive) puts a broken or
deliberately held pull request back into the queue, where it can fail the
batch ahead of it. So every unclear case is skipped and printed with its
reason for the owning desk:

- the base branch must be release/X.Y.Z, never main or anything else;
- the pull request must be open, not a draft, not queued, not armed, not held
  by queue_batch.py (queue-hold) and not opted out (no-auto-merge);
- it must merge cleanly (mergeStateStatus CLEAN, or UNSTABLE from a
  non-required check);
- the last queue event must be a removal with reason checks_timed_out, and
  GitHub's merge queue must be the one that removed it. failed_checks,
  merge_conflict, invalid_merge_commit, manual and any unknown reason stop;
- the head sha must not have moved since the removal;
- ci_gate must be success on the current head sha;
- no open fold pull request (release/X.Y.Z into main) may exist;
- the count of earlier re-arm comments for this head sha must be below --max
  (default 2, never above 2). At the cap the tool comments once to hand the
  pull request to its owning desk.

Every re-arm posts a marker comment "queue-rearm: re-armed <n>/<max> at
<head sha>", so the count survives across runs and a new head sha starts a
new count. Default is a dry run that prints the plan as JSON. --apply makes
the changes. It never merges, force-pushes, or edits a branch.

    python3 tools/queue_rearm.py --repo OWNER/NAME [--pr N] [--max 2] [--apply]

Needs gh (logged in) with pull request write for --apply.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Callable, Sequence

MAX_REARMS = 2
TRANSIENT_REASONS = frozenset({"checks_timed_out"})
QUEUE_BOT = "github-merge-queue"
OPT_OUT_LABELS = frozenset({"no-auto-merge", "queue-hold"})
MERGEABLE_STATES = frozenset({"CLEAN", "UNSTABLE"})
GATE_CHECK = "ci_gate"
MARK = "queue-rearm: re-armed"
CAP_MARK = "queue-rearm: cap reached"
RELEASE_BASE_RE = re.compile(r"^release/\d+\.\d+\.\d+$")

Runner = Callable[[Sequence[str]], "tuple[int, str]"]

_FIELDS = """
number state isDraft headRefOid mergeStateStatus
baseRefName headRefName
autoMergeRequest { enabledAt }
mergeQueueEntry { position }
labels(first: 30) { nodes { name } }
comments(last: 100) { nodes { body } }
timelineItems(last: 100, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT,
    ADDED_TO_MERGE_QUEUE_EVENT, HEAD_REF_FORCE_PUSHED_EVENT, PULL_REQUEST_COMMIT]) {
  nodes {
    __typename
    ... on RemovedFromMergeQueueEvent { createdAt reason actor { login } }
    ... on AddedToMergeQueueEvent { createdAt }
    ... on HeadRefForcePushedEvent { createdAt }
    ... on PullRequestCommit { commit { committedDate } }
  }
}
"""

_LIST = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100) { nodes { %s } }
  }
}
""" % _FIELDS

# The number is an int from argparse, written into the query text so the
# query needs no typed variable.
_ONE = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { pullRequest(number: %d) { %s } }
}
"""

_FOLDS = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, baseRefName: "main", first: 100) {
      nodes { headRefName }
    }
  }
}
"""


def run_cmd(argv: Sequence[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    except OSError as e:
        return 127, str(e)
    return p.returncode, p.stdout


def _graphql(repo: str, query: str, run: Runner, **vars_: object) -> dict:
    owner, _, name = repo.partition("/")
    argv = ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}"]
    for k, v in vars_.items():
        argv += ["-F", f"{k}={v}"]
    rc, out = run(argv)
    if rc != 0:
        raise RuntimeError("gh could not read pull requests")
    data = json.loads(out)
    if data.get("errors") or not data.get("data", {}).get("repository"):
        raise RuntimeError("gh returned no repository data")
    return data["data"]["repository"]


def _event_time(node: dict) -> str:
    if node.get("__typename") == "PullRequestCommit":
        return (node.get("commit") or {}).get("committedDate") or ""
    return node.get("createdAt") or ""


def normalize(n: dict) -> dict:
    """One pull request as the decision function reads it."""
    events = [e for e in (n.get("timelineItems") or {}).get("nodes") or [] if e]
    queue = [e for e in events if e.get("__typename") in
             ("RemovedFromMergeQueueEvent", "AddedToMergeQueueEvent")]
    last = max(queue, key=_event_time) if queue else None
    removed = last if last and last.get("__typename") == "RemovedFromMergeQueueEvent" else None
    moved_after = False
    if removed:
        at = _event_time(removed)
        moved_after = any(
            e.get("__typename") in ("HeadRefForcePushedEvent", "PullRequestCommit")
            and _event_time(e) > at for e in events)
    sha = n.get("headRefOid") or ""
    bodies = [c.get("body") or "" for c in (n.get("comments") or {}).get("nodes") or []]
    return {
        "number": int(n["number"]),
        "state": n.get("state") or "",
        "draft": bool(n.get("isDraft")),
        "sha": sha,
        "merge_state": n.get("mergeStateStatus") or "UNKNOWN",
        "base": n.get("baseRefName") or "",
        "armed": n.get("autoMergeRequest") is not None,
        "queued": n.get("mergeQueueEntry") is not None,
        "labels": sorted(x["name"] for x in (n.get("labels") or {}).get("nodes") or []),
        "removed_reason": (removed.get("reason") or "unknown") if removed else None,
        "removed_by": ((removed.get("actor") or {}).get("login") or "") if removed else "",
        "head_moved_after_removal": moved_after,
        "rearms": sum(1 for b in bodies if b.startswith(MARK) and b.rstrip().endswith(sha)),
        "cap_noted": any(b.startswith(CAP_MARK) and b.rstrip().endswith(sha) for b in bodies),
    }


def list_prs(repo: str, run: Runner, pr: int | None = None) -> list[dict]:
    if pr is not None:
        node = _graphql(repo, _ONE % (int(pr), _FIELDS), run).get("pullRequest")
        return [normalize(node)] if node else []
    nodes = _graphql(repo, _LIST, run)["pullRequests"]["nodes"]
    return sorted((normalize(n) for n in nodes), key=lambda p: p["number"])


def open_folds(repo: str, run: Runner) -> set[str]:
    """Return head branches of open pull requests into main (a fold freezes its release branch)."""
    nodes = _graphql(repo, _FOLDS, run)["pullRequests"]["nodes"]
    return {n["headRefName"] for n in nodes}


def gate_green(repo: str, sha: str, run: Runner) -> bool:
    """True only when the newest ci_gate check run on sha completed with success."""
    rc, out = run(["gh", "api", f"repos/{repo}/commits/{sha}/check-runs?check_name={GATE_CHECK}&per_page=100"])
    if rc != 0:
        return False
    try:
        runs = [r for r in json.loads(out).get("check_runs", []) if r.get("name") == GATE_CHECK]
    except (ValueError, AttributeError):
        return False
    if not runs:
        return False
    newest = max(runs, key=lambda r: r.get("started_at") or "")
    return newest.get("status") == "completed" and newest.get("conclusion") == "success"


def decide(p: dict, folds: set[str], limit: int, green: Callable[[str], bool]) -> tuple[str, str]:
    """(action, why). action is rearm, capped or skip. green is asked only when every other check passed."""
    if p["state"] != "OPEN":
        return "skip", "not open"
    if not RELEASE_BASE_RE.match(p["base"]):
        return "skip", f"base {p['base']} is not release/X.Y.Z"
    if p["draft"]:
        return "skip", "draft"
    if p["queued"]:
        return "skip", "in the merge queue"
    if p["armed"]:
        return "skip", "auto-merge already armed"
    held = sorted(OPT_OUT_LABELS & set(p["labels"]))
    if held:
        return "skip", f"label {held[0]}"
    if p["base"] in folds:
        return "skip", f"fold pull request from {p['base']} into main is open"
    if p["merge_state"] not in MERGEABLE_STATES:
        return "skip", f"merge state {p['merge_state']}"
    if p["removed_reason"] is None:
        return "skip", "not removed from the merge queue"
    if p["removed_reason"] not in TRANSIENT_REASONS:
        return "skip", f"removal reason {p['removed_reason']} is not transient"
    if p["removed_by"].removesuffix("[bot]") != QUEUE_BOT:
        return "skip", "removal was not made by the merge queue"
    if p["head_moved_after_removal"]:
        return "skip", "head moved since the removal"
    if not green(p["sha"]):
        return "skip", f"{GATE_CHECK} is not success on the head sha"
    if p["rearms"] >= limit:
        return "capped", f"{p['rearms']} re-arms already on this head sha (cap {limit})"
    return "rearm", f"transient removal {p['removed_reason']}; re-arm {p['rearms'] + 1}/{limit}"


def plan(prs: list[dict], folds: set[str], limit: int, repo: str, run: Runner) -> list[dict]:
    out = []
    cache: dict[str, bool] = {}

    def green(sha: str) -> bool:
        if sha not in cache:
            cache[sha] = gate_green(repo, sha, run)
        return cache[sha]

    for p in prs:
        action, why = decide(p, folds, limit, green)
        out.append({"number": p["number"], "sha": p["sha"], "base": p["base"],
                    "action": action, "why": why, "rearms": p["rearms"]})
    return out


def apply(rows: list[dict], prs: list[dict], repo: str, limit: int, run: Runner) -> list[str]:
    """Make the plan true. Returns the steps that failed."""
    by = {p["number"]: p for p in prs}
    failed: list[str] = []
    for row in rows:
        n, sha = row["number"], row["sha"]
        if row["action"] == "rearm":
            rc, _ = run(["gh", "pr", "merge", str(n), "-R", repo, "--auto"])
            if rc != 0:
                failed.append(f"arm #{n}")
                continue
            body = f"{MARK} {row['rearms'] + 1}/{limit} at {sha}"
            rc, _ = run(["gh", "pr", "comment", str(n), "-R", repo, "--body", body])
            if rc != 0:
                failed.append(f"comment #{n}")
        elif row["action"] == "capped" and not by[n]["cap_noted"]:
            body = (f"{CAP_MARK} after {by[n]['rearms']} re-arms; "
                    f"left for the owning desk to check and arm by hand, at {sha}")
            rc, _ = run(["gh", "pr", "comment", str(n), "-R", repo, "--body", body])
            if rc != 0:
                failed.append(f"comment #{n}")
    return failed


def main(argv: Sequence[str] | None = None, run: Runner = run_cmd) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True, help="OWNER/NAME")
    ap.add_argument("--pr", type=int, help="check one pull request only")
    ap.add_argument("--max", type=int, default=MAX_REARMS, dest="limit",
                    help=f"most re-arms per pull request and head sha (default and ceiling {MAX_REARMS})")
    ap.add_argument("--apply", action="store_true", help="arm and comment; default is a dry run")
    a = ap.parse_args(argv)
    if not 1 <= a.limit <= MAX_REARMS:
        ap.error(f"--max must be 1 or {MAX_REARMS}")
    try:
        prs = list_prs(a.repo, run, a.pr)
        folds = open_folds(a.repo, run)
        rows = plan(prs, folds, a.limit, a.repo, run)
    except (RuntimeError, ValueError, KeyError, TypeError) as e:
        print(f"queue_rearm: {e}", file=sys.stderr)
        return 2
    result: dict = {"repo": a.repo, "max": a.limit, "applied": False, "pull_requests": rows}
    if a.apply:
        result["failed"] = apply(rows, prs, a.repo, a.limit, run)
        result["applied"] = True
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())

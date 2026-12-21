#!/usr/bin/env python3
"""reuse_pass: skip a test job only when an identical run already passed.

Shared by every si4ai repo (the composite actions reuse-pass and reuse-key call
it); a repo keeps no copy. Two modes, standard library only, read-only GitHub API use:

  python3 tools/reuse_pass.py --key JOB      print `key=<fingerprint>` for GITHUB_OUTPUT
  python3 tools/reuse_pass.py --jobs "A B"   write `keys=<json>` and `passed=<json>` to GITHUB_OUTPUT
                                             (keys lets the gate prove a skip again: gate_plan judge)

A job records its fingerprint in the name of a step (`reuse-key ...`, set
from --key), which the jobs API shows. The lookup recomputes the
fingerprint for the current run and skips a job only when an earlier
check run of that name on a candidate commit (the head, or a commit of this
pull request with the head's tree) is the newest conclusive result, is a success, and its recorded key equals
the current one. The fingerprint is: the job name, runner OS and arch,
runner image, Python version, the tree of the tested checkout (for a pull
request, GitHub's merge of head and base), the blob of the workflow file,
a hash of the lock files, and the pull request base sha. Any code change
changes the tree, so only an exact match skips.

Never skips (the policy, tested): pull_request_target, workflow_dispatch,
schedule, a pull_request whose base is main, or a pull request from a fork.
pull_request (onto a non-main branch), merge_group, and push (including v*
release tags) may reuse an earlier pass on the exact same tree fingerprint.
The earlier run is checked through the API, never a cache or artifact: it
must be a run in this repository, from this repository's own branch, with
event pull_request, merge_group or push (never pull_request_target), and its
job must be a success with the matching key step.

"Newest conclusive": success, failure and timed_out decide; cancelled,
skipped and unfinished runs are ignored. A newer failure overrides an older
pass; a newer cancelled or skipped run does not hide it.

Never silent: a rate limit or any API error exits 1 with the reason (and
the reset time for a rate limit). Nothing here waits or retries.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

API = "https://api.github.com"
EVENT = "pull_request"
TREE_EVENTS = ("merge_group", "push")
ALLOWED_EVENTS = (EVENT, *TREE_EVENTS)
CONCLUSIVE = ("success", "failure", "timed_out")
KEY_PREFIX = "reuse-key v1 "
PAGE = 100
MAX_PAGES = 5
MAX_PARENTS = 3
DETAILS = re.compile(r"/actions/runs/(\d+)/job/(\d+)")


class ApiError(Exception):
    """A failed GitHub API call; the message says why."""


class RateLimited(ApiError):
    """A GitHub API rate limit; the message carries the reset time."""


def _header(exc: urllib.error.HTTPError, name: str) -> str:
    try:
        return str(exc.headers.get(name) or "").strip()
    except Exception:  # noqa: BLE001 - odd header containers
        return ""


def reset_text(exc: urllib.error.HTTPError, now: Callable[[], float] = time.time) -> str:
    """'resets at HH:MM:SS UTC (in Ns), HH:MM:SS PT' from the response headers."""
    reset, after = _header(exc, "x-ratelimit-reset"), _header(exc, "retry-after")
    try:
        at = float(reset) if reset else now() + float(after) if after else None
    except ValueError:
        at = None
    if at is None:
        return "no reset time sent"
    text = "resets at %s UTC (in %ds)" % (time.strftime("%H:%M:%S", time.gmtime(at)), max(0, int(at - now())))
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        text += ", %s PT" % datetime.fromtimestamp(at, ZoneInfo("America/Los_Angeles")).strftime("%H:%M:%S")
    except Exception:  # noqa: BLE001 - a runner with no zone data prints UTC only
        pass
    return text


def http_fetch(path: str, token: str) -> object:
    req = urllib.request.Request(
        API + path,
        headers={"Authorization": f"Bearer {token}", "accept": "application/vnd.github+json",
                 "User-Agent": "si4ai-reuse-pass"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = " ".join(exc.read().decode("utf-8", "replace").split())[:200]
        except Exception:  # noqa: BLE001 - the body is only for the log
            pass
        limited = exc.code == 429 or (
            exc.code == 403
            and (_header(exc, "x-ratelimit-remaining") == "0" or bool(_header(exc, "retry-after"))
                 or "rate limit" in body.lower())
        )
        if limited:
            raise RateLimited("GitHub API rate limit, %s (status %d)" % (reset_text(exc), exc.code)) from exc
        raise ApiError("GitHub API error: status %d on %s: %s" % (exc.code, path.split("?")[0], body)) from exc
    except urllib.error.URLError as exc:
        raise ApiError("GitHub API unreachable: %s" % exc.reason) from exc


# ---- the fingerprint -------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return out.stdout.strip()


def lock_hash(root: Path, lock_glob: str) -> str:
    """sha256 over the names and bytes of every file the glob matches; '' when none match."""
    files = sorted(p for p in root.glob(lock_glob) if p.is_file())
    if not files:
        return ""
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def components(env: dict[str, str], root: Path, workflow: str, lock_glob: str) -> dict[str, str]:
    """What must be equal for a pass to count. An empty value makes the key unusable."""
    event = env.get("EVENT_NAME", "")
    base = env.get("PR_BASE_SHA", "")
    if not base and event in TREE_EVENTS:
        base = "none"
    return {
        "os": "%s-%s" % (env.get("RUNNER_OS", ""), env.get("RUNNER_ARCH", "")),
        "image": "%s-%s" % (env.get("ImageOS", ""), env.get("ImageVersion", "")),
        "py": platform.python_version(),
        "tree": _git(root, "rev-parse", "HEAD^{tree}"),
        "wf": _git(root, "rev-parse", "HEAD:" + workflow),
        "lock": lock_hash(root, lock_glob),
        "base": base,
    }


def key_for(job: str, comps: dict[str, str]) -> str:
    """The step name a job records and the lookup compares; '' when a part is missing."""
    if not job or any(not v or v == "-" for v in comps.values()):
        return ""
    return KEY_PREFIX + " ".join(["job=" + job] + ["%s=%s" % (k, comps[k]) for k in sorted(comps)])


# ---- the policy ------------------------------------------------------------

def refusal(env: dict[str, str], never_base: str = "main") -> str:
    """Why this run may never skip anything, or '' when skipping is allowed."""
    event = env.get("EVENT_NAME", "")
    if event in TREE_EVENTS:
        return ""
    if event != EVENT:
        return "event %s never skips (only %s do)" % (event or "none", ", ".join(ALLOWED_EVENTS))
    if env.get("PR_BASE_REF", "") in ("", never_base):
        return "a pull request onto %s runs every job fresh" % (env.get("PR_BASE_REF") or "an unknown base")
    if env.get("PR_HEAD_REPO", "") != env.get("GITHUB_REPOSITORY", "x"):
        return "a pull request from a fork runs every job fresh"
    return ""


# ---- the lookup ------------------------------------------------------------

def _tree_from_keys(keys: dict[str, str]) -> str:
    """extract the tree=<sha> component from any non-empty fingerprint key."""
    for key in keys.values():
        for part in (key or "").split():
            if part.startswith("tree=") and len(part) > 5:
                return part[5:]
    return ""


def candidates(fetch: Callable[[str], object], repo: str, pr: str, head: str, tree: str = "") -> list[str]:
    """Commits whose check runs are searched for an earlier pass on the same tree.

    With a pull request number: the head, plus this pull request's commits with
    its tree (one call per 100 pull request commits). Without a pull request
    number (merge_group, push, tag): the head, plus recent same-repo workflow
    run commits whose head_commit.tree_id matches tree. Whether a run counts is
    always decided by the full fingerprint in verify()."""
    if pr:
        commits: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            batch = list(fetch(f"/repos/{repo}/pulls/{pr}/commits?per_page={PAGE}&page={page}"))
            commits.extend(batch)
            if len(batch) < PAGE:
                break
        trees = {c["sha"]: c["commit"]["tree"]["sha"] for c in commits}
        same = [sha for sha in reversed(list(trees)) if head in trees and trees[sha] == trees[head] and sha != head]
        return [head] + same
    shas = [head]
    if not tree:
        return shas
    data = fetch(f"/repos/{repo}/actions/runs?per_page={PAGE}")
    for run in (data.get("workflow_runs") or []) if isinstance(data, dict) else []:
        if (run.get("repository") or {}).get("full_name") != repo:
            continue
        if (run.get("head_repository") or {}).get("full_name") != repo:
            continue
        if run.get("event") not in ALLOWED_EVENTS:
            continue
        if (run.get("head_commit") or {}).get("tree_id") != tree:
            continue
        sha = str(run.get("head_sha") or "")
        if sha and sha not in shas:
            shas.append(sha)
    return shas


def check_runs(fetch: Callable[[str], object], repo: str, sha: str) -> tuple[list[dict], bool]:
    """Every attempt of every check run on a sha (filter=all), and whether the list was cut off."""
    runs: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        data = fetch(f"/repos/{repo}/commits/{sha}/check-runs?filter=all&per_page={PAGE}&page={page}")
        batch = list(data.get("check_runs") or [])
        runs.extend(batch)
        if len(batch) < PAGE or len(runs) >= int(data.get("total_count") or 0):
            return runs, False
    return runs, True


def newest_conclusive(runs: list[dict], job: str) -> dict | None:
    rows = [r for r in runs if r.get("name") == job and r.get("status") == "completed"
            and (r.get("conclusion") or "") in CONCLUSIVE]
    if not rows:
        return None
    return max(rows, key=lambda r: (r.get("completed_at") or "", int(r.get("id") or 0)))


def verify(fetch: Callable[[str], object], repo: str, run: dict, key: str, workflow: str,
           seen: dict[str, dict]) -> str:
    """'' when the earlier job really is this repo's own passing run with this key, else why not."""
    m = DETAILS.search(run.get("details_url") or "")
    if not m:
        return "check run has no workflow job link"
    run_id, job_id = m.group(1), m.group(2)
    if run_id not in seen:
        seen[run_id] = fetch(f"/repos/{repo}/actions/runs/{run_id}")
    wr = seen[run_id]
    if (wr.get("repository") or {}).get("full_name") != repo or \
            (wr.get("head_repository") or {}).get("full_name") != repo:
        return "earlier run is not from this repository's own branch"
    if wr.get("event") not in ALLOWED_EVENTS:
        return "earlier run event is %s, not in %s" % (wr.get("event"), ", ".join(ALLOWED_EVENTS))
    if not str(wr.get("path") or "").startswith(workflow):
        return "earlier run is another workflow"
    job = fetch(f"/repos/{repo}/actions/jobs/{job_id}")
    if job.get("conclusion") != "success":
        return "earlier job conclusion is %s" % job.get("conclusion")
    steps = [s for s in job.get("steps") or [] if s.get("name") == key and s.get("conclusion") == "success"]
    if not steps:
        return "earlier job recorded a different key (code, workflow, lock, runner or python differ)"
    return ""


def find(
    fetch: Callable[[str], object],
    repo: str,
    pr: str,
    head: str,
    jobs: list[str],
    keys: dict[str, str],
    workflow: str,
    log: Callable[[str], None] = print,
) -> dict[str, dict | None]:
    """job -> the earlier passing check run, or None."""
    out: dict[str, dict | None] = {j: None for j in jobs}
    why: dict[str, str] = {}
    pool: list[dict] = []
    cut = False
    for sha in candidates(fetch, repo, pr, head, tree=_tree_from_keys(keys)):
        runs, more_cut = check_runs(fetch, repo, sha)
        pool.extend(runs)
        cut = cut or more_cut
    seen: dict[str, dict] = {}
    for job in jobs:
        if not keys.get(job):
            why[job] = "no usable key (a fingerprint part is empty)"
            continue
        run = newest_conclusive(pool, job)
        if run is None:
            why[job] = "no earlier conclusive run on this tree in this pull request"
        elif run["conclusion"] != "success":
            why[job] = "newest conclusive run is %s: %s" % (run["conclusion"], run.get("html_url"))
        else:
            bad = verify(fetch, repo, run, keys[job], workflow, seen)
            if bad:
                why[job] = bad
            else:
                out[job] = run
    if cut:
        log("reuse: more than %d check runs on a candidate; nothing is reused" % (PAGE * MAX_PAGES))
        out = {j: None for j in jobs}
        why = {j: "check run list too long" for j in jobs}
    for job in jobs:
        run = out[job]
        if run:
            log("reuse: %s passed earlier on the same fingerprint: %s" % (job, run.get("html_url")))
        else:
            log("reuse: %s runs: %s" % (job, why.get(job, "no earlier pass")))
    return out


def main(argv: list[str] | None = None, env: dict[str, str] | None = None,
         fetch: Callable[[str], object] | None = None, root: Path | None = None) -> int:
    env = dict(os.environ) if env is None else env
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", metavar="JOB", help="print the fingerprint key for JOB")
    ap.add_argument("--jobs", default="", help="space-separated job names to look up")
    ap.add_argument("--workflow", default=".github/workflows/ci.yml")
    ap.add_argument("--lock-glob", default="tools/ci-lock/*.txt")
    ap.add_argument("--never-base", default="main", help="a pull request onto this branch never skips")
    args = ap.parse_args(argv)
    root = root or Path.cwd()
    out_path = env.get("GITHUB_OUTPUT")

    def emit(name: str, value: str) -> None:
        print("%s=%s" % (name, value))
        if out_path:
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write("%s=%s\n" % (name, value))

    if args.key:
        emit("key", key_for(args.key, components(env, root, args.workflow, args.lock_glob)))
        return 0
    jobs = args.jobs.split()
    if not jobs:
        print("reuse: --jobs or --key is required", file=sys.stderr)
        return 2
    no = refusal(env, args.never_base)
    if no:
        print("reuse: " + no + "; every job runs")
        emit("keys", "{}")
        emit("passed", json.dumps({j: "" for j in jobs}, sort_keys=True, separators=(",", ":")))
        return 0
    repo, head, token = env.get("GITHUB_REPOSITORY", ""), env.get("HEAD_SHA", ""), env.get("GH_TOKEN", "")
    pr = env.get("PR_NUMBER", "")
    if not (repo and head and (token or fetch)):
        print("reuse: GITHUB_REPOSITORY, HEAD_SHA and GH_TOKEN are required", file=sys.stderr)
        return 2
    if env.get("EVENT_NAME", "") == EVENT and not pr:
        print("reuse: PR_NUMBER is required for pull_request", file=sys.stderr)
        return 2
    get = fetch or (lambda path: http_fetch(path, token))
    comps = components(env, root, args.workflow, args.lock_glob)
    keys = {j: key_for(j, comps) for j in jobs}
    emit("keys", json.dumps(keys, sort_keys=True, separators=(",", ":")))
    try:
        found = find(get, repo, env.get("PR_NUMBER", ""), head, jobs, keys, args.workflow)
    except ApiError as exc:
        print("reuse failed: %s" % exc)
        return 1
    passed = {j: (r.get("html_url") if r else "") for j, r in found.items()}
    emit("passed", json.dumps(passed, sort_keys=True, separators=(",", ":")))
    if env.get("GITHUB_STEP_SUMMARY"):
        lines = ["### Reused passes", "", "| job | result |", "| --- | --- |"]
        lines += ["| %s | %s |" % (j, "skipped, passed earlier: " + u if u else "runs") for j, u in passed.items()]
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

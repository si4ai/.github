#!/usr/bin/env python3
"""gh_helper: compact GitHub helpers behind the si4ai CLI (stdlib only).

  si4ai ci wait [<pr|run|url>]      poll CI silently until it finishes, then summarize
  si4ai pr status [<pr|url>]        one compact PR summary instead of gh pr view/checks dumps
  si4ai ci bump-pin <sha>           bump the si4ai/.github pin across workflow files

All three share one gh runner, one repo/PR/run resolver, one Markdown/JSON
formatter, and one actionable error format. Default output is compact Markdown;
pass --format json for scripts. Every error names the fix, so one retry is enough.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import check_pins  # noqa: E402
import ci_triage  # noqa: E402

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_URL_RE = re.compile(r"^(?:https?://)?[^/\s]+/([^/\s]+/[^/\s]+)/pull/(\d+)(?:[/?#].*)?$")
RUN_URL_RE = re.compile(r"^(?:https?://)?[^/\s]+/([^/\s]+/[^/\s]+)/actions/runs/(\d+)(?:[/?#].*)?$")
FAIL_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure", "cancelled", "stale"}
OK_CONCLUSIONS = {"success", "neutral"}
SKIP_CONCLUSIONS = {"skipped"}


class HelperError(Exception):
    """An actionable failure; exit code 2 unless .code says otherwise."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def clean(text: str, limit: int = 300) -> str:
    return ci_triage.short(ci_triage.redact(ci_triage.strip_ansi(str(text))), limit)


class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise HelperError(f"{message}. Run '{self.prog} --help' for usage and examples.")


# ---------------------------------------------------------------- gh runner

def gh_argv() -> list[str]:
    """Command prefix for gh. On Windows a gh.cmd or gh.bat shim needs cmd.exe."""
    exe = shutil.which("gh")
    if exe and os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", exe]
    return [exe or "gh"]


def gh(args: list[str], cwd: Path | None = None, timeout: int = 120, ok_fail: bool = False):
    """Run gh and return (returncode, stdout, stderr); raise an actionable error on failure."""
    try:
        p = subprocess.run([*gh_argv(), *args], capture_output=True, check=False, timeout=timeout,
                           cwd=str(cwd) if cwd else None)
    except FileNotFoundError as exc:
        raise HelperError("gh (GitHub CLI) is not installed or not on PATH. Install it from "
                          "https://cli.github.com and set GH_TOKEN, then retry.") from exc
    except subprocess.TimeoutExpired as exc:
        raise HelperError(f"gh {' '.join(args[:2])} timed out after {timeout}s. Check network "
                          "access and retry the same command.") from exc
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    if p.returncode and not ok_fail:
        raise gh_error(args, p.returncode, err or out)
    return p.returncode, out, err


def gh_error(args: list[str], code: int, text: str) -> HelperError:
    low = text.lower()
    where = "gh " + " ".join(a for a in args[:3] if not a.startswith("-"))
    detail = clean(text, 180)
    if any(s in low for s in ("gh auth login", "not logged in", "authentication", "bad credentials",
                              "http 401", "requires authentication")):
        return HelperError(f"{where}: GitHub authentication failed ({detail}). Set GH_TOKEN to a "
                           "token with repo access (or run 'gh auth login'), then retry the same command.")
    if "rate limit" in low or "http 403" in low:
        return HelperError(f"{where}: access denied or rate limited ({detail}). Check that GH_TOKEN "
                           "can access this repository, or wait for the rate limit to reset, then retry.")
    if "http 404" in low or "not found" in low or "could not resolve" in low:
        return HelperError(f"{where}: not found ({detail}). Check the number/SHA and "
                           "--repo OWNER/REPO (for example --repo si4ai/.github).")
    return HelperError(f"{where} failed (exit {code}): {detail}. Fix the cause above and retry.")


def api_argv(path: str) -> list[str]:
    """gh api arguments; query strings move to -f fields so no argument holds '&'.

    cmd.exe splits .cmd shim arguments on &, and quoting is unreliable there.
    """
    if "?" not in path:
        return ["api", path]
    base, query = path.split("?", 1)
    argv = ["api", "-X", "GET", base]
    for pair in query.split("&"):
        if pair:
            argv += ["-f", pair]
    return argv


def api(path: str, ok_404: bool = False):
    code, out, err = gh(api_argv(path), ok_fail=ok_404)
    if code:
        if ok_404 and ("404" in err or "not found" in err.lower()):
            return None
        raise gh_error(["api", path], code, err or out)
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise HelperError(f"GitHub returned invalid JSON for {path}. Retry; if it repeats, run "
                          "'gh auth status' to check authentication.") from exc


def api_pages(path: str, key: str) -> list:
    out: list = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        data = api(f"{path}{sep}per_page=100&page={page}") or {}
        items = data.get(key) or []
        out.extend(items)
        if len(items) < 100:
            return out
        page += 1


def git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise HelperError("git is not installed or not on PATH. Install git and retry.") from exc
    if check and p.returncode:
        raise HelperError(f"git {' '.join(args[:2])} failed in {cwd.name}: {clean(p.stderr, 240)}. "
                          "Fix the git error above and retry.")
    return p


# ---------------------------------------------------------------- resolvers

def infer_repo(explicit: str | None, cwd: Path | None = None) -> str:
    if explicit:
        if not REPO_RE.match(explicit):
            raise HelperError(f"--repo must be OWNER/REPO, got {clean(explicit, 80)!r}. "
                              "Example: --repo si4ai/.github")
        return explicit
    args = ["repo", "view", "--json", "nameWithOwner"]
    code, out, err = gh(args, cwd=cwd, ok_fail=True)
    if code:
        if any(s in (err + out).lower() for s in ("auth", "logged")):
            raise gh_error(args, code, err or out)
        raise HelperError("could not infer the repository from the current directory. Pass "
                          "--repo OWNER/REPO (for example --repo si4ai/.github), or run inside a "
                          "checkout whose git remote points at GitHub.")
    try:
        return json.loads(out)["nameWithOwner"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise HelperError("could not read the repository name. Pass --repo OWNER/REPO.") from exc


def split_url(target: str) -> tuple[str | None, str | None, str | None]:
    """(kind, repo, number) for a PR or run URL; (None, None, None) otherwise."""
    m = PR_URL_RE.match(target)
    if m:
        return "pr", m.group(1), m.group(2)
    m = RUN_URL_RE.match(target)
    if m:
        return "run", m.group(1), m.group(2)
    return None, None, None


def current_branch_pr(repo: str, prog: str) -> str:
    p = git(["branch", "--show-current"], Path.cwd(), check=False)
    branch = p.stdout.strip()
    if not branch:
        raise HelperError(f"no target given and the current branch is unknown. Pass a PR number: "
                          f"{prog} <pr> --repo {repo}")
    q = urlencode({"head": f"{repo.split('/')[0]}:{branch}", "state": "open"})
    prs = api(f"repos/{repo}/pulls?{q}") or []
    if not prs:
        raise HelperError(f"no open PR found for the current branch {branch!r} in {repo}. Pass a PR "
                          f"number or URL: {prog} <pr> --repo {repo}")
    return str(prs[0]["number"])


def resolve_wait_target(target: str | None, kind: str | None, repo_flag: str | None,
                        prog: str) -> tuple[str, str, str]:
    """Return (kind 'pr'|'run', repo, number)."""
    url_repo = None
    if target:
        ukind, urepo, unum = split_url(target)
        if ukind:
            if kind and kind != ukind:
                raise HelperError(f"{target} is a {ukind.upper()} URL, but --{kind} was given. "
                                  f"Drop --{kind}, or pass --{ukind}.")
            kind, url_repo, target = ukind, urepo, unum
        elif target.startswith("#"):
            target = target[1:]
        if not re.fullmatch(r"[1-9]\d*", target or ""):
            raise HelperError(f"target {clean(target, 80)!r} is not a PR number, run id, PR URL, or "
                              f"run URL. Try: {prog} 42 ; {prog} --run 53057920890 ; "
                              f"{prog} https://github.com/si4ai/.github/pull/42")
    repo = infer_repo(repo_flag or url_repo)
    if repo_flag and url_repo and repo_flag != url_repo:
        raise HelperError(f"--repo {repo_flag} disagrees with the repository in the URL ({url_repo}). "
                          "Drop --repo or fix it.")
    if not target:
        if kind == "run":
            raise HelperError(f"--run needs a run id. Example: {prog} --run 53057920890 --repo {repo}")
        return "pr", repo, current_branch_pr(repo, prog)
    if kind:
        return kind, repo, target
    # Auto-detect: a number that is a PR is a PR; otherwise try it as a run id.
    if api(f"repos/{repo}/pulls/{target}", ok_404=True) is not None:
        return "pr", repo, target
    if api(f"repos/{repo}/actions/runs/{target}", ok_404=True) is not None:
        return "run", repo, target
    raise HelperError(f"{target} is neither a pull request nor a workflow run in {repo}. Check the "
                      f"number and --repo, or list runs with: gh run list --repo {repo} --limit 5")


# ---------------------------------------------------------------- formatting

def add_format(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--format", choices=("md", "json"), default="md",
                   help="output format: md (default, compact Markdown for agents) or json (scripts)")
    g.add_argument("--json", action="store_true", help="same as --format json")


def fmt_of(args) -> str:
    return "json" if getattr(args, "json", False) or args.format == "json" else "md"


def emit(report: dict, markdown: str, fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(report, ensure_ascii=True, separators=(",", ":")))
    else:
        print(markdown)


def fail(prog: str, exc: HelperError, fmt: str) -> int:
    msg = clean(str(exc), 1500)
    if fmt == "json":
        print(json.dumps({"ok": False, "error": msg, "exit": exc.code}, ensure_ascii=True))
    print(f"{prog}: {msg}", file=sys.stderr)
    return exc.code


def requested_format(argv: list[str]) -> str:
    for i, a in enumerate(argv):
        if a == "--json" or a == "--format=json" or (a == "--format" and argv[i + 1:i + 2] == ["json"]):
            return "json"
    return "md"


def dur(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


# ---------------------------------------------------------------- ci wait

WAIT_HELP_EPILOG = """intent:
  Wait for GitHub Actions to finish without spending agent turns on polling.
  Polls silently inside one process (backoff from --interval up to 60s), then
  prints one compact summary. On failure it appends the 'si4ai ci triage'
  excerpt, so the root-cause lines arrive in the same call.

when to use:
  After pushing a PR or dispatching a workflow, instead of looping over
  'gh pr checks', 'gh run view', or 'gh run watch'.

target:
  A PR number, PR URL, run id, or run URL. A bare number is a PR if that PR
  exists in the repo, otherwise a workflow run id. Use --pr or --run to force
  one. With no target, waits on the open PR of the current branch.
  For a PR, waits until every workflow run on the PR head SHA has completed
  (and at least one run exists).

flags and defaults:
  --repo OWNER/REPO   default: inferred from the current git remote
  --interval SECONDS  first poll delay, default 15
  --timeout SECONDS   give up after this long, default 3600
  --no-triage         do not append the triage excerpt on failure
  --format md|json    md (default) or json; --json is the same as --format json

examples:
  si4ai ci wait 42
  si4ai ci wait https://github.com/si4ai/.github/pull/42 --timeout 1800
  si4ai ci wait --run 53057920890 --repo si4ai/the-mill --format json

exit codes:
  0 = all checks passed (skipped/neutral count as not failed)
  1 = at least one check or job failed, was cancelled, or timed out
  2 = bad arguments, missing gh or auth, or target not found
  3 = --timeout reached while checks were still pending
"""


def wait_parser() -> Parser:
    p = Parser(prog="si4ai ci wait",
               description="Poll a PR's checks or one workflow run silently until done, then print "
                           "a compact summary (with a triage excerpt on failure).",
               epilog=WAIT_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
               allow_abbrev=False)
    p.add_argument("target", nargs="?", help="PR number, run id, PR URL, or run URL; default: current branch's PR")
    k = p.add_mutually_exclusive_group()
    k.add_argument("--pr", action="store_true", help="treat the target as a pull request")
    k.add_argument("--run", action="store_true", help="treat the target as a workflow run id")
    p.add_argument("--repo", metavar="OWNER/REPO", help="repository; default: inferred from the git remote")
    p.add_argument("--interval", type=float, default=15.0, metavar="SECONDS",
                   help="first poll delay in seconds (default 15; backs off up to 60)")
    p.add_argument("--timeout", type=float, default=3600.0, metavar="SECONDS",
                   help="stop waiting after this many seconds (default 3600)")
    p.add_argument("--no-triage", action="store_true", help="skip the triage excerpt on failure")
    add_format(p)
    return p


def classify_run(run: dict) -> str:
    if run.get("status") != "completed":
        return "pending"
    c = run.get("conclusion")
    if c in OK_CONCLUSIONS:
        return "passed"
    if c in SKIP_CONCLUSIONS:
        return "skipped"
    return "failed"


def classify_job(job: dict) -> str:
    if job.get("status") != "completed":
        return "pending"
    c = job.get("conclusion")
    if c in OK_CONCLUSIONS:
        return "passed"
    if c in SKIP_CONCLUSIONS:
        return "skipped"
    return "failed"


def snapshot_pr(repo: str, number: str) -> dict:
    pr = api(f"repos/{repo}/pulls/{number}", ok_404=True)
    if pr is None:
        raise HelperError(f"PR {number} was not found in {repo}. Check the number and --repo, or use "
                          f"--run if {number} is a workflow run id.")
    sha = pr["head"]["sha"]
    runs = api_pages(f"repos/{repo}/actions/runs?head_sha={sha}", "workflow_runs")
    # Keep only the latest attempt per workflow.
    latest: dict[str, dict] = {}
    for r in runs:
        key = str(r.get("workflow_id") or r.get("name"))
        prev = latest.get(key)
        if prev is None or (int(r.get("run_attempt") or 1), int(r.get("id") or 0)) > \
                (int(prev.get("run_attempt") or 1), int(prev.get("id") or 0)):
            latest[key] = r
    items = []
    for r in latest.values():
        items.append({"name": r.get("name") or "workflow", "state": classify_run(r),
                      "conclusion": r.get("conclusion"), "url": r.get("html_url") or "",
                      "id": r.get("id")})
    return {"sha": sha, "url": pr.get("html_url") or "", "items": items, "runs": list(latest.values())}


def snapshot_run(repo: str, run_id: str) -> dict:
    run = api(f"repos/{repo}/actions/runs/{run_id}", ok_404=True)
    if run is None:
        raise HelperError(f"workflow run {run_id} was not found in {repo}. Check the id and --repo, "
                          f"or use --pr if {run_id} is a pull request number.")
    jobs = api_pages(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest", "jobs")
    items = [{"name": j.get("name") or "job", "state": classify_job(j), "conclusion": j.get("conclusion"),
              "url": j.get("html_url") or "", "id": j.get("id")} for j in jobs]
    if not items:
        items = [{"name": run.get("name") or "workflow", "state": classify_run(run),
                  "conclusion": run.get("conclusion"), "url": run.get("html_url") or "", "id": run.get("id")}]
    return {"sha": run.get("head_sha") or "", "url": run.get("html_url") or "", "items": items,
            "runs": [run], "run_state": classify_run(run)}


def overall(kind: str, snap: dict) -> str:
    items = snap["items"]
    if kind == "run":
        if snap.get("run_state") == "pending":
            return "pending"
    elif not items or all(i["state"] == "skipped" for i in items):
        # Only a skipped run (for example release_queue on branch create) means
        # the PR's CI has not started yet.
        return "pending"
    if any(i["state"] == "pending" for i in items):
        return "pending"
    if any(i["state"] == "failed" for i in items):
        return "failed"
    if kind == "run" and snap.get("run_state") == "failed":
        return "failed"
    return "passed"


def triage_excerpt(repo: str, run_id) -> tuple[str, dict | None]:
    try:
        ns = argparse.Namespace(run_id=str(run_id), pr=None, repo=repo, job=None, no_cache=False)
        report = ci_triage.redact_tree(ci_triage.triage(ns))
        return ci_triage.markdown(report), report
    except Exception as exc:  # triage is best-effort; never hide the wait result
        return (f"triage unavailable: {clean(exc, 200)}. Run: si4ai ci triage {run_id} --repo {repo}",
                None)


def cmd_wait(argv: list[str]) -> int:
    prog = "si4ai ci wait"
    fmt = requested_format(argv)
    try:
        args = wait_parser().parse_args(argv)
        fmt = fmt_of(args)
        if args.interval < 0 or args.timeout < 0:
            raise HelperError("--interval and --timeout must be zero or positive seconds. "
                              "Example: si4ai ci wait 42 --interval 15 --timeout 3600")
        kind_flag = "pr" if args.pr else "run" if args.run else None
        kind, repo, number = resolve_wait_target(args.target, kind_flag, args.repo, prog)
        start = time.monotonic()
        delay = args.interval
        polls = 0
        while True:
            snap = snapshot_pr(repo, number) if kind == "pr" else snapshot_run(repo, number)
            polls += 1
            state = overall(kind, snap)
            elapsed = time.monotonic() - start
            if state != "pending":
                break
            if elapsed + min(delay, max(0.0, args.timeout - elapsed)) > args.timeout or elapsed >= args.timeout:
                pending = [i["name"] for i in snap["items"] if i["state"] == "pending"]
                label = f"PR {number}" if kind == "pr" else f"run {number}"
                again = f"si4ai ci wait --{kind} {number} --repo {repo} --timeout {int(args.timeout * 2) or 600}"
                why = "no workflow runs found yet" if not snap["items"] else \
                    "still pending: " + ", ".join(pending[:6])
                report = {"ok": False, "result": "timeout", "repo": repo, "kind": kind, "target": number,
                          "elapsed_s": round(elapsed, 1), "pending": pending}
                emit(report, "\n".join([
                    f"**si4ai ci wait: TIMEOUT** after {dur(elapsed)}",
                    f"- repo: {repo}",
                    f"- target: {label} {snap['url']}".rstrip(),
                    f"- {why}",
                    f"- next: {again}",
                ]), fmt)
                print(f"{prog}: timed out after {dur(elapsed)} ({why}). Next: {again}", file=sys.stderr)
                return 3
            time.sleep(min(delay, max(0.0, args.timeout - elapsed)))
            delay = min(delay * 1.5 if delay else 1.0, max(60.0, args.interval))
        counts = {k: sum(1 for i in snap["items"] if i["state"] == k)
                  for k in ("passed", "failed", "skipped", "pending")}
        bad = [i for i in snap["items"] if i["state"] == "failed"]
        label = f"PR #{number}" if kind == "pr" else f"run {number}"
        unit = "workflows" if kind == "pr" else "jobs"
        lines = [
            f"**si4ai ci wait: {state.upper()}**",
            f"- repo: {repo}",
            f"- target: {label} {snap['url']}".rstrip(),
            f"- head: {snap['sha'][:12]}  elapsed: {dur(elapsed)}  polls: {polls}",
            f"- {unit}: {counts['passed']} passed, {counts['failed']} failed, "
            f"{counts['skipped']} skipped, {counts['pending']} pending",
        ]
        for i in bad[:5]:
            lines.append(f"- failed: {i['name']} ({i['conclusion']}) {i['url']}".rstrip())
        if len(bad) > 5:
            lines.append(f"- ... {len(bad) - 5} more failed; use --format json")
        triage_md = None
        triage_json = None
        if state == "failed" and not args.no_triage:
            if kind == "run":
                run_ids = [number]
            else:
                run_ids = [str(r.get("id")) for r in snap["runs"] if classify_run(r) == "failed"][:2]
            excerpts = []
            triage_json = []
            for rid in run_ids:
                md, rep = triage_excerpt(repo, rid)
                excerpts.append(md)
                triage_json.append(rep if rep is not None else {"run": rid, "error": md})
            triage_md = "\n".join(excerpts)
            if kind == "pr" and not run_ids:
                triage_md = f"no failed workflow run found; run: si4ai ci triage --pr {number} --repo {repo}"
            lines.append("")
            lines.append(triage_md)
        if state == "failed":
            lines.append(f"- next: fix the failure above, push, then si4ai ci wait --{kind} {number} --repo {repo}")
        report = {"ok": state == "passed", "result": state, "repo": repo, "kind": kind, "target": number,
                  "url": snap["url"], "head_sha": snap["sha"], "elapsed_s": round(elapsed, 1),
                  "polls": polls, "counts": counts,
                  "failed": [{k: i[k] for k in ("name", "conclusion", "url")} for i in bad]}
        if triage_json is not None:
            report["triage"] = triage_json
        emit(report, "\n".join(lines), fmt)
        return 0 if state == "passed" else 1
    except HelperError as exc:
        return fail(prog, exc, fmt)
    except KeyboardInterrupt:
        print(f"{prog}: interrupted. Re-run the same command to keep waiting.", file=sys.stderr)
        return 130


# ---------------------------------------------------------------- pr status

STATUS_HELP_EPILOG = """intent:
  Show one pull request's merge readiness in about 10 compact Markdown lines,
  instead of combining 'gh pr view --json ...' and 'gh pr checks' dumps.

when to use:
  Before merging or queueing a PR, when checking whether it is DIRTY, BEHIND,
  BLOCKED, waiting on review, or has failing checks, and to get the next command.

output:
  title and URL, state (OPEN/MERGED/CLOSED, draft), base <- head and head SHA,
  mergeable and mergeStateStatus, review decision, check counts with the names
  of non-passing checks, and one suggested next action.

flags and defaults:
  target              PR number or PR URL; default: the current branch's PR
  --repo OWNER/REPO   default: the repository in the URL, else the git remote
  --format md|json    md (default) or json; --json is the same as --format json

examples:
  si4ai pr status 42
  si4ai pr status
  si4ai pr status https://github.com/si4ai/.github/pull/42 --format json

exit codes:
  0 = summary printed (even when the PR is blocked or failing)
  2 = bad arguments, missing gh or auth, or PR not found
"""

PR_FIELDS = ("number,title,url,state,isDraft,baseRefName,headRefName,headRefOid,mergeable,"
             "mergeStateStatus,reviewDecision")
BUCKETS = {"pass": "passed", "fail": "failed", "pending": "pending", "skipping": "skipped",
           "cancel": "failed"}


def status_parser() -> Parser:
    p = Parser(prog="si4ai pr status",
               description="Show merge readiness for one pull request in a compact summary.",
               epilog=STATUS_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
               allow_abbrev=False)
    p.add_argument("target", nargs="?", help="PR number or PR URL; default: the current branch's PR")
    p.add_argument("--repo", metavar="OWNER/REPO", help="repository; default: inferred from the git remote")
    add_format(p)
    return p


def rollup_state(item: dict) -> str:
    if item.get("__typename") == "StatusContext" or "context" in item and "status" not in item:
        s = (item.get("state") or "").upper()
        if s == "SUCCESS":
            return "passed"
        if s in ("PENDING", "EXPECTED"):
            return "pending"
        return "failed"
    if (item.get("status") or "").upper() != "COMPLETED":
        return "pending"
    c = (item.get("conclusion") or "").upper()
    if c in ("SUCCESS", "NEUTRAL"):
        return "passed"
    if c == "SKIPPED":
        return "skipped"
    return "failed"


def next_action(repo: str, pr: dict, failed: list[str], pending: list[str]) -> str:
    n = pr["number"]
    state = pr.get("state")
    if state == "MERGED":
        return "none: PR is merged"
    if state == "CLOSED":
        return "none: PR is closed without merge; reopen it if it should land"
    mss = (pr.get("mergeStateStatus") or "").upper()
    if failed:
        return f"si4ai ci triage --pr {n} --repo {repo}"
    if mss == "DIRTY" or pr.get("mergeable") == "CONFLICTING":
        return f"resolve merge conflicts with {pr.get('baseRefName')}, push, then si4ai pr status {n} --repo {repo}"
    if mss == "BEHIND":
        return f"update the branch onto {pr.get('baseRefName')} (gh pr update-branch {n} --repo {repo}), then si4ai ci wait {n} --repo {repo}"
    if pending:
        return f"si4ai ci wait {n} --repo {repo}"
    if pr.get("isDraft"):
        return f"mark ready when done: gh pr ready {n} --repo {repo}"
    if (pr.get("reviewDecision") or "") == "CHANGES_REQUESTED":
        return "address the requested changes, push, then si4ai ci wait " + f"{n} --repo {repo}"
    if (pr.get("reviewDecision") or "") == "REVIEW_REQUIRED":
        return "waiting on required review"
    if mss == "BLOCKED":
        return "blocked by branch protection (review or required check); inspect rules before merging"
    if mss in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        return "ready to merge or queue"
    return f"re-check later: si4ai pr status {n} --repo {repo}"


def pr_checks(repo: str, number: str, required: bool = False) -> list[dict] | None:
    """Return the latest check per name, as 'gh pr checks' reports it (superseded runs dropped)."""
    args = ["pr", "checks", number, "--repo", repo, "--json", "name,state,bucket,link"]
    if required:
        args.append("--required")
    code, out, err = gh(args, ok_fail=True)
    text = out.strip()
    if not text.startswith("["):
        low = (err + out).lower()
        if "no checks" in low or "no required" in low or required:
            return [] if not required else None
        if code:
            raise gh_error(args, code, err or out)
        return []
    return [{"name": c.get("name") or "check", "state": BUCKETS.get(c.get("bucket"), "pending"),
             "url": c.get("link") or ""} for c in json.loads(text)]


def cmd_status(argv: list[str]) -> int:
    prog = "si4ai pr status"
    fmt = requested_format(argv)
    try:
        args = status_parser().parse_args(argv)
        fmt = fmt_of(args)
        target = args.target
        url_repo = None
        if target:
            ukind, urepo, unum = split_url(target)
            if ukind == "run":
                raise HelperError(f"{target} is a workflow run URL, not a PR. For a run use: "
                                  f"si4ai ci wait --run {unum} --repo {urepo}")
            if ukind == "pr":
                url_repo, target = urepo, unum
            target = target.lstrip("#")
            if not re.fullmatch(r"[1-9]\d*", target):
                raise HelperError(f"target {clean(target, 80)!r} is not a PR number or PR URL. "
                                  "Try: si4ai pr status 42 ; si4ai pr status "
                                  "https://github.com/si4ai/.github/pull/42")
        if args.repo and url_repo and args.repo != url_repo:
            raise HelperError(f"--repo {args.repo} disagrees with the repository in the URL ({url_repo}). "
                              "Drop --repo or fix it.")
        repo = infer_repo(args.repo or url_repo)
        if not target:
            target = current_branch_pr(repo, prog)
        view = ["pr", "view", target, "--repo", repo, "--json", PR_FIELDS]
        code, out, err = gh(view, ok_fail=True)
        if not code and '"mergeStateStatus":"UNKNOWN"' in out.replace(" ", "") and \
                '"state":"OPEN"' in out.replace(" ", ""):
            time.sleep(2)  # GitHub computes mergeability lazily; ask once more
            code, out, err = gh(view, ok_fail=True)
        if code:
            if "404" in err or "Could not resolve" in err or "no pull requests found" in err.lower():
                raise HelperError(f"PR {target} was not found in {repo}. Check the number and --repo "
                                  f"(example: si4ai pr status {target} --repo si4ai/.github).")
            raise gh_error(view, code, err or out)
        try:
            pr = json.loads(out)
        except json.JSONDecodeError as exc:
            raise HelperError("gh pr view returned invalid JSON. Retry; if it repeats, run 'gh auth status'.") from exc
        checks = pr_checks(repo, target)
        required = pr_checks(repo, target, required=True)
        counts = {k: sum(1 for c in checks if c["state"] == k) for k in ("passed", "failed", "pending", "skipped")}
        failed = [c["name"] for c in checks if c["state"] == "failed"]
        pending = [c["name"] for c in checks if c["state"] == "pending"]
        action = next_action(repo, pr, failed, pending)
        state = pr.get("state") or "UNKNOWN"
        if pr.get("isDraft") and state == "OPEN":
            state += " (draft)"
        review = pr.get("reviewDecision") or "none"
        lines = [
            f"**PR #{pr['number']}: {clean(pr.get('title') or '', 120)}**",
            f"- url: {pr.get('url')}",
            f"- state: {state}  review: {review}",
            f"- branches: {pr.get('baseRefName')} <- {pr.get('headRefName')}  head: {(pr.get('headRefOid') or '')[:12]}",
            f"- merge: {pr.get('mergeable') or 'UNKNOWN'} / {pr.get('mergeStateStatus') or 'UNKNOWN'}",
            f"- checks: {counts['passed']} passed, {counts['failed']} failed, {counts['pending']} pending, "
            f"{counts['skipped']} skipped" + (f"  required: {len(required)}" if required is not None else ""),
        ]
        req_bad = [c["name"] for c in (required or []) if c["state"] != "passed" and c["state"] != "skipped"]
        if req_bad:
            lines.append("- required not passing: " + ", ".join(req_bad[:6]))
        if failed:
            lines.append("- failing: " + ", ".join(failed[:6]) + (f" (+{len(failed) - 6} more)" if len(failed) > 6 else ""))
        if pending:
            lines.append("- pending: " + ", ".join(pending[:6]) + (f" (+{len(pending) - 6} more)" if len(pending) > 6 else ""))
        lines.append(f"- next: {action}")
        report = {
            "ok": True, "repo": repo, "number": pr["number"], "title": pr.get("title"), "url": pr.get("url"),
            "state": pr.get("state"), "draft": bool(pr.get("isDraft")), "base": pr.get("baseRefName"),
            "head": pr.get("headRefName"), "head_sha": pr.get("headRefOid"), "mergeable": pr.get("mergeable"),
            "merge_state": pr.get("mergeStateStatus"), "review_decision": pr.get("reviewDecision"),
            "checks": counts, "failing": failed, "pending": pending, "next": action,
            "required": None if required is None else len(required), "required_not_passing": req_bad,
        }
        emit(report, "\n".join(lines), fmt)
        return 0
    except HelperError as exc:
        return fail(prog, exc, fmt)


# ---------------------------------------------------------------- ci bump-pin

BUMP_HELP_EPILOG = """intent:
  Roll a new si4ai/.github pin out mechanically: replace every
  si4ai/.github reference (uses: ...@<ref>, the ref: under
  'repository: si4ai/.github', and .github/si4ai-pin) with one full SHA.

when to use:
  After a si4ai/.github change merges and each product repo must move to that
  commit, instead of editing workflow pins by hand in each checkout.

safety and defaults:
  Default: edit the target checkout(s) in place. No branch, commit, push, or PR.
  --dry-run   show the replacements without writing anything
  --branch B  create and check out branch B before editing (still no commit)
  --open-pr   create the branch if needed, commit, run check_drift.py,
              check_pins.py and check_hygiene.py --staged --strict, then push
              and open a PR. Nothing is pushed if a check fails.
  A dirty working tree stops the command (use --dry-run to preview anyway).
  A short SHA (7-39 hex) is resolved to the full commit SHA in si4ai/.github.

flags and defaults:
  --repo-dir PATH     local checkout to edit; repeatable; default: current directory
  --repos LIST        comma-separated OWNER/REPO to clone into a temp dir; needs
                      --open-pr or --dry-run (temp clones are removed afterwards)
  --branch NAME       branch to create (default with --open-pr: chore/bump-si4ai-pin-<sha7>)
  --base BRANCH       PR base branch (default: the repository's default branch)
  --format md|json    md (default) or json; --json is the same as --format json

examples:
  si4ai ci bump-pin 1478f5fb --dry-run
  si4ai ci bump-pin 1478f5fb3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f --repo-dir ../the-mill
  si4ai ci bump-pin 1478f5fb --repos si4ai/the-mill,si4ai/hybrid-classifier --open-pr

exit codes:
  0 = preview or edit done (and PRs opened when --open-pr)
  1 = a pre-push check failed; nothing was pushed for that repo
  2 = bad arguments, bad SHA, dirty tree, missing gh or auth, or git/API error
"""

SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,39}$")


def bump_parser() -> Parser:
    p = Parser(prog="si4ai ci bump-pin",
               description="Bump the si4ai/.github pin in one or more repositories.",
               epilog=BUMP_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
               allow_abbrev=False)
    p.add_argument("sha", nargs="?", help="full 40-character commit SHA in si4ai/.github (short SHAs are resolved)")
    p.add_argument("--repo-dir", action="append", default=[], metavar="PATH",
                   help="local checkout to edit; repeatable (default: current directory)")
    p.add_argument("--repos", metavar="OWNER/REPO,...",
                   help="comma-separated repositories to clone into a temp dir (with --open-pr or --dry-run)")
    p.add_argument("--branch", metavar="NAME", help="branch to create before editing")
    p.add_argument("--base", metavar="BRANCH", help="PR base branch (default: repository default branch)")
    p.add_argument("--dry-run", action="store_true", help="preview replacements without writing")
    p.add_argument("--open-pr", action="store_true", help="commit, run checks, push, and open a PR")
    add_format(p)
    return p


def resolve_sha(value: str | None) -> tuple[str, str | None]:
    if not value:
        raise HelperError("missing <sha>. Pass the full 40-character si4ai/.github commit SHA, for example: "
                          "si4ai ci bump-pin $(gh api repos/si4ai/.github/commits/main --jq .sha) --dry-run")
    v = value.strip()
    if SHA_RE.match(v):
        if api(f"repos/si4ai/.github/commits/{v}", ok_404=True) is None:
            raise HelperError(f"{v} is not a commit in si4ai/.github. Check the SHA: "
                              "gh api repos/si4ai/.github/commits/main --jq .sha")
        return v, None
    if SHORT_SHA_RE.match(v):
        data = api(f"repos/si4ai/.github/commits/{v.lower()}", ok_404=True)
        full = (data or {}).get("sha") or ""
        if not SHA_RE.match(full):
            raise HelperError(f"short SHA {v} could not be resolved in si4ai/.github. Pass the full "
                              "40-character SHA: gh api repos/si4ai/.github/commits/main --jq .sha")
        return full, v
    raise HelperError(f"{clean(v, 60)!r} is not a commit SHA. Pass a full 40-character lowercase hex SHA, "
                      "for example: si4ai ci bump-pin $(gh api repos/si4ai/.github/commits/main --jq .sha) --dry-run")


def rewrite_pins(root: Path, sha: str, write: bool) -> list[dict]:
    """Rewrite si4ai/.github refs under root; return one entry per changed reference."""
    changes: list[dict] = []
    base = root / check_pins.WORKFLOW_DIR
    files = sorted(p for p in base.iterdir() if p.is_file() and p.suffix in (".yml", ".yaml")) \
        if base.is_dir() else []
    for path in files:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        targets: dict[int, None] = {}
        for i, line in enumerate(lines):
            body = line.rstrip("\r\n")
            if check_pins.USES_RE.match(body):
                targets[i] = None
                continue
            if not check_pins.REPO_RE.match(body):
                continue
            indent = len(body) - len(body.lstrip())
            for j in range(i + 1, len(lines)):
                nxt = lines[j].rstrip("\r\n")
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                k = check_pins.KEY_RE.match(nxt)
                if k and len(k.group(1)) < indent:
                    break
                r = check_pins.REF_RE.match(nxt)
                if r and len(r.group(1)) == indent:
                    targets[j] = None
                    break
        for i in sorted(targets):
            line = lines[i]
            body = line.rstrip("\r\n")
            eol = line[len(body):]
            m = check_pins.USES_RE.match(body)
            if m:
                old = m.group(1)
                start, end = m.span(1)
            else:
                r = check_pins.REF_RE.match(body)
                old = r.group(2)
                start = body.index(old, r.start(2))
                end = start + len(old)
            if old == sha:
                continue
            changes.append({"file": rel, "line": i + 1, "from": old, "to": sha})
            lines[i] = body[:start] + sha + body[end:] + eol
        if write and any(c["file"] == rel for c in changes):
            path.write_text("".join(lines), encoding="utf-8")
    pin = root / check_pins.PIN_FILE
    if pin.is_file():
        old = pin.read_text(encoding="utf-8").strip()
        if old != sha:
            changes.append({"file": check_pins.PIN_FILE, "line": 1, "from": old, "to": sha})
            if write:
                pin.write_text(sha + "\n", encoding="utf-8")
    return changes


def ensure_clean(root: Path, dry: bool) -> None:
    if git(["rev-parse", "--is-inside-work-tree"], root, check=False).returncode:
        raise HelperError(f"{root} is not a git checkout. Pass --repo-dir PATH to a checkout, or "
                          "--repos OWNER/REPO with --open-pr or --dry-run.")
    dirty = git(["status", "--porcelain"], root).stdout.strip()
    if dirty and not dry:
        raise HelperError(f"{root.name} has uncommitted changes, so the pin bump would mix with them. "
                          "Commit or stash them, or preview with --dry-run.")


def role_trailer(root: Path) -> str:
    role = os.environ.get("SI4AI_GH_APP_ROLE", "").strip()
    if not role:
        name = git(["config", "user.name"], root, check=False).stdout.strip()
        m = re.match(r"^si4ai-([a-z0-9][a-z0-9-]*)\[bot\]$", name)
        role = m.group(1) if m else ""
    return f"\n\nRole: {role}" if role else ""


def run_checks(root: Path) -> list[dict]:
    results = []
    cmds = [
        ("check_drift", [sys.executable, str(TOOLS / "check_drift.py"), "--root", str(root)]),
        ("check_pins", [sys.executable, str(TOOLS / "check_pins.py"), "--root", str(root)]),
        ("check_hygiene", [sys.executable, str(TOOLS / "check_hygiene.py"), "--root", str(root),
                           "--staged", "--strict"]),
    ]
    for name, cmd in cmds:
        p = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
        results.append({"check": name, "ok": p.returncode == 0, "exit": p.returncode,
                        "output": clean((p.stdout + p.stderr).strip(), 400)})
    return results


def default_base(root: Path, repo: str | None) -> str:
    p = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root, check=False)
    if p.returncode == 0 and p.stdout.strip():
        return p.stdout.strip().split("/", 1)[-1]
    if repo:
        data = api(f"repos/{repo}", ok_404=True) or {}
        if data.get("default_branch"):
            return data["default_branch"]
    return "main"


def repo_slug(root: Path) -> str | None:
    url = git(["remote", "get-url", "origin"], root, check=False).stdout.strip()
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def bump_one(root: Path, sha: str, args, repo: str | None, cloned: bool) -> dict:
    ensure_clean(root, args.dry_run)
    branch = args.branch or (f"chore/bump-si4ai-pin-{sha[:7]}" if args.open_pr else None)
    base = None
    if args.open_pr:
        base = args.base or default_base(root, repo)
        git(["fetch", "-q", "origin", base], root)
        if git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], root, check=False).returncode == 0:
            raise HelperError(f"branch {branch} already exists in {root.name}. Pick another with "
                              f"--branch NAME, or delete it: git -C {root} branch -D {branch}")
        git(["checkout", "-q", "-b", branch, "FETCH_HEAD"], root)
    elif branch and not args.dry_run:
        if git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], root, check=False).returncode == 0:
            raise HelperError(f"branch {branch} already exists in {root.name}. Pick another with --branch NAME.")
        git(["checkout", "-q", "-b", branch], root)
    changes = rewrite_pins(root, sha, write=not args.dry_run)
    result = {"repo": repo or root.name, "dir": str(root), "branch": branch, "base": base,
              "changes": changes, "count": len(changes), "pr_url": None, "checks": [], "status": "ok"}
    if args.dry_run:
        result["status"] = "dry-run"
        return result
    if not changes:
        result["status"] = "already-pinned"
        return result
    if not args.open_pr:
        result["status"] = "edited"
        return result
    files = sorted({c["file"] for c in changes})
    git(["add", "--", *files], root)
    checks = run_checks(root)
    result["checks"] = checks
    if not all(c["ok"] for c in checks):
        result["status"] = "check-failed"
        return result
    msg = f"ci: bump si4ai/.github pin to {sha[:12]}" + role_trailer(root)
    c = git(["commit", "-q", "-m", msg], root, check=False)
    if c.returncode:
        raise HelperError(f"git commit failed in {root.name}: {clean(c.stderr or c.stdout, 240)}. "
                          "Set git user.name and user.email for this desk, then retry.")
    git(["push", "-q", "-u", "origin", branch], root)
    slug = repo or repo_slug(root)
    title = f"ci: bump si4ai/.github pin to {sha[:12]}"
    body = (f"Bump every si4ai/.github pin to {sha}.\n\n"
            f"Changed {len(changes)} reference(s) in {len(files)} file(s). "
            "check_drift, check_pins, and check_hygiene --staged --strict passed before push.")
    create = ["pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body]
    if slug:
        create += ["--repo", slug]
    code, out, err = gh(create, cwd=root, ok_fail=True)
    if code:
        if "already exists" in (err + out).lower():
            _, out2, _ = gh(["pr", "view", branch, "--json", "url", "--jq", ".url"] +
                            (["--repo", slug] if slug else []), cwd=root)
            result["pr_url"] = out2.strip()
            result["status"] = "pr-exists"
            return result
        raise gh_error(create, code, err or out)
    result["pr_url"] = out.strip().splitlines()[-1] if out.strip() else None
    result["status"] = "pr-opened"
    return result


def bump_markdown(sha: str, resolved_from: str | None, results: list[dict]) -> str:
    lines = [f"**si4ai ci bump-pin {sha[:12]}**" + (f" (resolved from {resolved_from})" if resolved_from else "")]
    for r in results:
        pr = f"  PR: {r['pr_url']}" if r.get("pr_url") else ""
        lines.append(f"- {r['repo']}: {r['status']}, {r['count']} replacement(s)"
                     + (f", branch {r['branch']}" if r.get("branch") else "") + pr)
        for c in r["changes"][:8]:
            lines.append(f"  - {c['file']}:{c['line']} {c['from'][:12]} -> {c['to'][:12]}")
        if len(r["changes"]) > 8:
            lines.append(f"  - ... {len(r['changes']) - 8} more; use --format json")
        for c in r["checks"]:
            if not c["ok"]:
                lines.append(f"  - {c['check']} FAILED (exit {c['exit']}): {c['output']}")
        if r["status"] == "check-failed":
            lines.append("  - next: fix the check above, then re-run with --open-pr; nothing was pushed")
        elif r["status"] == "edited":
            lines.append("  - next: review with git diff, then commit, or re-run with --open-pr")
        elif r["status"] == "dry-run":
            lines.append("  - next: re-run without --dry-run to edit, or with --open-pr to open a PR")
    return "\n".join(lines)


def cmd_bump(argv: list[str]) -> int:
    prog = "si4ai ci bump-pin"
    fmt = requested_format(argv)
    tmp = None
    try:
        args = bump_parser().parse_args(argv)
        fmt = fmt_of(args)
        if args.dry_run and args.open_pr:
            raise HelperError("--dry-run only previews and --open-pr publishes; use one. "
                              "Example: si4ai ci bump-pin <sha> --dry-run")
        if args.repos and args.repo_dir:
            raise HelperError("use either --repos OWNER/REPO,... or --repo-dir PATH, not both.")
        if args.repos and not (args.open_pr or args.dry_run):
            raise HelperError("--repos clones into a temp dir that is removed afterwards, so the edits "
                              "would be lost. Add --open-pr to publish PRs, or --dry-run to preview. "
                              "To edit a local checkout, use --repo-dir PATH.")
        sha, short = resolve_sha(args.sha)
        results = []
        if args.repos:
            names = [n.strip() for n in args.repos.split(",") if n.strip()]
            bad = [n for n in names if not REPO_RE.match(n)]
            if not names or bad:
                raise HelperError(f"--repos must be comma-separated OWNER/REPO names, got "
                                  f"{clean(args.repos, 80)!r}. Example: --repos si4ai/the-mill,si4ai/.github")
            tmp = Path(tempfile.mkdtemp(prefix="si4ai-bump-pin-"))
            for name in names:
                dest = tmp / name.replace("/", "__")
                gh(["repo", "clone", name, str(dest), "--", "-q"])
                results.append(bump_one(dest, sha, args, name, True))
        else:
            dirs = [Path(d).resolve() for d in args.repo_dir] or [Path.cwd()]
            for d in dirs:
                if not d.is_dir():
                    raise HelperError(f"--repo-dir {d} is not a directory. Pass an existing checkout path.")
                results.append(bump_one(d, sha, args, repo_slug(d) if (d / ".git").exists() else None, False))
        ok = all(r["status"] != "check-failed" for r in results)
        report = {"ok": ok, "sha": sha, "resolved_from": short, "results": results}
        emit(report, bump_markdown(sha, short, results), fmt)
        return 0 if ok else 1
    except HelperError as exc:
        return fail(prog, exc, fmt)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- dispatch

TOP_HELP = """usage: python3 tools/gh_helper.py <wait|status|bump-pin> [options]

Compact GitHub helpers (also available as si4ai ci wait, si4ai pr status,
si4ai ci bump-pin):
  wait       poll a PR or workflow run silently until CI finishes
  status     compact merge-readiness summary for one PR
  bump-pin   bump the si4ai/.github pin across workflow files

Run '<command> --help' for intent, flags, and examples.
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(TOP_HELP, end="")
        return 0 if args else 2
    cmd, rest = args[0], args[1:]
    table = {"wait": cmd_wait, "status": cmd_status, "bump-pin": cmd_bump}
    if cmd not in table:
        near = difflib.get_close_matches(cmd, list(table), n=1)
        hint = f" Did you mean '{near[0]}'?" if near else ""
        print(f"gh_helper: unknown command {clean(cmd, 60)!r}.{hint}\n{TOP_HELP}", end="", file=sys.stderr)
        return 2
    return table[cmd](rest)


if __name__ == "__main__":
    raise SystemExit(main())

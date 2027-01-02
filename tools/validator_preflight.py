#!/usr/bin/env python3
"""Mechanical preflight for validator reviews.

Checks inflight state, verifies the exact head SHA, stops if a validator
commit status already exists on that SHA, summarizes GitHub Actions check
runs so redundant full local test suites can be skipped, resets a
persistent clean checkout, and prints compact git/version/merge-check,
hostline drift, and targeted rco test information.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

import validate_guard as vg
import workflow_common as wc


def resolve_target(
    repo: str,
    *,
    pr: int | None,
    branch: str | None,
    expected_sha: str | None,
    base_arg: str | None,
    logs_dir: Path,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    """Resolve PR or branch head SHA and verify it matches expected_sha."""
    if pr is not None:
        data = wc.gh_api_json(
            f"repos/{repo}/pulls/{pr}",
            runner=runner,
            log_path=logs_dir / "gh-pr.json",
        )
        head_sha = str(data["head"]["sha"])
        head_ref = str(data["head"]["ref"])
        base_ref = base_arg or str(data["base"]["ref"])
        ref_label = f"pr-{pr}"
        title = str(data.get("title") or "")
        state = str(data.get("state") or "")
    elif branch is not None:
        data = wc.gh_api_json(
            f"repos/{repo}/commits/{branch}",
            runner=runner,
            log_path=logs_dir / "gh-branch-commit.json",
        )
        head_sha = str(data["sha"])
        head_ref = branch
        base_ref = base_arg or "main"
        ref_label = branch
        title = ""
        state = "branch"
    else:
        raise wc.WorkflowError("provide either --pr NUM or --branch NAME")

    result_extra = {"pr_base_ref": str(data["base"]["ref"])} if pr is not None else {}

    if expected_sha:
        if not wc.SHORT_SHA_RE.match(expected_sha):
            raise wc.WorkflowError(f"invalid --sha value: {expected_sha}")
        if not head_sha.lower().startswith(expected_sha.lower()):
            message = f"head SHA mismatch for {ref_label}: expected {expected_sha}, got {head_sha}"
            if pr is not None:
                message += "\n" + wc.next_pr(repo, pr, "pr status")
            raise wc.WorkflowError(message)

    return {
        "repo": repo,
        "ref_label": ref_label,
        "head_ref": head_ref,
        "base_ref": base_ref,
        "sha": head_sha,
        "title": title,
        "state": state,
        **result_extra,
    }


def run_merge_check(
    repo_dir: Path,
    base_ref: str,
    logs_dir: Path,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    which_fn: Callable[[str], str | None] = wc.which,
) -> dict[str, Any]:
    """Run rco merge-check if available, else git merge-tree."""
    if which_fn("rco"):
        proc = runner(
            ["rco", "merge-check", "--base", f"origin/{base_ref}"],
            cwd=repo_dir,
            log_path=logs_dir / "merge-check.log",
            check=False,
        )
        first = (proc.stdout or proc.stderr).strip().splitlines()
        return {
            "tool": "rco",
            "ok": proc.returncode == 0,
            "summary": first[0] if first else f"exit={proc.returncode}",
        }
    proc = runner(
        ["git", "-C", str(repo_dir), "merge-tree", "--write-tree", f"origin/{base_ref}", "HEAD"],
        log_path=logs_dir / "merge-check.log",
        check=False,
    )
    return {
        "tool": "git-merge-tree",
        "ok": proc.returncode == 0,
        "summary": "clean" if proc.returncode == 0 else "conflicts detected",
    }


def run_targeted_tests_list(
    repo_dir: Path,
    base_ref: str,
    logs_dir: Path,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    which_fn: Callable[[str], str | None] = wc.which,
) -> dict[str, Any]:
    """List targeted tests for changed files via rco if available."""
    if not which_fn("rco"):
        return {"tool": "none", "tests": [], "note": "rco not on PATH"}
    proc = runner(
        ["rco", "tests", f"origin/{base_ref}", "HEAD", "--list"],
        cwd=repo_dir,
        log_path=logs_dir / "rco-tests.log",
        check=False,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return {
        "tool": "rco",
        "ok": proc.returncode == 0,
        "tests": lines[:40],
        "total_lines": len(lines),
    }


def run_hostline(
    hostline_cmd: str | None,
    repo_dir: Path,
    logs_dir: Path,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    """Run optional hostline script and parse host line + drift flag."""
    if not hostline_cmd:
        return {"ran": False, "note": "no --hostline-cmd configured"}
    cmd_path = Path(hostline_cmd)
    if not cmd_path.is_file():
        return {"ran": False, "note": f"hostline script not found: {hostline_cmd}"}
    proc = runner(
        ["bash", str(cmd_path), str(repo_dir)],
        log_path=logs_dir / "hostline-run.log",
        check=False,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    host_line = lines[0] if lines else ""
    drift_line = lines[1] if len(lines) > 1 else ""
    return {
        "ran": proc.returncode == 0,
        "host": host_line,
        "drift": drift_line,
    }


def require_fold_ci(
    repo: str,
    pr: int,
    target: dict[str, Any],
    statuses: list[Any],
    check_runs: list[Any],
    logs_dir: Path,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    context: str = "validator",
) -> None:
    """Refuse a fold review unless the pull request's own CI is fully green."""
    sha = target["sha"]
    failures: list[str] = []
    pending: list[str] = []

    def judge_item(name: str, item: dict[str, Any], allowed: tuple[str, ...]) -> bool:
        if item.get("status") != "completed":
            pending.append(f"{name}: {item.get('status') or 'pending'}")
            return False
        conclusion = item.get("conclusion")
        if conclusion not in allowed:
            failures.append(f"{name}: {conclusion or 'unknown'}")
            return False
        return True

    payload = wc.gh_api_json(
        f"repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&per_page=100",
        runner=runner,
        log_path=logs_dir / "fold-workflow-runs.json",
        paginate=True,
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise wc.WorkflowError(
            f"fold CI is not green on {sha[:12]}: no readable pull request workflow runs"
            + "\n" + wc.next_pr(repo, pr, "ci wait"),
            exit_code=2,
        )

    # A merge queue, a push or another PR on the same commit cannot stand in
    # for the fold PR's own CI.
    latest: dict[str, dict[str, Any]] = {}
    for item in payload["workflow_runs"]:
        if not isinstance(item, dict):
            continue
        if item.get("event") != "pull_request" or str(item.get("head_sha") or "").lower() != sha.lower():
            continue
        if item.get("head_branch") and item.get("head_branch") != target["head_ref"]:
            continue
        linked = item.get("pull_requests") or []
        if linked and not any(isinstance(p, dict) and p.get("number") == pr for p in linked):
            continue
        key = str(item.get("workflow_id") or item.get("path") or item.get("name") or item.get("id"))
        prev = latest.get(key)
        if prev is None or int(item.get("id") or 0) > int(prev.get("id") or 0):
            latest[key] = item

    ci_found = False
    ok = ("success", "neutral", "skipped")
    for item in latest.values():
        name = str(item.get("name") or item.get("path") or "workflow")
        is_ci = str(item.get("path") or "").split("@", 1)[0] == ".github/workflows/ci.yml"
        ci_found = ci_found or is_ci
        green = judge_item(name, item, ("success",) if is_ci else ok)
        if item.get("status") != "completed" or item.get("conclusion") == "skipped":
            continue
        jobs_payload = wc.gh_api_json(
            f"repos/{repo}/actions/runs/{item['id']}/jobs?filter=latest&per_page=100",
            runner=runner,
            log_path=logs_dir / f"fold-jobs-{item['id']}.json",
            paginate=True,
        )
        jobs = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
        if not isinstance(jobs, list):
            failures.append(f"{name}: no readable jobs")
            continue
        for job in jobs:
            if not isinstance(job, dict):
                failures.append(f"{name}: unreadable job")
                continue
            judge_item(str(job.get("name") or "job"), job, ok)
        if is_ci and green:
            gates = [j for j in jobs if isinstance(j, dict) and j.get("name") == "ci_gate"]
            if not gates or any(
                j.get("status") != "completed" or j.get("conclusion") != "success" for j in gates
            ):
                failures.append("ci_gate: missing or not successful")
    if not ci_found:
        pending.append("ci: no pull request workflow run")

    # Checks from apps other than GitHub Actions, and other commit statuses.
    external: dict[tuple[str, str], dict[str, Any]] = {}
    for check in check_runs:
        if not isinstance(check, dict):
            continue
        app = str((check.get("app") or {}).get("slug") or "")
        if not app or app == "github-actions":
            continue
        name = str(check.get("name") or "")
        if name in ("validator", context):
            continue
        key = (app, name)
        prev = external.get(key)
        if prev is None or int(check.get("id") or 0) > int(prev.get("id") or 0):
            external[key] = check
    for (_, name), check in external.items():
        judge_item(name, check, ok)

    contexts: dict[str, list[dict[str, Any]]] = {}
    for st in statuses:
        if isinstance(st, dict):
            name = str(st.get("context") or "")
            if name not in ("validator", context):
                contexts.setdefault(name, []).append(st)
    for name, entries in sorted(contexts.items()):
        state = wc.latest_status(entries).get("state")
        if state == "pending":
            pending.append(f"status {name}: pending")
        elif state != "success":
            failures.append(f"status {name}: {state or 'unknown'}")

    if failures or pending:
        raise wc.WorkflowError(
            f"fold CI is {'not green' if failures else 'pending'} on {sha[:12]}: "
            + "; ".join(failures + pending)
            + ". Validator runs only after every fold CI check is green."
            + "\n" + wc.next_pr(repo, pr, "ci wait"),
            exit_code=2 if failures else 3,
        )


def run_preflight(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    which_fn: Callable[[str], str | None] = wc.which,
) -> dict[str, Any]:
    label = f"pr-{args.pr}" if args.pr is not None else (args.branch or "target")
    workdir = Path(args.workdir) if args.workdir else wc.default_workdir("v", args.repo, label)
    logs_dir = workdir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    open_fails: list[str] = []
    inflight_path = Path(args.inflight) if args.inflight else None
    if inflight_path is not None:
        open_fails = wc.read_inflight_open_fails(inflight_path)

    target = resolve_target(
        args.repo,
        pr=args.pr,
        branch=args.branch,
        expected_sha=args.sha,
        base_arg=args.base,
        logs_dir=logs_dir,
        runner=runner,
    )
    sha = target["sha"]
    base_ref = target["base_ref"]

    self_check = vg.check_not_self(args.repo, pr=args.pr, sha=sha, runner=runner)

    statuses = wc.gh_api_json(
        f"repos/{args.repo}/commits/{sha}/statuses?per_page=100",
        runner=runner,
        log_path=logs_dir / "gh-statuses.json",
        paginate=True,
    )
    existing = wc.find_existing_statuses(
        statuses or [],
        context=args.context,
        creator_login=args.validator_login or None,
        creator_type="Bot" if args.validator_login else None,
    )
    if existing and not args.allow_existing_status:
        first = existing[0]
        message = (
            f"existing {args.context} status on {sha[:12]}: "
            f"state={first.get('state')} id={first.get('id')} "
            f"desc={first.get('description')!r}"
        )
        if args.pr is not None:
            message += "\n" + wc.next_pr(args.repo, args.pr, "pr status")
        raise wc.WorkflowError(message, exit_code=2)

    checks_payload = wc.gh_api_json(
        f"repos/{args.repo}/commits/{sha}/check-runs?per_page=100",
        runner=runner,
        log_path=logs_dir / "check-runs.json",
        paginate=True,
    )
    check_runs = (checks_payload or {}).get("check_runs", []) if isinstance(checks_payload, dict) else []
    ci_summary = wc.summarize_check_runs(check_runs)

    actual_base = target.pop("pr_base_ref", base_ref)
    if args.pr is not None and target["head_ref"].startswith("release/") and actual_base == "main":
        require_fold_ci(
            args.repo,
            args.pr,
            target,
            statuses or [],
            check_runs,
            logs_dir,
            runner=runner,
            context=args.context,
        )

    if inflight_path is not None:
        wc.append_inflight(inflight_path, "RUNNING", [args.repo, target["ref_label"], sha])

    wc.require_clean_checkout(workdir / "repo", runner=runner, log_path=logs_dir / "pre-status.log")
    repo_dir = wc.ensure_clean_checkout(
        args.repo,
        workdir / "repo",
        sha,
        logs_dir=logs_dir,
        runner=runner,
    )

    log_proc = runner(
        ["git", "-C", str(repo_dir), "log", "--oneline", f"origin/{base_ref}..HEAD"],
        log_path=logs_dir / "git-log.log",
        check=False,
    )
    commits = [ln for ln in log_proc.stdout.splitlines() if ln.strip()]

    diff_proc = runner(
        ["git", "-C", str(repo_dir), "diff", "--stat", f"origin/{base_ref}..HEAD"],
        log_path=logs_dir / "diffstat.log",
        check=False,
    )
    diff_lines = [ln for ln in diff_proc.stdout.splitlines() if ln.strip()]
    diff_summary = diff_lines[-1].strip() if diff_lines else "0 files changed"

    version_info = wc.check_version_consistency(repo_dir)
    merge_info = run_merge_check(repo_dir, base_ref, logs_dir, runner=runner, which_fn=which_fn)
    host_info = run_hostline(
        args.hostline_cmd or os.environ.get("HOSTLINE_CMD"),
        repo_dir,
        logs_dir,
        runner=runner,
    )
    tests_info = run_targeted_tests_list(
        repo_dir,
        base_ref,
        logs_dir,
        runner=runner,
        which_fn=which_fn,
    )

    return {
        "target": target,
        "workdir": str(workdir),
        "repo_dir": str(repo_dir),
        "logs_dir": str(logs_dir),
        "inflight_open_fails": open_fails,
        "existing_validator_statuses": len(existing),
        "acting_role": self_check["acting_role"],
        "ci": ci_summary,
        "commits": commits,
        "diffstat_summary": diff_summary,
        "version": version_info,
        "merge_check": merge_info,
        "hostline": host_info,
        "targeted_tests": tests_info,
    }


def format_compact(result: dict[str, Any]) -> str:
    t = result["target"]
    ci = result["ci"]
    ver = result["version"]
    mc = result["merge_check"]
    hl = result["hostline"]
    tt = result["targeted_tests"]
    lines = [
        f"[ok] target: {t['repo']} {t['ref_label']} sha={t['sha'][:12]} base={t['base_ref']}",
    ]
    if result["inflight_open_fails"]:
        lines.append(f"[warn] inflight: {len(result['inflight_open_fails'])} open FAIL entries")
    counts = ci["counts"]
    lines.append(
        f"[ok] ci: total={ci['total']} success={counts['success']} "
        f"skipped={counts['skipped']} failed={counts['failed']} pending={counts['pending']} "
        f"skip_local_pytest={ci['can_skip_local_full_pytest']} skip_local_pack={ci['can_skip_local_pack']}"
    )
    if ci["highlights"]:
        hi = ", ".join(f"{k}={v}" for k, v in sorted(ci["highlights"].items()))
        lines.append(f"[ok] ci-key: {hi}")
    lines.append(
        f"[ok] git: commits={len(result['commits'])} diff=({result['diffstat_summary']}) "
        f"checkout={result['repo_dir']}"
    )
    ver_tag = "ok" if ver["consistent"] else "warn"
    ver_vals = ", ".join(f"{k}={v}" for k, v in sorted(ver["files"].items())) or "none"
    lines.append(f"[{ver_tag}] version: consistent={ver['consistent']} ({ver_vals})")
    mc_tag = "ok" if mc["ok"] else "warn"
    lines.append(f"[{mc_tag}] merge-check: tool={mc['tool']} {mc['summary']}")
    if hl.get("ran"):
        lines.append(f"[ok] hostline: {hl.get('drift') or hl.get('host')}")
    else:
        lines.append(f"[info] hostline: {hl.get('note', 'skipped')}")
    lines.append(
        f"[ok] targeted-tests: tool={tt['tool']} lines={tt.get('total_lines', 0)} "
        f"logs={result['logs_dir']}"
    )
    pr_match = re.fullmatch(r"pr-([1-9][0-9]*)", t["ref_label"])
    if pr_match and t.get("state") != "branch":
        pr = pr_match.group(1)
        lines.append(wc.next_ci(t["repo"], pr, ci) if mc["ok"] else wc.next_pr(t["repo"], pr, "pr status"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mechanical preflight for validator reviews.")
    p.add_argument("--repo", required=True, help="GitHub repository (OWNER/REPO)")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr", type=int, help="Pull request number")
    target.add_argument("--branch", help="Branch name (pair with --sha to pin)")
    p.add_argument("--sha", help="Expected head commit SHA (full or prefix)")
    p.add_argument("--base", help="Base branch name (defaults to PR base or main)")
    p.add_argument("--workdir", help="Persistent working directory (contains repo/ and logs/)")
    p.add_argument("--inflight", help="Path to validator inflight log file")
    p.add_argument("--hostline-cmd", help="Optional path to hostline script")
    p.add_argument("--context", default="validator", help="Commit status context to guard")
    p.add_argument(
        "--validator-login",
        default="si4ai-validator[bot]",
        help="Validator bot login whose statuses count; creator type must be Bot",
    )
    p.add_argument(
        "--allow-existing-status",
        action="store_true",
        help="Do not stop if a commit status for --context already exists on HEAD",
    )
    p.add_argument("--json", action="store_true", help="Print full JSON summary to stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        wc.github_env()  # fail fast on a broken token helper; run_cmd applies the same env
        result = run_preflight(args)
    except wc.WorkflowError as exc:
        return wc.die(exc)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_compact(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

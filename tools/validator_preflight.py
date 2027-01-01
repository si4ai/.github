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

    if inflight_path is not None:
        wc.append_inflight(inflight_path, "RUNNING", [args.repo, target["ref_label"], sha])

    checks_payload = wc.gh_api_json(
        f"repos/{args.repo}/commits/{sha}/check-runs?per_page=100",
        runner=runner,
        log_path=logs_dir / "check-runs.json",
        paginate=True,
    )
    check_runs = (checks_payload or {}).get("check_runs", []) if isinstance(checks_payload, dict) else []
    ci_summary = wc.summarize_check_runs(check_runs)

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

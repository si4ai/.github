#!/usr/bin/env python3
"""ci_canary: repeatable layer 3 canary checks for the shared ci-core.yml pipeline.

Checks up to 5 end-to-end invariants on a target repository (e.g. agent-efficiency-dashboard):
  1. check_drift      - deterministic drift check passes on local checkout (--root)
  2. pre_ci_fast_fail - a failed hygiene/pre-CI run skipped heavy jobs (pytest*, codeql*, pack)
  3. pr_edit_isolated - editing PR text triggered pr_text without cancelling ci.yml
  4. docs_only_skip   - a docs-only PR run skipped heavy jobs while ci_gate succeeded
  5. push_reuse_zero  - post-merge push to main reused merge_group with 0 test reruns

Standard library only. Defaults to compact Markdown; pass --json or --format json
for machine-readable output.

Exit codes:
  0  every evaluated check passed (SKIP counts as not evaluated)
  1  one or more evaluated checks failed
  2  invalid arguments
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_drift  # noqa: E402
import reuse_pass as rp  # noqa: E402

HEAVY_PREFIXES = ("pytest", "codeql", "pack")
PRE_CI_NAMES = ("hygiene", "hidden_code", "select")


def _base_job_name(name: str) -> str:
    return name.rsplit(" / ", 1)[-1].strip()


def _is_heavy(name: str) -> bool:
    base = _base_job_name(name)
    return any(base == p or base.startswith(p + "_") or base.startswith(p + " ") for p in HEAVY_PREFIXES)


def _is_pre_ci(name: str) -> bool:
    return _base_job_name(name) in PRE_CI_NAMES


def _fetch_run_jobs(fetch: Callable[[str], Any], repo: str, run_id: int | str) -> list[dict[str, Any]]:
    data = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
    return list(data.get("jobs") or []) if isinstance(data, dict) else []


def check_pre_ci_fast_fail(
    fetch: Callable[[str], Any], repo: str, run_id: str
) -> dict[str, Any]:
    """check that a failed pre-CI run never started heavy jobs."""
    jobs = _fetch_run_jobs(fetch, repo, run_id)
    pre_failed = [j["name"] for j in jobs if _is_pre_ci(str(j.get("name") or "")) and j.get("conclusion") == "failure"]
    heavy_ran = [
        j["name"] for j in jobs
        if _is_heavy(str(j.get("name") or "")) and j.get("conclusion") not in ("skipped", None, "")
    ]
    ok = bool(pre_failed) and not heavy_ran
    detail = (
        f"run {run_id}: pre-CI failed={pre_failed}, heavy jobs started={heavy_ran}"
    )
    return {"name": "pre_ci_fast_fail", "status": "PASS" if ok else "FAIL", "detail": detail}


def check_docs_only_skip(
    fetch: Callable[[str], Any], repo: str, run_id: str
) -> dict[str, Any]:
    """check that a docs-only run skipped all heavy jobs and ci_gate succeeded."""
    jobs = _fetch_run_jobs(fetch, repo, run_id)
    gate_ok = any(
        _base_job_name(str(j.get("name") or "")) == "ci_gate" and j.get("conclusion") == "success"
        for j in jobs
    )
    heavy_ran = [
        j["name"] for j in jobs
        if _is_heavy(str(j.get("name") or "")) and j.get("conclusion") not in ("skipped", None, "")
    ]
    ok = gate_ok and not heavy_ran
    detail = f"run {run_id}: ci_gate_ok={gate_ok}, heavy jobs started={heavy_ran}"
    return {"name": "docs_only_skip", "status": "PASS" if ok else "FAIL", "detail": detail}


def check_pr_edit_isolated(
    fetch: Callable[[str], Any], repo: str, pr_number: str
) -> dict[str, Any]:
    """check that a PR text edit ran pr_text without cancelling ci.yml runs on the PR head."""
    pr = fetch(f"/repos/{repo}/pulls/{pr_number}")
    head_sha = str(((pr or {}).get("head") or {}).get("sha") or "")
    if not head_sha:
        return {"name": "pr_edit_isolated", "status": "FAIL", "detail": f"PR #{pr_number} head SHA not found"}
    runs_data = fetch(f"/repos/{repo}/actions/runs?head_sha={head_sha}&per_page=50")
    runs = list((runs_data or {}).get("workflow_runs") or []) if isinstance(runs_data, dict) else []
    ci_cancelled = [
        r.get("id") for r in runs
        if Path(str(r.get("path") or "")).name == "ci.yml" and r.get("conclusion") == "cancelled"
    ]
    pr_text_ran = [
        r.get("id") for r in runs
        if Path(str(r.get("path") or "")).name in ("pr_text.yml", "pr_text_pr.yml")
    ]
    ok = bool(pr_text_ran) and not ci_cancelled
    detail = f"PR #{pr_number} ({head_sha[:12]}): pr_text_runs={pr_text_ran}, cancelled_ci={ci_cancelled}"
    return {"name": "pr_edit_isolated", "status": "PASS" if ok else "FAIL", "detail": detail}


def check_push_reuse_zero(
    fetch: Callable[[str], Any], repo: str, merge_sha: str
) -> dict[str, Any]:
    """check that a post-merge push to main passed ci_gate with 0 test reruns.

    Repos without a merge queue have no merge_group ci.yml run for merge_sha;
    report N/A (no merge queue) instead of failing red.
    """
    mq_data = fetch(f"/repos/{repo}/actions/runs?head_sha={merge_sha}&event=merge_group&per_page=20")
    mq_runs = [
        r for r in (list((mq_data or {}).get("workflow_runs") or []) if isinstance(mq_data, dict) else [])
        if Path(str(r.get("path") or "")).name == "ci.yml"
    ]
    if not mq_runs:
        return {
            "name": "push_reuse_zero",
            "status": "N/A",
            "detail": f"N/A (no merge queue): no merge_group ci.yml run for {merge_sha[:12]}",
        }
    runs_data = fetch(f"/repos/{repo}/actions/runs?head_sha={merge_sha}&event=push&per_page=20")
    runs = [
        r for r in (list((runs_data or {}).get("workflow_runs") or []) if isinstance(runs_data, dict) else [])
        if Path(str(r.get("path") or "")).name == "ci.yml"
    ]
    if not runs:
        return {"name": "push_reuse_zero", "status": "FAIL", "detail": f"no push ci.yml run found for {merge_sha[:12]}"}
    run_id = runs[0].get("id")
    jobs = _fetch_run_jobs(fetch, repo, run_id)
    gate_ok = any(
        _base_job_name(str(j.get("name") or "")) == "ci_gate" and j.get("conclusion") == "success"
        for j in jobs
    )
    tests_reran = [
        j["name"] for j in jobs
        if _base_job_name(str(j.get("name") or "")).startswith("pytest")
        and j.get("conclusion") not in ("skipped", None, "")
    ]
    ok = gate_ok and not tests_reran
    detail = f"push run {run_id} ({merge_sha[:12]}): ci_gate_ok={gate_ok}, pytest_reran={tests_reran}"
    return {"name": "push_reuse_zero", "status": "PASS" if ok else "FAIL", "detail": detail}


def run_canary(
    *,
    repo: str = "",
    root: Path | None = None,
    pre_ci_run: str = "",
    docs_run: str = "",
    edit_pr: str = "",
    merge_sha: str = "",
    fetch: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if root is not None:
        drift = check_drift.check(root)
        checks.append({
            "name": "check_drift",
            "status": "PASS" if drift["ok"] else "FAIL",
            "detail": f"pin={drift['pin'][:12] or 'none'}, findings={len(drift['findings'])}",
        })
    else:
        checks.append({"name": "check_drift", "status": "SKIP", "detail": "pass --root to verify locally"})

    def _need_api(name: str, val: str, fn: Callable[[Callable[[str], Any], str, str], dict[str, Any]]) -> None:
        if not val:
            checks.append({"name": name, "status": "SKIP", "detail": "not requested"})
            return
        if not repo or fetch is None:
            checks.append({"name": name, "status": "FAIL", "detail": "--repo and GH_TOKEN required"})
            return
        checks.append(fn(fetch, repo, val))

    _need_api("pre_ci_fast_fail", pre_ci_run, check_pre_ci_fast_fail)
    _need_api("pr_edit_isolated", edit_pr, check_pr_edit_isolated)
    _need_api("docs_only_skip", docs_run, check_docs_only_skip)
    _need_api("push_reuse_zero", merge_sha, check_push_reuse_zero)

    failed = [c for c in checks if c["status"] == "FAIL"]
    return {"ok": not failed, "repo": repo, "checks": checks}


def format_markdown(report: dict[str, Any]) -> str:
    status = "GREEN" if report["ok"] else "RED"
    lines = [f"## CI canary check: {status}"]
    if report.get("repo"):
        lines.append(f"- **Repo:** `{report['repo']}`")
    for c in report["checks"]:
        lines.append(f"- **{c['status']}** `{c['name']}`: {c['detail']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="si4ai ci canary",
        description="repeatable layer 3 canary checks for the shared ci-core.yml pipeline.",
        epilog=(
            "examples:\n"
            "  si4ai ci canary --root /path/to/aed\n"
            "  si4ai ci canary --repo si4ai/agent-efficiency-dashboard --root . --edit-pr 35\n"
            "Exit codes: 0 = GREEN, 1 = RED, 2 = usage error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--repo", default="", help="GitHub repository (owner/name)")
    p.add_argument("--root", default="", help="local checkout root for deterministic check-drift")
    p.add_argument("--pre-ci-run", default="", help="workflow run ID of a failed pre-CI hygiene/pin run")
    p.add_argument("--edit-pr", default="", help="PR number whose title/body was edited")
    p.add_argument("--docs-run", default="", help="workflow run ID of a docs-only PR run")
    p.add_argument("--merge-sha", default="", help="merged commit SHA on main to verify 0-rerun push reuse")
    p.add_argument("--format", choices=("md", "json"), default="md", help="output format (default: md)")
    p.add_argument("--json", action="store_true", help="shorthand for --format json")
    return p


def main(
    argv: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    fetch: Callable[[str], Any] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    env = dict(os.environ) if env is None else env
    root = Path(args.root) if args.root else None
    if root is not None and not root.is_dir():
        print(f"ci_canary: root {args.root!r} is not a directory", file=sys.stderr)
        return 2
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    api = fetch or ((lambda path: rp.http_fetch(path, token)) if token else None)
    report = run_canary(
        repo=args.repo,
        root=root,
        pre_ci_run=args.pre_ci_run,
        docs_run=args.docs_run,
        edit_pr=args.edit_pr,
        merge_sha=args.merge_sha,
        fetch=api,
    )
    fmt = "json" if args.json else args.format
    if fmt == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_markdown(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

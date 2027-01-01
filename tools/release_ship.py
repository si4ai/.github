#!/usr/bin/env python3
"""Shared deterministic GitHub/CI/pass/tag/branch phases for releases.

Parameterized by --repo so every repository uses one script for the
shared release steps while host-specific install, database, and skill
steps stay in each repository's own tools/.

Subcommands:
  preflight         Reset persistent checkout, hash release doc, confirm
                    release branch and merge-queue ruleset.
  bump-pr           Check version consistency on bump branch, optionally
                    run build/check_pack/smoke, open bump PR and arm
                    auto-merge.
  fold-pr           Open fold PR from release branch into main and
                    summarize CI checks.
  wait-pass         Check or poll for validator success status on SHA.
  enqueue           Verify validator pass on fold PR head and enqueue.
  tag               Verify validator pass, create and push annotated tag.
  wait-pypi         Check or poll release.yml and PyPI artifact digests.
  cut-next-release  Create and push next release branch, confirm ruleset.
  announce          Mark mill cards shipped and send release mill mail.
  close-cards       Post-ship: move shipped cards to done, except cards
                    that need a gardener remeasure (gardener closes those).

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import workflow_common as wc

DEFAULT_VALIDATOR_LOGIN = "si4ai-validator[bot]"
DEFAULT_VALIDATOR_TYPE = "Bot"
MIN_POLL_INTERVAL = 300  # seconds; polling GitHub faster wastes API calls and wakes
RELEASE_DOC_CANDIDATES = (
    "docs/release-flow.md",
    "docs/RELEASE.md",
    "docs/dev/BUILD.md",
    "BUILD.md",
    "RELEASE.md",
)
# Paths a carry-over Pass may differ in between --pass-sha and the tagged sha.
CARRY_ALLOWED_FILES = ("CHANGELOG.md", "pyproject.toml")
CARRY_ALLOWED_NAMES = ("__init__.py", "__version__.py", "_version.py", "VERSION")


def _workdir_and_logs(args: argparse.Namespace, label: str) -> tuple[Path, Path]:
    workdir = Path(args.workdir) if args.workdir else wc.default_workdir("rel", args.repo, label)
    logs_dir = workdir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return workdir, logs_dir


def _find_release_ruleset(
    repo: str,
    branch: str,
    *,
    logs_dir: Path,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any] | None:
    rulesets = wc.gh_api_json(
        f"repos/{repo}/rulesets?per_page=100",
        runner=runner,
        log_path=logs_dir / "rulesets.json",
        paginate=True,
    )
    expected_name = f"merge queue {branch}"
    for rs in rulesets or []:
        if not (isinstance(rs, dict) and rs.get("name") == expected_name):
            continue
        if str(rs.get("enforcement") or "active") != "active":
            continue
        if str(rs.get("target") or "branch") != "branch":
            continue
        detail = rs
        if rs.get("id") is not None and "rules" not in rs:
            detail = wc.gh_api_json(
                f"repos/{repo}/rulesets/{rs['id']}",
                runner=runner,
                log_path=logs_dir / "ruleset-detail.json",
            ) or rs
        if not isinstance(detail, dict):
            detail = rs
        if not _ruleset_covers_branch(detail, branch):
            continue
        if "rules" in detail and not any(
            isinstance(r, dict) and r.get("type") == "merge_queue" for r in detail.get("rules") or []
        ):
            continue
        return detail
    return None


def _ruleset_covers_branch(detail: dict[str, Any], branch: str) -> bool:
    """True when the ruleset's ref conditions include the branch (or do not say)."""
    cond = (detail.get("conditions") or {}).get("ref_name") if isinstance(detail, dict) else None
    if not isinstance(cond, dict):
        return True
    include = [str(x) for x in cond.get("include") or []]
    exclude = [str(x) for x in cond.get("exclude") or []]
    ref = f"refs/heads/{branch}"
    if ref in exclude or branch in exclude:
        return False
    if not include:
        return True
    ok = {ref, branch, "~ALL"}
    if branch == "main":
        ok.add("~DEFAULT_BRANCH")
    return any(x in ok for x in include)


def _check_validator_pass(
    repo: str,
    sha: str,
    *,
    validator_login: str = DEFAULT_VALIDATOR_LOGIN,
    context: str = "validator",
    logs_dir: Path | None = None,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    statuses = wc.gh_api_json(
        f"repos/{repo}/commits/{sha}/statuses?per_page=100",
        runner=runner,
        log_path=(logs_dir / "statuses.json") if logs_dir else None,
        paginate=True,
    )
    matches = wc.find_existing_statuses(statuses or [], context=context)
    trusted = wc.find_existing_statuses(
        statuses or [],
        context=context,
        creator_login=validator_login or None,
        creator_type=DEFAULT_VALIDATOR_TYPE if validator_login else None,
    )
    if not trusted:
        return {"state": "pending", "status": None, "matches": len(matches)}
    latest = wc.latest_status(trusted) or trusted[0]
    return {
        "state": str(latest.get("state") or "pending"),
        "status": latest,
        "matches": len(trusted),
    }


def cmd_preflight(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    branch = args.release_branch or (f"release/{args.version}" if args.version else "main")
    workdir, logs_dir = _workdir_and_logs(args, args.version or branch)
    # Check the persistent checkout BEFORE any fetch, reset or clean: never wipe a dirty tree.
    wc.require_clean_checkout(
        workdir / "repo",
        runner=runner,
        log_path=logs_dir / "preflight-status.log",
    )
    repo_dir = wc.ensure_clean_checkout(
        args.repo,
        workdir / "repo",
        f"origin/{branch}",
        logs_dir=logs_dir,
        runner=runner,
    )
    if wc.checkout_dirty_lines(repo_dir, runner=runner, log_path=logs_dir / "preflight-status-after.log"):
        raise wc.WorkflowError("working tree is dirty after clean reset")

    doc_info: dict[str, Any] = {"found": False, "path": "", "sha256": ""}
    for candidate in RELEASE_DOC_CANDIDATES:
        p = repo_dir / candidate
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
            doc_info = {"found": True, "path": candidate, "sha256": digest}
            break

    head_proc = runner(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        log_path=logs_dir / "preflight-head.log",
        check=True,
    )
    head_sha = head_proc.stdout.strip()
    ruleset = _find_release_ruleset(args.repo, branch, logs_dir=logs_dir, runner=runner)
    ver = wc.check_version_consistency(repo_dir)
    ci_drift: dict[str, Any] = {"checked": False, "ok": True, "pin": "", "findings": []}
    if (repo_dir / ".github" / "workflows" / "ci.yml").is_file():
        import check_drift  # noqa: E402 - sibling module

        dr = check_drift.check(repo_dir)
        ci_drift = {
            "checked": True,
            "ok": bool(dr["ok"]),
            "pin": dr["pin"],
            "findings": list(dr["findings"]),
        }
        if not ci_drift["ok"]:
            raise wc.WorkflowError(
                "CI workflow drift detected during preflight: " + "; ".join(ci_drift["findings"])
            )
    import changelog_generate  # noqa: E402 - sibling module

    changelog_info = changelog_generate.inspect_changelog(
        repo_dir / "CHANGELOG.md",
        args.version,
    )
    return {
        "subcommand": "preflight",
        "repo": args.repo,
        "release_branch": branch,
        "head_sha": head_sha,
        "repo_dir": str(repo_dir),
        "logs_dir": str(logs_dir),
        "clean": True,
        "release_doc": doc_info,
        "ruleset_present": ruleset is not None,
        "ruleset_id": ruleset.get("id") if ruleset else None,
        "version": ver,
        "ci_drift": ci_drift,
        "changelog": changelog_info,
    }


def cmd_bump_pr(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not args.version or not args.release_branch:
        raise wc.WorkflowError("bump-pr requires --version and --release-branch")
    workdir, logs_dir = _workdir_and_logs(args, args.version)
    repo_dir = wc.ensure_clean_checkout(
        args.repo,
        workdir / "repo",
        f"origin/{args.release_branch}",
        logs_dir=logs_dir,
        runner=runner,
    )
    bump_branch = args.bump_branch or f"bump/{args.version}"
    bump_info = _verify_bump_commit(
        repo_dir,
        release_branch=args.release_branch,
        bump_branch=bump_branch,
        version=args.version,
        logs_dir=logs_dir,
        runner=runner,
    )
    ver = bump_info["version_check"]
    import changelog_generate  # noqa: E402 - sibling module

    changelog_info = changelog_generate.inspect_changelog(
        repo_dir / "CHANGELOG.md",
        args.version,
    )
    if getattr(args, "require_changelog", False) and not (
        changelog_info["exists"]
        and changelog_info["has_version"]
        and changelog_info["has_security_provenance"]
    ):
        raise wc.WorkflowError(
            f"bump branch {bump_branch} CHANGELOG.md is missing a stamped ## {changelog_info['version']} "
            f"entry with a ### security & provenance block; run: "
            f"si4ai changelog --repo <checkout> --version {changelog_info['version']} --write",
            exit_code=2,
        )

    extra_checks: list[dict[str, Any]] = []
    for label, cmd_str in (
        ("build", args.build_cmd),
        ("check_pack", args.check_pack_cmd),
        ("smoke", args.smoke_cmd),
    ):
        if not cmd_str:
            continue
        if args.dry_run:
            extra_checks.append({"name": label, "dry_run": True, "cmd": cmd_str})
        else:
            proc = runner(
                shlex.split(cmd_str),
                cwd=repo_dir,
                log_path=logs_dir / f"bump-{label}.log",
                check=True,
            )
            extra_checks.append({"name": label, "exit_code": proc.returncode})

    title = args.title or f"release: bump version to {args.version}"
    body = args.body or f"Bump version to {args.version} on {args.release_branch}."
    pr_url = ""
    if not args.dry_run:
        # Push the verified bump commit, never the release-branch head.
        runner(
            [
                "git",
                "-C",
                str(repo_dir),
                "push",
                "-u",
                "origin",
                f"{bump_info['bump_sha']}:refs/heads/{bump_branch}",
            ],
            log_path=logs_dir / "bump-push.log",
            check=True,
        )
        pr_proc = runner(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                args.repo,
                "--base",
                args.release_branch,
                "--head",
                bump_branch,
                "--title",
                title,
                "--body",
                body,
            ],
            log_path=logs_dir / "bump-pr-create.log",
            check=True,
        )
        pr_url = pr_proc.stdout.strip().splitlines()[-1] if pr_proc.stdout.strip() else ""
        if args.auto_merge and pr_url:
            runner(
                ["gh", "pr", "merge", pr_url, "--repo", args.repo, "--auto", "--merge"],
                log_path=logs_dir / "bump-pr-automerge.log",
                check=True,
            )

    return {
        "subcommand": "bump-pr",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "version": args.version,
        "release_branch": args.release_branch,
        "bump_branch": bump_branch,
        "bump_sha": bump_info["bump_sha"],
        "bump_files": bump_info["files"],
        "version_check": ver,
        "changelog": changelog_info,
        "checks": extra_checks,
        "pr_url": pr_url,
        "logs_dir": str(logs_dir),
    }


def _git_out(
    repo_dir: Path,
    git_args: list[str],
    *,
    logs_dir: Path,
    log_name: str,
    runner: Callable[..., Any],
    check: bool = True,
) -> Any:
    return runner(
        ["git", "-C", str(repo_dir), *git_args],
        log_path=logs_dir / log_name,
        check=check,
    )


def _verify_bump_commit(
    repo_dir: Path,
    *,
    release_branch: str,
    bump_branch: str,
    version: str,
    logs_dir: Path,
    runner: Callable[..., Any],
) -> dict[str, Any]:
    """Find the bump branch and verify it carries a real version-bump commit.

    The bump branch is the local branch if it exists, else origin/<bump_branch>.
    Refuses when it does not exist, when its diff against the release branch is
    empty, or when the version files on it do not all read <version>.
    """
    runner(
        ["git", "-C", str(repo_dir), "fetch", "origin", bump_branch],
        log_path=logs_dir / "bump-fetch.log",
        check=False,
    )
    bump_sha = ""
    for ref in (f"refs/heads/{bump_branch}", f"refs/remotes/origin/{bump_branch}"):
        proc = _git_out(repo_dir, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                        logs_dir=logs_dir, log_name="bump-rev-parse.log", runner=runner, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            bump_sha = proc.stdout.strip()
            break
    if not bump_sha:
        raise wc.WorkflowError(
            f"bump branch {bump_branch} not found locally or on origin; commit the version bump "
            f"on {bump_branch} first (bump-pr does not write the bump itself)",
            exit_code=2,
        )
    diff = _git_out(repo_dir, ["diff", "--name-only", f"origin/{release_branch}...{bump_sha}"],
                    logs_dir=logs_dir, log_name="bump-diff.log", runner=runner)
    files = [ln.strip() for ln in diff.stdout.splitlines() if ln.strip()]
    if not files:
        raise wc.WorkflowError(
            f"bump branch {bump_branch} has an empty diff against {release_branch}: no version-bump commit",
            exit_code=2,
        )
    _git_out(repo_dir, ["checkout", "--detach", bump_sha],
             logs_dir=logs_dir, log_name="bump-checkout.log", runner=runner)
    ver = wc.check_version_consistency(repo_dir)
    want = version.lstrip("v")
    values = set(ver["unique"])
    if not values or values != {want}:
        raise wc.WorkflowError(
            f"bump branch {bump_branch} version files read {sorted(values) or 'nothing'}, expected {want}",
            exit_code=2,
        )
    return {"bump_sha": bump_sha, "files": files, "version_check": ver}


def cmd_fold_pr(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not args.release_branch:
        raise wc.WorkflowError("fold-pr requires --release-branch")
    workdir, logs_dir = _workdir_and_logs(args, args.version or args.release_branch)
    commit = wc.gh_api_json(
        f"repos/{args.repo}/commits/{args.release_branch}",
        runner=runner,
        log_path=logs_dir / "fold-head.json",
    )
    head_sha = str(commit["sha"])
    if args.sha and not head_sha.lower().startswith(args.sha.lower()):
        raise wc.WorkflowError(
            f"release branch {args.release_branch} head mismatch: expected {args.sha}, got {head_sha}"
        )

    title = args.title or f"release: fold {args.release_branch} into {args.base}"
    body = ""
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8", errors="replace")
    else:
        body = f"Fold {args.release_branch} ({head_sha[:12]}) into {args.base}."

    pr_url = ""
    if not args.dry_run:
        proc = runner(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                args.repo,
                "--base",
                args.base,
                "--head",
                args.release_branch,
                "--title",
                title,
                "--body",
                body,
            ],
            log_path=logs_dir / "fold-pr-create.log",
            check=True,
        )
        pr_url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""

    checks_payload = wc.gh_api_json(
        f"repos/{args.repo}/commits/{head_sha}/check-runs?per_page=100",
        runner=runner,
        log_path=logs_dir / "fold-check-runs.json",
        paginate=True,
    )
    ci_summary = wc.summarize_check_runs(
        (checks_payload or {}).get("check_runs", []) if isinstance(checks_payload, dict) else []
    )
    return {
        "subcommand": "fold-pr",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "release_branch": args.release_branch,
        "base": args.base,
        "head_sha": head_sha,
        "pr_url": pr_url,
        "ci": ci_summary,
        "logs_dir": str(logs_dir),
    }


def cmd_wait_pass(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    if not args.sha or not wc.SHA_RE.match(args.sha):
        raise wc.WorkflowError("wait-pass requires a 40-char --sha")
    _, logs_dir = _workdir_and_logs(args, args.sha[:12])
    deadline = time.monotonic() + max(0, args.timeout)
    poll_interval = max(MIN_POLL_INTERVAL, args.poll_interval)
    while True:
        res = _check_validator_pass(
            args.repo,
            args.sha,
            validator_login=args.validator_login,
            logs_dir=logs_dir,
            runner=runner,
        )
        state = res["state"]
        if state == "success":
            st = res["status"] or {}
            return {
                "subcommand": "wait-pass",
                "repo": args.repo,
                "sha": args.sha,
                "state": "success",
                "status_id": st.get("id"),
                "description": st.get("description", ""),
            }
        if state in ("failure", "error"):
            st = res["status"] or {}
            raise wc.WorkflowError(
                f"validator status on {args.sha[:12]} is {state}: {st.get('description', '')}",
                exit_code=1,
            )
        if time.monotonic() >= deadline or args.timeout <= 0:
            raise wc.WorkflowError(
                f"no validator success status yet on {args.sha[:12]} (state={state})",
                exit_code=3,
            )
        sleep_fn(poll_interval)


def cmd_enqueue(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not args.pr:
        raise wc.WorkflowError("enqueue requires --pr NUM")
    _, logs_dir = _workdir_and_logs(args, f"pr-{args.pr}")
    pr_data = wc.gh_api_json(
        f"repos/{args.repo}/pulls/{args.pr}",
        runner=runner,
        log_path=logs_dir / "enqueue-pr.json",
    )
    head_sha = str(pr_data["head"]["sha"])
    base_ref = str((pr_data.get("base") or {}).get("ref") or "")
    if base_ref != "main":
        raise wc.WorkflowError(
            f"refusing to enqueue PR #{args.pr}: base is {base_ref or 'unknown'}, expected main\n"
            + wc.next_pr(args.repo, args.pr, "pr status"),
            exit_code=2,
        )
    if args.sha and head_sha.lower() != args.sha.lower():
        raise wc.WorkflowError(
            f"PR #{args.pr} head mismatch: expected {args.sha}, got {head_sha}\n"
            + wc.next_pr(args.repo, args.pr, "pr status")
        )
    pass_info = _check_validator_pass(
        args.repo,
        head_sha,
        validator_login=args.validator_login,
        logs_dir=logs_dir,
        runner=runner,
    )
    if pass_info["state"] != "success":
        raise wc.WorkflowError(
            f"refusing to enqueue PR #{args.pr}: validator status on {head_sha[:12]} is {pass_info['state']}\n"
            + wc.next_pr(args.repo, args.pr, "pr status"),
            exit_code=2,
        )
    enqueued = False
    if not args.dry_run:
        runner(
            [
                "gh", "pr", "merge", str(args.pr), "--repo", args.repo,
                "--auto", "--merge", "--match-head-commit", head_sha,
            ],
            log_path=logs_dir / "enqueue-merge.log",
            check=True,
        )
        enqueued = True
    return {
        "subcommand": "enqueue",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "pr": args.pr,
        "base": base_ref,
        "head_sha": head_sha,
        "validator_status_id": (pass_info["status"] or {}).get("id"),
        "enqueued": enqueued,
        "logs_dir": str(logs_dir),
    }


def cmd_tag(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not args.version or not args.sha or not wc.SHA_RE.match(args.sha):
        raise wc.WorkflowError("tag requires --version and a 40-char --sha")
    workdir, logs_dir = _workdir_and_logs(args, args.version)
    pass_sha = args.pass_sha or args.sha
    pass_info = _check_validator_pass(
        args.repo,
        pass_sha,
        validator_login=args.validator_login,
        logs_dir=logs_dir,
        runner=runner,
    )
    if pass_info["state"] != "success":
        raise wc.WorkflowError(
            f"refusing to tag {args.version if args.version.startswith('v') else 'v' + args.version}: "
            f"validator status on {pass_sha[:12]} is {pass_info['state']}",
            exit_code=2,
        )
    carry = _check_carry_over(args.repo, pass_sha, args.sha, logs_dir=logs_dir, runner=runner)
    tag_name = args.version if args.version.startswith("v") else f"v{args.version}"
    tag_msg = args.message or f"Release {tag_name}"
    pushed = False
    if not args.dry_run:
        repo_dir = wc.ensure_clean_checkout(
            args.repo,
            workdir / "repo",
            args.sha,
            logs_dir=logs_dir,
            runner=runner,
        )
        runner(
            ["git", "-C", str(repo_dir), "tag", "-a", tag_name, args.sha, "-m", tag_msg],
            log_path=logs_dir / "git-tag.log",
            check=True,
        )
        runner(
            ["git", "-C", str(repo_dir), "push", "origin", f"refs/tags/{tag_name}"],
            log_path=logs_dir / "git-push-tag.log",
            check=True,
        )
        pushed = True
    return {
        "subcommand": "tag",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "tag": tag_name,
        "sha": args.sha,
        "pass_sha": pass_sha,
        "carry_over": carry,
        "validator_status_id": (pass_info["status"] or {}).get("id"),
        "pushed": pushed,
        "logs_dir": str(logs_dir),
    }


def _carry_allowed(path: str) -> bool:
    """Only changelog and version files may change between the Pass sha and the tag sha."""
    name = path.rsplit("/", 1)[-1]
    if path in CARRY_ALLOWED_FILES or name == "CHANGELOG.md":
        return True
    return name in CARRY_ALLOWED_NAMES


def _check_carry_over(
    repo: str,
    pass_sha: str,
    sha: str,
    *,
    logs_dir: Path,
    runner: Callable[..., Any],
) -> dict[str, Any]:
    """Carry-over rule: a Pass on another sha counts only if the diff to sha is changelog/version only."""
    if pass_sha.lower() == sha.lower():
        return {"needed": False, "files": [], "ok": True}
    cmp_data = wc.gh_api_json(
        f"repos/{repo}/compare/{pass_sha}...{sha}",
        runner=runner,
        log_path=logs_dir / "tag-carry-compare.json",
    )
    if not isinstance(cmp_data, dict):
        raise wc.WorkflowError(f"could not compare {pass_sha[:12]}...{sha[:12]} for carry-over", exit_code=2)
    status = str(cmp_data.get("status") or "")
    files: list[str] = []
    for f in cmp_data.get("files") or []:
        if isinstance(f, dict):
            files.append(str(f.get("filename") or ""))
            if f.get("previous_filename"):
                files.append(str(f["previous_filename"]))
    if status not in ("ahead", "identical"):
        raise wc.WorkflowError(
            f"refusing carry-over: {sha[:12]} is {status or 'not'} relative to pass sha {pass_sha[:12]} "
            "(the tagged sha must descend from the passed sha)",
            exit_code=2,
        )
    bad = sorted({f for f in files if f and not _carry_allowed(f)})
    if bad:
        raise wc.WorkflowError(
            f"refusing carry-over from pass sha {pass_sha[:12]} to {sha[:12]}: non-changelog/version changes: "
            + ", ".join(bad[:10]),
            exit_code=2,
        )
    if len(cmp_data.get("files") or []) >= 300:
        raise wc.WorkflowError("refusing carry-over: compare lists 300 files (API cap), diff too large to verify", exit_code=2)
    return {"needed": True, "files": sorted(set(files)), "ok": True}


def _fetch_pypi_json(package: str, version: str) -> dict[str, Any] | None:
    url = f"https://pypi.org/pypi/{package}/{version}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise wc.WorkflowError(f"PyPI query failed ({exc.code}): {url}") from exc
    except urllib.error.URLError as exc:
        raise wc.WorkflowError(f"PyPI query failed: {exc}") from exc


def cmd_wait_pypi(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
    pypi_fetcher: Callable[[str, str], dict[str, Any] | None] = _fetch_pypi_json,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    if not args.version:
        raise wc.WorkflowError("wait-pypi requires --version")
    package = args.package or args.repo.split("/")[-1]
    tag_name = args.version if args.version.startswith("v") else f"v{args.version}"
    _, logs_dir = _workdir_and_logs(args, args.version)

    deadline = time.monotonic() + max(0, args.timeout)
    run_info: dict[str, Any] = {}
    while True:
        runs_payload = wc.gh_api_json(
            f"repos/{args.repo}/actions/workflows/{args.workflow}/runs?per_page=100",
            runner=runner,
            log_path=logs_dir / "release-runs.json",
        )
        runs = (runs_payload or {}).get("workflow_runs", []) if isinstance(runs_payload, dict) else []
        matched = next(
            (r for r in runs if isinstance(r, dict) and r.get("head_branch") == tag_name),
            None,
        )
        if matched:
            run_info = {
                "id": matched.get("id"),
                "status": matched.get("status"),
                "conclusion": matched.get("conclusion"),
                "html_url": matched.get("html_url"),
            }
            if matched.get("status") == "completed" and matched.get("conclusion") != "success":
                message = f"{args.workflow} run {matched.get('id')} finished with {matched.get('conclusion')}"
                if matched.get("id"):
                    message += f"\nnext: si4ai ci wait --run {matched['id']} --repo {args.repo}"
                raise wc.WorkflowError(message)
        pypi_data = pypi_fetcher(package, args.version.lstrip("v"))
        if pypi_data is not None and (not matched or matched.get("conclusion") == "success"):
            digests = {
                u.get("packagetype", "file"): {
                    "filename": u.get("filename"),
                    "sha256": (u.get("digests") or {}).get("sha256"),
                }
                for u in (pypi_data.get("urls") or [])
                if isinstance(u, dict)
            }
            return {
                "subcommand": "wait-pypi",
                "repo": args.repo,
                "package": package,
                "version": args.version.lstrip("v"),
                "workflow_run": run_info,
                "pypi_url": f"https://pypi.org/project/{package}/{args.version.lstrip('v')}/",
                "artifacts": digests,
            }
        if time.monotonic() >= deadline or args.timeout <= 0:
            message = f"{package}=={args.version} not ready on PyPI (workflow={run_info})"
            if run_info.get("id") and run_info.get("status") != "completed":
                message += f"\nnext: si4ai ci wait --run {run_info['id']} --repo {args.repo}"
            raise wc.WorkflowError(message, exit_code=3)
        sleep_fn(max(MIN_POLL_INTERVAL, args.poll_interval))


def cmd_cut_next_release(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not args.next_branch:
        raise wc.WorkflowError("cut-next-release requires --next-branch (e.g. release/0.3.3)")
    workdir, logs_dir = _workdir_and_logs(args, args.next_branch)
    from_ref = args.from_ref or "origin/main"
    pushed = False
    if not args.dry_run:
        repo_dir = wc.ensure_clean_checkout(
            args.repo,
            workdir / "repo",
            from_ref,
            logs_dir=logs_dir,
            runner=runner,
        )
        runner(
            [
                "git",
                "-C",
                str(repo_dir),
                "push",
                "origin",
                f"HEAD:refs/heads/{args.next_branch}",
            ],
            log_path=logs_dir / "cut-next-push.log",
            check=True,
        )
        pushed = True
    ruleset = _find_release_ruleset(args.repo, args.next_branch, logs_dir=logs_dir, runner=runner)
    return {
        "subcommand": "cut-next-release",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "next_branch": args.next_branch,
        "from_ref": from_ref,
        "pushed": pushed,
        "ruleset_present": ruleset is not None,
        "ruleset_id": ruleset.get("id") if ruleset else None,
        "logs_dir": str(logs_dir),
    }


def cmd_announce(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    office = args.office or os.environ.get("MILL_OFFICE")
    card_cmds: list[list[str]] = []
    for card_id in args.card or []:
        cmd = ["mill", "connect"]
        if office:
            cmd.extend(["--office", office])
        cmd.extend(["-r", args.roster, args.desk, "--", "mill", "pass", args.roster, str(card_id)])
        card_cmds.append(cmd)
        if not args.dry_run:
            runner(cmd, check=True)

    body_text = ""
    if args.body_file:
        body_text = Path(args.body_file).read_text(encoding="utf-8", errors="replace")
    else:
        body_text = (
            f"{args.repo} {args.version or ''} shipped"
            f"{(' @ ' + args.sha[:12]) if args.sha else ''}.\n"
        )

    mail_argv: list[str] = []
    mail_sent = False
    if args.to_desk or args.copy_desk or args.room:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="release-mail-",
            suffix=".txt",
            delete=False,
        ) as tmp:
            tmp.write(body_text)
            tmp_path = Path(tmp.name)
        try:
            mail_argv = wc.build_mill_send_argv(
                desk=args.desk,
                roster=args.roster,
                office=office,
                to_desks=args.to_desk or [],
                copy_desks=args.copy_desk or [],
                room=args.room,
                body_file=tmp_path,
            )
            if not args.dry_run:
                runner(mail_argv, check=True)
                mail_sent = True
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "subcommand": "announce",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "version": args.version,
        "cards": list(args.card or []),
        "card_commands": card_cmds,
        "mail_sent": mail_sent,
        "mail_command": mail_argv,
    }


def _mill_prefix(args: argparse.Namespace, office: str | None) -> list[str]:
    cmd = ["mill", "connect"]
    if office:
        cmd.extend(["--office", office])
    cmd.extend(["-r", args.roster, args.desk, "--", "mill"])
    return cmd


def _card_ids(values: list[str], flag: str) -> list[str]:
    ids: list[str] = []
    for raw in values:
        cid = str(raw).strip()
        if not cid.isdigit():
            raise wc.WorkflowError(f"{flag} expects numeric card IDs, got: {raw}")
        if cid not in ids:
            ids.append(cid)
    return ids


def _read_card(
    args: argparse.Namespace,
    office: str | None,
    card_id: str,
    runner: Callable[..., Any],
) -> dict[str, Any]:
    cmd = _mill_prefix(args, office) + ["todo", args.roster, card_id, "--full"]
    proc = runner(cmd, check=False)
    if proc.returncode != 0:
        raise wc.WorkflowError(f"cannot read card {card_id}: {(proc.stderr or proc.stdout).strip()}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise wc.WorkflowError(f"cannot parse card {card_id} reply") from exc
    rows = data.get("result") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not data.get("ok") or not rows:
        raise wc.WorkflowError(f"card {card_id} not found on roster {args.roster}")
    return rows[0]


def cmd_close_cards(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    """Close shipped cards that do not need a gardener remeasure.

    Per docs/release-flow.md ("Outcome remeasure, card closing and issue
    handoff"): gardener closes cards that require a remeasure once
    verified; the release desk closes all other shipped cards in the
    release scope at post-ship. Closing is `mill pass ROSTER ID --done`.

    Cards named with --remeasure-card are never closed here. Every other
    --card is read first and closed only while it is `shipped`; a card
    already `done` is skipped, and any other status is reported as not
    closed. --dry-run reads card status the same way and lists only the
    shipped cards as closed. Nothing is written on --dry-run.
    """
    office = args.office or os.environ.get("MILL_OFFICE")
    cards = _card_ids(list(args.card or []), "--card")
    remeasure = _card_ids(list(args.remeasure_card or []), "--remeasure-card")
    if not cards and not remeasure:
        raise wc.WorkflowError("close-cards needs at least one --card or --remeasure-card")

    closed: list[str] = []
    left_for_gardener: list[str] = []
    skipped: dict[str, str] = {}
    commands: list[list[str]] = []

    for cid in remeasure:
        left_for_gardener.append(cid)
    for cid in cards:
        if cid in remeasure:
            continue
        # --dry-run reads each card like a live run, so closed lists only
        # cards that are shipped now; it just skips the closing write.
        card = _read_card(args, office, cid, runner)
        status = str(card.get("status") or "")
        if status == "done":
            skipped[cid] = "already done"
            continue
        if status != "shipped":
            skipped[cid] = f"status {status or 'unknown'}, not shipped"
            continue
        cmd = _mill_prefix(args, office) + ["pass", args.roster, cid, "--done"]
        if args.evidence:
            cmd.extend(["--evidence", args.evidence])
        commands.append(cmd)
        if not args.dry_run:
            runner(cmd, check=True)
        closed.append(cid)

    return {
        "subcommand": "close-cards",
        "dry_run": args.dry_run,
        "repo": args.repo,
        "version": args.version,
        "closed": closed,
        "left_for_gardener": left_for_gardener,
        "skipped": skipped,
        "card_commands": commands,
    }


def format_compact(result: dict[str, Any]) -> str:
    summary = _format_compact(result)
    if result.get("dry_run"):
        return summary
    sub = result.get("subcommand")
    hint = ""
    if sub in ("bump-pr", "fold-pr"):
        pr = wc.pr_number_from_url(result.get("pr_url"))
        if pr:
            if sub == "bump-pr":
                hint = wc.next_pr(result["repo"], pr, "ci wait")
            else:
                hint = wc.next_ci(result["repo"], pr, result["ci"])
    elif sub == "enqueue" and result.get("enqueued"):
        hint = wc.next_pr(result["repo"], result["pr"], "pr status")
    return f"{summary}\n{hint}" if hint else summary


def _format_compact(result: dict[str, Any]) -> str:
    sub = result.get("subcommand", "release")
    tag = "dry-run" if result.get("dry_run") else "ok"
    if sub == "preflight":
        doc = result["release_doc"]
        drift = result.get("ci_drift") or {}
        if not drift.get("checked"):
            drift_s = "unchecked"
        elif drift.get("ok"):
            drift_s = "ok"
        else:
            findings = drift.get("findings") or []
            drift_s = f"RED({len(findings)}: {'; '.join(findings[:2])})"
        ch = result.get("changelog") or {}
        ch_suffix = ""
        if ch:
            if ch.get("has_version") and ch.get("has_security_provenance"):
                ch_s = "ok"
            elif ch.get("exists"):
                ch_s = "unstamped"
            else:
                ch_s = "missing"
            ch_suffix = f" changelog={ch_s}"
        return (
            f"[{tag}] preflight: {result['repo']} branch={result['release_branch']} "
            f"sha={result['head_sha'][:12]} clean={result['clean']} "
            f"doc={doc['path'] or 'none'}({doc['sha256']}) "
            f"ruleset={result['ruleset_present']} version_ok={result['version']['consistent']} "
            f"drift={drift_s}{ch_suffix}"
        )
    if sub == "bump-pr":
        return (
            f"[{tag}] bump-pr: {result['repo']} {result['bump_branch']}->{result['release_branch']} "
            f"version={result['version']} pr={result['pr_url'] or 'dry-run'} "
            f"checks={len(result['checks'])}"
        )
    if sub == "fold-pr":
        counts = result["ci"]["counts"]
        return (
            f"[{tag}] fold-pr: {result['repo']} {result['release_branch']}->{result['base']} "
            f"sha={result['head_sha'][:12]} pr={result['pr_url'] or 'dry-run'} "
            f"ci=(ok={counts['success']} fail={counts['failed']} pend={counts['pending']})"
        )
    if sub == "wait-pass":
        return (
            f"[ok] wait-pass: {result['repo']} sha={result['sha'][:12]} "
            f"state={result['state']} id={result['status_id']}"
        )
    if sub == "enqueue":
        return (
            f"[{tag}] enqueue: {result['repo']} pr=#{result['pr']} "
            f"sha={result['head_sha'][:12]} pass_id={result['validator_status_id']} "
            f"enqueued={result['enqueued']}"
        )
    if sub == "tag":
        return (
            f"[{tag}] tag: {result['repo']} {result['tag']} sha={result['sha'][:12]} "
            f"pass_id={result['validator_status_id']} pushed={result['pushed']}"
        )
    if sub == "wait-pypi":
        arts = ", ".join(
            f"{k}={v['sha256'][:12]}" for k, v in sorted(result["artifacts"].items()) if v.get("sha256")
        )
        return (
            f"[ok] wait-pypi: {result['package']}=={result['version']} "
            f"run={result['workflow_run'].get('id')} artifacts=({arts})"
        )
    if sub == "cut-next-release":
        return (
            f"[{tag}] cut-next-release: {result['repo']} {result['next_branch']} "
            f"from={result['from_ref']} pushed={result['pushed']} ruleset={result['ruleset_present']}"
        )
    if sub == "announce":
        return (
            f"[{tag}] announce: {result['repo']} version={result['version']} "
            f"cards={len(result['cards'])} mail_sent={result['mail_sent']}"
        )
    if sub == "close-cards":
        skipped = ",".join(f"{k}:{v}" for k, v in result["skipped"].items()) or "none"
        return (
            f"[{tag}] close-cards: {result['repo']} version={result['version']} "
            f"closed={','.join(result['closed']) or 'none'} "
            f"left_for_gardener={','.join(result['left_for_gardener']) or 'none'} "
            f"skipped={skipped}"
        )
    return json.dumps(result, sort_keys=True)


def _add_shared_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", required=True, help="GitHub repository (OWNER/REPO)")
    p.add_argument("--version", help="Release version (e.g. 0.3.2 or 0.8.25rc1)")
    p.add_argument("--release-branch", help="Release branch (e.g. release/0.3.2)")
    p.add_argument("--sha", help="Exact commit SHA")
    p.add_argument("--prev-version", help="Previous version for reference/notes")
    p.add_argument("--workdir", help="Persistent clean checkout root directory")
    p.add_argument("--dry-run", action="store_true", help="Do not mutate git/GitHub/mill")
    p.add_argument("--json", action="store_true", help="Print JSON summary to stdout")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Shared release workflow phases.")
    sub = root.add_subparsers(dest="subcommand", required=True)

    p_pre = sub.add_parser("preflight", help="Reset checkout, verify clean tree, doc, and ruleset")
    _add_shared_args(p_pre)

    p_bump = sub.add_parser("bump-pr", help="Verify bump, run checks, open bump PR onto release branch")
    _add_shared_args(p_bump)
    p_bump.add_argument("--bump-branch", help="Head branch name for bump PR")
    p_bump.add_argument("--build-cmd", help="Optional build command")
    p_bump.add_argument("--check-pack-cmd", help="Optional check_pack command")
    p_bump.add_argument("--smoke-cmd", help="Optional smoke command")
    p_bump.add_argument("--title", help="Override bump PR title")
    p_bump.add_argument("--body", help="Override bump PR body")
    p_bump.add_argument("--auto-merge", action="store_true", default=True, help="Arm auto-merge")
    p_bump.add_argument("--no-auto-merge", dest="auto_merge", action="store_false")
    p_bump.add_argument(
        "--require-changelog",
        action="store_true",
        help="Fail closed if CHANGELOG.md lacks a stamped ## <version> entry with ### security & provenance",
    )

    p_fold = sub.add_parser("fold-pr", help="Open fold PR from release branch into main")
    _add_shared_args(p_fold)
    p_fold.add_argument("--base", default="main", help="Target base branch (default main)")
    p_fold.add_argument("--title", help="Override fold PR title")
    p_fold.add_argument("--body-file", help="File with fold PR body")

    p_wait = sub.add_parser("wait-pass", help="Check or poll for validator pass on SHA")
    _add_shared_args(p_wait)
    p_wait.add_argument("--validator-login", default=DEFAULT_VALIDATOR_LOGIN)
    p_wait.add_argument("--timeout", type=int, default=0, help="Seconds to poll (0 = check once)")
    p_wait.add_argument("--poll-interval", type=int, default=MIN_POLL_INTERVAL, help="Seconds between polls (at least 300)")

    p_enq = sub.add_parser("enqueue", help="Verify validator pass and enqueue fold PR")
    _add_shared_args(p_enq)
    p_enq.add_argument("--pr", type=int, required=True, help="Fold PR number")
    p_enq.add_argument("--validator-login", default=DEFAULT_VALIDATOR_LOGIN)

    p_tag = sub.add_parser("tag", help="Verify validator pass and push annotated release tag")
    _add_shared_args(p_tag)
    p_tag.add_argument("--pass-sha", help="SHA carrying validator pass if different from tagged SHA")
    p_tag.add_argument("--message", help="Annotated tag message")
    p_tag.add_argument("--validator-login", default=DEFAULT_VALIDATOR_LOGIN)

    p_pypi = sub.add_parser("wait-pypi", help="Verify release.yml green and PyPI wheel/sdist digests")
    _add_shared_args(p_pypi)
    p_pypi.add_argument("--package", help="PyPI package name (defaults to repo name)")
    p_pypi.add_argument("--workflow", default="release.yml", help="Release workflow filename")
    p_pypi.add_argument("--timeout", type=int, default=0, help="Seconds to poll (0 = check once)")
    p_pypi.add_argument("--poll-interval", type=int, default=MIN_POLL_INTERVAL, help="Seconds between polls (at least 300)")

    p_cut = sub.add_parser("cut-next-release", help="Cut next release branch and confirm ruleset")
    _add_shared_args(p_cut)
    p_cut.add_argument("--next-branch", required=True, help="Next release branch name")
    p_cut.add_argument("--from-ref", default="origin/main", help="Source ref (default origin/main)")

    p_ann = sub.add_parser("announce", help="Mark mill cards shipped and send release mill mail")
    _add_shared_args(p_ann)
    p_ann.add_argument("--card", action="append", default=[], help="Card ID to mark shipped (repeatable)")
    p_ann.add_argument("--to-desk", action="append", default=[], help="Desk to wake (repeatable)")
    p_ann.add_argument("--copy-desk", action="append", default=[], help="Desk to copy (repeatable)")
    p_ann.add_argument("--room", help="Optional mill room")
    p_ann.add_argument("--office", help="Mill office name (defaults to MILL_OFFICE env var)")
    p_ann.add_argument("--roster", default="the-mill", help="Mill roster name")
    p_ann.add_argument("--desk", default="release", help="Sending desk name")
    p_ann.add_argument("--body-file", help="File containing release announcement body")

    p_close = sub.add_parser(
        "close-cards",
        help="Post-ship: close shipped cards that need no gardener remeasure",
    )
    _add_shared_args(p_close)
    p_close.add_argument("--card", action="append", default=[], help="Shipped card ID in the release scope (repeatable)")
    p_close.add_argument(
        "--remeasure-card",
        action="append",
        default=[],
        help="Card ID that requires a gardener remeasure; left shipped for gardener to close (repeatable)",
    )
    p_close.add_argument("--evidence", help="Evidence text stored on each closed card")
    p_close.add_argument("--office", help="Mill office name (defaults to MILL_OFFICE env var)")
    p_close.add_argument("--roster", default="the-mill", help="Mill roster name")
    p_close.add_argument("--desk", default="release", help="Acting desk name")

    return root


DISPATCH = {
    "preflight": cmd_preflight,
    "bump-pr": cmd_bump_pr,
    "fold-pr": cmd_fold_pr,
    "wait-pass": cmd_wait_pass,
    "enqueue": cmd_enqueue,
    "tag": cmd_tag,
    "wait-pypi": cmd_wait_pypi,
    "cut-next-release": cmd_cut_next_release,
    "announce": cmd_announce,
    "close-cards": cmd_close_cards,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        wc.github_env()  # fail fast on a broken token helper; run_cmd applies the same env
        result = DISPATCH[args.subcommand](args)
    except wc.WorkflowError as exc:
        return wc.die(exc)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_compact(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Post a validator commit status, update inflight, and send mill mail.

Re-verifies that the target PR/branch head SHA has not moved and that no
existing commit status for --context exists on --sha before mutating.
Line 1 of the outgoing mill mail always carries repo, ref, SHA, state,
and the posted GitHub status ID.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

import workflow_common as wc

VALIDATOR_TYPE = "Bot"
DEFAULT_TO_DESKS = {"success": ["builder", "release"], "failure": ["builder"]}


def verify_head_unchanged(
    repo: str,
    sha: str,
    *,
    pr: int | None,
    branch: str | None,
    runner: Callable[..., Any] = wc.run_cmd,
) -> str:
    """Return a short ref label and confirm remote head still equals sha."""
    if pr is not None:
        data = wc.gh_api_json(f"repos/{repo}/pulls/{pr}", runner=runner)
        head = str(data["head"]["sha"])
        if head.lower() != sha.lower():
            raise wc.WorkflowError(
                f"PR #{pr} head moved: expected {sha}, remote is {head}"
            )
        return f"pr-{pr}"
    if branch is not None:
        data = wc.gh_api_json(f"repos/{repo}/commits/{branch}", runner=runner)
        head = str(data["sha"])
        if head.lower() != sha.lower():
            raise wc.WorkflowError(
                f"branch {branch} head moved: expected {sha}, remote is {head}"
            )
        return branch
    return sha[:12]


def load_mail_body(
    *,
    repo: str,
    ref_label: str,
    sha: str,
    state: str,
    status_id: Any,
    description: str,
    body_file: str | None,
    note: str | None,
) -> str:
    """Build mill mail body with status ID on line 1."""
    header = f"{repo} {ref_label} {sha} validator:{state} status_id={status_id}"
    extra = ""
    if body_file:
        p = Path(body_file)
        if not p.is_file():
            raise wc.WorkflowError(f"verdict/body file not found: {body_file}")
        extra = p.read_text(encoding="utf-8", errors="replace").strip()
    elif note:
        extra = note.strip()
    else:
        extra = description.strip()
    return f"{header}\n\n{extra}\n"


def run_post(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not wc.SHA_RE.match(args.sha):
        raise wc.WorkflowError(f"--sha must be a 40-char hex SHA, got: {args.sha}")
    if not args.description or len(args.description) > 140:
        raise wc.WorkflowError("--description must be 1..140 characters")

    ref_label = verify_head_unchanged(
        args.repo,
        args.sha,
        pr=args.pr,
        branch=args.branch,
        runner=runner,
    )

    statuses = wc.gh_api_json(
        f"repos/{args.repo}/commits/{args.sha}/statuses?per_page=100",
        runner=runner,
        paginate=True,
    )
    # Only the Validator bot's own statuses count; a user look-alike is ignored.
    existing = wc.find_existing_statuses(
        statuses or [],
        context=args.context,
        creator_login=args.validator_login or None,
        creator_type=VALIDATOR_TYPE if args.validator_login else None,
    )
    previous = wc.latest_status(existing)
    # A newer verdict (or a body-only re-check) on the same SHA is allowed: commit
    # statuses are append-only and the newest one decides.

    fields = {
        "state": args.state,
        "context": args.context,
        "description": args.description,
    }
    if args.target_url:
        fields["target_url"] = args.target_url

    endpoint = f"repos/{args.repo}/statuses/{args.sha}"
    posted_new = True
    if args.dry_run:
        status_id: Any = "DRY_RUN"
    elif (
        previous is not None
        and str(previous.get("state")) == args.state
        and str(previous.get("description") or "") == args.description
        and not args.repost_same
    ):
        # Same verdict already posted: keep it, still update inflight and send mail.
        status_id = previous.get("id")
        posted_new = False
    else:
        posted = wc.gh_api_json(endpoint, method="POST", fields=fields, runner=runner)
        status_id = posted.get("id") if isinstance(posted, dict) else None

    inflight_line = ""
    if args.inflight:
        if args.dry_run:
            inflight_line = f"DONE {wc.utc_now_iso()} {args.repo} {args.sha} {args.state} {status_id}"
        else:
            inflight_line = wc.append_inflight(
                Path(args.inflight),
                "DONE",
                [args.repo, args.sha, args.state, str(status_id)],
            )

    mail_argv: list[str] = []
    mail_sent = False
    office = args.office or os.environ.get("MILL_OFFICE")
    to_desks = list(args.to_desk or [])
    copy_desks = list(args.copy_desk or [])
    if not to_desks and not copy_desks and not args.room:
        to_desks = list(DEFAULT_TO_DESKS.get(args.state, ["builder"]))
    mail_body = load_mail_body(
        repo=args.repo,
        ref_label=ref_label,
        sha=args.sha,
        state=args.state,
        status_id=status_id,
        description=args.description,
        body_file=args.body_file,
        note=args.note,
    )
    if not args.skip_mail and (to_desks or copy_desks or args.room):
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="validator-mail-",
            suffix=".txt",
            delete=False,
        ) as tmp:
            tmp.write(mail_body)
            tmp_path = Path(tmp.name)
        try:
            mail_argv = wc.build_mill_send_argv(
                desk=args.desk,
                roster=args.roster,
                office=office,
                to_desks=to_desks,
                copy_desks=copy_desks,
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
        "dry_run": args.dry_run,
        "repo": args.repo,
        "ref": ref_label,
        "sha": args.sha,
        "state": args.state,
        "context": args.context,
        "status_id": status_id,
        "posted_new": posted_new,
        "previous_status_id": (previous or {}).get("id"),
        "to_desks": to_desks,
        "copy_desks": copy_desks,
        "status_endpoint": endpoint,
        "status_fields": fields,
        "inflight_line": inflight_line,
        "mail_sent": mail_sent,
        "mail_command": mail_argv,
        "mail_first_line": mail_body.splitlines()[0],
    }


def format_compact(result: dict[str, Any]) -> str:
    tag = "dry-run" if result["dry_run"] else "ok"
    lines = [
        f"[{tag}] status: {result['repo']} {result['ref']} sha={result['sha'][:12]} "
        f"context={result['context']} state={result['state']} id={result['status_id']}",
    ]
    if result["inflight_line"]:
        lines.append(f"[{tag}] inflight: {result['inflight_line']}")
    if result["mail_command"]:
        cmd_preview = " ".join(result["mail_command"])
        lines.append(f"[{tag}] mail: line1=({result['mail_first_line']}) cmd=({cmd_preview})")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Post validator commit status and send mill mail.")
    p.add_argument("--repo", required=True, help="GitHub repository (OWNER/REPO)")
    p.add_argument("--sha", required=True, help="Exact 40-char head commit SHA")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--pr", type=int, help="PR number to re-verify head SHA against")
    target.add_argument("--branch", help="Branch name to re-verify head SHA against")
    p.add_argument("--state", required=True, choices=["success", "failure"], help="Commit status state")
    p.add_argument("--description", required=True, help="Commit status description (<=140 chars)")
    p.add_argument("--target-url", help="Optional target URL for commit status")
    p.add_argument("--context", default="validator", help="Commit status context")
    p.add_argument(
        "--validator-login",
        default="si4ai-validator[bot]",
        help="Validator bot login whose statuses count; creator type must be Bot",
    )
    p.add_argument(
        "--repost-same",
        action="store_true",
        help="Post again even if the newest Validator status has this state and description",
    )
    p.add_argument("--inflight", help="Path to validator inflight log file")
    p.add_argument(
        "--body-file",
        "--verdict-file",
        dest="body_file",
        help="File containing verdict text for mill mail body",
    )
    p.add_argument("--note", help="Inline note text if --body-file is omitted")
    p.add_argument(
        "--to-desk",
        action="append",
        default=[],
        help="Acting desk to wake, repeatable. Default when no routing is given: builder and release on success, builder on failure",
    )
    p.add_argument("--copy-desk", action="append", default=[], help="Observer desk to copy (repeatable)")
    p.add_argument("--room", help="Optional mill room")
    p.add_argument("--office", help="Mill office name (defaults to MILL_OFFICE env var)")
    p.add_argument("--roster", default="the-mill", help="Mill roster name")
    p.add_argument("--desk", default="validator", help="Sending desk name")
    p.add_argument("--skip-mail", action="store_true", help="Do not send mill mail")
    p.add_argument("--dry-run", action="store_true", help="Verify only; make no mutations")
    p.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        wc.github_env()  # fail fast on a broken token helper; run_cmd applies the same env
        result = run_post(args)
    except wc.WorkflowError as exc:
        return wc.die(exc)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_compact(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Post a validator commit status, update inflight, and send mill mail.

With --verdict-comment and --pr, first post the fixed-schema, public-safe
verdict evidence comment on the PR (tools/verdict_comment.py), after the
pre-post hygiene gate passes, and use the comment html_url as target_url
on the validator commit status for that head sha. One comment is posted
per reviewed head sha: a rerun on the same sha reuses the existing one
when its body is identical, and otherwise stops, because at most one
verdict is posted per exact head sha (card 1654).

Before anything else, the self-validation guard (tools/validate_guard.py)
refuses when the acting role or app authored the PR, its latest commit,
or its brief. Before any post, the public-safe gate also checks the
status description and the verdict text bound for mill mail.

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

import validate_guard as vg
import verdict_comment as vc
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
                f"PR #{pr} head moved: expected {sha}, remote is {head}\n"
                + wc.next_pr(repo, pr, "pr status")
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


def ensure_verdict_comment(
    args: argparse.Namespace,
    *,
    gate: vc.PublicCommentGate | None = None,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    """Render, gate, and post (or reuse) the verdict comment for --sha on --pr.

    Returns the comment body, its html_url, and whether it was posted now.
    Nothing is posted when the gate rejects the text or on --dry-run.
    """
    if args.pr is None:
        raise wc.WorkflowError("--verdict-comment needs --pr (the comment goes on the PR)")
    if args.target_url:
        raise wc.WorkflowError(
            "--target-url cannot be combined with --verdict-comment; "
            "the status target_url is the posted comment html_url"
        )
    comment = vc.VerdictComment(
        verdict=args.verdict or vc.default_verdict(args.state),
        head_sha=args.sha,
        ci=args.ci_summary or "",
        targeted_tests=args.tests_summary or "",
        mutants=args.mutants_summary or "",
        hygiene=args.hygiene_summary or "",
        warnings=args.warnings or "none",
    )
    comment.validate(args.state)
    body = comment.render()
    (gate or vc.PublicCommentGate()).check(body)

    listing = f"repos/{args.repo}/issues/{args.pr}/comments?per_page=100"
    same_sha = vc.find_verdict_comments_for_sha(
        wc.gh_api_json(listing, runner=runner, paginate=True) or [],
        sha=args.sha,
        login=args.validator_login or None,
    )
    # At most one verdict per exact head sha: reuse an identical comment,
    # and refuse to post or rewrite when a different one is already there.
    existing = next(
        (c for c in reversed(same_sha) if vc.same_comment_body(str(c.get("body") or ""), body)),
        None,
    )
    if existing is not None:
        return {
            "body": str(existing.get("body") or ""),
            "html_url": existing.get("html_url"),
            "comment_id": existing.get("id"),
            "posted_new": False,
            "updated": False,
        }
    if same_sha:
        stale = same_sha[-1]
        raise wc.WorkflowError(
            f"a different verdict comment (id={stale.get('id')}) is already posted on "
            f"PR #{args.pr} for head_sha {args.sha}; at most one verdict is posted per "
            "exact head_sha, so nothing was posted or changed. Review the new head "
            "after the next push instead.",
            exit_code=2,
        )
    if args.dry_run:
        return {
            "body": body, "html_url": None, "comment_id": "DRY_RUN",
            "posted_new": False, "updated": False,
        }
    posted = wc.gh_api_json(
        f"repos/{args.repo}/issues/{args.pr}/comments",
        method="POST",
        fields={"body": body},
        runner=runner,
    )
    html_url = posted.get("html_url") if isinstance(posted, dict) else None
    if not html_url:
        raise wc.WorkflowError("posted verdict comment has no html_url; status not posted")
    return {
        "body": body,
        "html_url": html_url,
        "comment_id": posted.get("id"),
        "posted_new": True,
        "updated": False,
    }


def check_public_safe(args: argparse.Namespace, *, gate: vc.PublicCommentGate | None = None) -> None:
    """Refuse to post when the status description or mail verdict text is not public-safe."""
    checker = gate or vc.PublicCommentGate()
    texts = [("--description", args.description)]
    if args.note:
        texts.append(("--note", args.note))
    if args.body_file:
        path = Path(args.body_file)
        if not path.is_file():
            raise wc.WorkflowError(f"verdict/body file not found: {args.body_file}")
        texts.append(("--body-file", path.read_text(encoding="utf-8", errors="replace")))
    for label, text in texts:
        found = checker.findings(text)
        if found:
            raise vc.CommentRejected(
                f"{label} blocked by the public-safe pre-post gate: "
                + "; ".join(str(f) for f in found)
                + ". Nothing was posted; reword it with roles, repo paths, and no secrets."
            )


def run_post(
    args: argparse.Namespace,
    *,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    if not wc.SHA_RE.match(args.sha):
        raise wc.WorkflowError(f"--sha must be a 40-char hex SHA, got: {args.sha}")
    if not args.description or len(args.description) > 140:
        raise wc.WorkflowError("--description must be 1..140 characters")

    self_check = vg.check_not_self(args.repo, pr=args.pr, sha=args.sha, runner=runner)
    check_public_safe(args)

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
    # At most one verdict per exact head sha (card 1654): a rerun with the same
    # verdict reuses the posted status; a different verdict is refused.
    if previous is not None and (
        str(previous.get("state")) != args.state
        or str(previous.get("description") or "") != args.description
    ):
        raise wc.WorkflowError(
            f"a different {args.context} verdict is already posted on {args.sha}: "
            f"state={previous.get('state')} id={previous.get('id')} "
            f"desc={previous.get('description')!r}; at most one verdict is posted per "
            "exact head_sha, so nothing was posted. Review the new head after the next push.",
            exit_code=2,
        )

    fields = {
        "state": args.state,
        "context": args.context,
        "description": args.description,
    }
    if args.target_url:
        fields["target_url"] = args.target_url

    comment: dict[str, Any] | None = None
    if args.verdict_comment:
        comment = ensure_verdict_comment(args, runner=runner)
        if comment["html_url"]:
            fields["target_url"] = str(comment["html_url"])

    endpoint = f"repos/{args.repo}/statuses/{args.sha}"
    posted_new = True
    if args.dry_run:
        status_id: Any = "DRY_RUN"
    elif previous is not None:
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
        "acting_role": self_check["acting_role"],
        "to_desks": to_desks,
        "copy_desks": copy_desks,
        "status_endpoint": endpoint,
        "status_fields": fields,
        "comment_requested": bool(args.verdict_comment),
        "comment_body": (comment or {}).get("body"),
        "comment_url": (comment or {}).get("html_url"),
        "comment_id": (comment or {}).get("comment_id"),
        "comment_posted_new": (comment or {}).get("posted_new", False),
        "comment_updated": (comment or {}).get("updated", False),
        "inflight_line": inflight_line,
        "mail_sent": mail_sent,
        "mail_command": mail_argv,
        "mail_first_line": mail_body.splitlines()[0],
    }


def format_compact(result: dict[str, Any], pr: int | None = None) -> str:
    tag = "dry-run" if result["dry_run"] else "ok"
    lines = [
        f"[{tag}] status: {result['repo']} {result['ref']} sha={result['sha'][:12]} "
        f"context={result['context']} state={result['state']} id={result['status_id']}",
    ]
    if result["inflight_line"]:
        lines.append(f"[{tag}] inflight: {result['inflight_line']}")
    if result["comment_requested"]:
        lines.append(
            f"[{tag}] comment: url={result['comment_url'] or 'none'} "
            f"posted_new={result['comment_posted_new']}"
        )
    if result["mail_command"]:
        cmd_preview = " ".join(result["mail_command"])
        lines.append(f"[{tag}] mail: line1=({result['mail_first_line']}) cmd=({cmd_preview})")
    if pr is not None and not result["dry_run"]:
        lines.append(wc.next_pr(result["repo"], pr, "pr status"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Post validator commit status, optional verdict comment, and send mill mail.")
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
        help="kept so old calls still parse; ignored, since at most one verdict is posted per head_sha",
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
    c = p.add_argument_group(
        "verdict comment",
        "Post the fixed-schema public-safe verdict comment on --pr first and link it from the status",
    )
    c.add_argument(
        "--verdict-comment",
        action="store_true",
        help="Post (or reuse) the verdict evidence comment on --pr and set status target_url to its html_url",
    )
    c.add_argument(
        "--verdict",
        choices=list(vc.VERDICTS),
        help="Comment verdict (default: PASS on success, FAIL on failure)",
    )
    c.add_argument("--ci-summary", help="CI summary for the comment checks line")
    c.add_argument("--tests-summary", help="Targeted tests summary for the comment checks line")
    c.add_argument("--mutants-summary", help="Mutants summary for the comment checks line (use 'none' if not run)")
    c.add_argument("--hygiene-summary", help="Hygiene summary for the comment checks line")
    c.add_argument("--warnings", default="none", help="Warnings or deficiencies (default: none)")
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
        print(format_compact(result, pr=args.pr))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

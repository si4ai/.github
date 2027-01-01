#!/usr/bin/env python3
"""Self-validation guard for si4ai validate (card 1654).

si4ai validate preflight and si4ai validate post call this before they do
any other work. It finds the role or app running the check and refuses,
with a non-zero exit, when that role is the pull request author, the
author of the latest commit on the head, or the brief author named by a
marker in the pull request body.

Acting role or app, first match wins:
  1. SI4AI_GH_APP_ROLE
  2. git config user.name of the form si4ai-<role>[bot]
  3. GITHUB_ACTOR of the form si4ai-<role>[bot] (or app/si4ai-<role>)
When none names a role, the guard fails closed.

Brief-author markers in the pull request body (case-insensitive, at the
start of a line, an optional leading "- " allowed):
  Brief-author: <role>    Brief author: <role>    Briefed-by: <role>
  Author: <role>
When the body has none of those, the "Role: <role>" trailer line in the
body is the brief-author marker.

Standard library only.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Callable

import workflow_common as wc

EXIT_SELF = 3
EXIT_UNKNOWN_ACTOR = 2

_APP_RE = re.compile(r"^(?:app/)?si4ai-([a-z0-9][a-z0-9-]*)(?:\[bot\])?$", re.IGNORECASE)
_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BRIEF_MARKER_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]+)?(?:brief[-_ ]author|briefed[-_ ]by|author)[ \t]*:[ \t]*(\S.*?)[ \t]*$"
)
_ROLE_LINE_RE = re.compile(r"(?im)^[ \t]*(?:[-*][ \t]+)?role[ \t]*:[ \t]*(\S.*?)[ \t]*$")


class SelfValidationRefused(wc.WorkflowError):
    """The acting role or app authored the PR, its latest commit, or its brief."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_SELF)


def normalize_role(value: str | None) -> str:
    """Role name for a login, bot identity, or bare role; '' when not a role."""
    text = (value or "").strip().strip("`@").strip()
    if not text:
        return ""
    match = _APP_RE.match(text)
    if match:
        return match.group(1).lower()
    folded = text.lower()
    return folded if _ROLE_RE.match(folded) else ""


def acting_role(
    env: dict[str, str] | None = None,
    *,
    git_user_name: Callable[[], str] | None = None,
) -> str:
    environ = os.environ if env is None else env
    role = normalize_role(environ.get("SI4AI_GH_APP_ROLE"))
    if role:
        return role
    if git_user_name is None:
        git_user_name = _git_user_name
    name = git_user_name().strip()
    if _APP_RE.match(name):
        return normalize_role(name)
    actor = (environ.get("GITHUB_ACTOR") or "").strip()
    if _APP_RE.match(actor):
        return normalize_role(actor)
    return ""


def _git_user_name() -> str:
    try:
        proc = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, check=False
        )
    except OSError:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def brief_authors(body: str | None) -> list[str]:
    """Roles named as brief author in a PR body (see module docstring)."""
    text = body or ""
    found = [normalize_role(m.group(1)) for m in _BRIEF_MARKER_RE.finditer(text)]
    if not found:
        found = [normalize_role(m.group(1)) for m in _ROLE_LINE_RE.finditer(text)]
    out: list[str] = []
    for role in found:
        if role and role not in out:
            out.append(role)
    return out


def _commit_roles(commit: dict[str, Any]) -> list[str]:
    roles: list[str] = []
    login = normalize_role(str((commit.get("author") or {}).get("login") or ""))
    if login:
        roles.append(login)
    git_author = (commit.get("commit") or {}).get("author") or {}
    name = str(git_author.get("name") or "").strip()
    if _APP_RE.match(name):
        roles.append(normalize_role(name))
    message = str((commit.get("commit") or {}).get("message") or "")
    for m in _ROLE_LINE_RE.finditer(message):
        role = normalize_role(m.group(1))
        if role:
            roles.append(role)
    return roles


def check_not_self(
    repo: str,
    *,
    pr: int | None,
    sha: str,
    actor: str | None = None,
    runner: Callable[..., Any] = wc.run_cmd,
) -> dict[str, Any]:
    """Refuse when the acting role authored the PR, its latest commit, or its brief."""
    role = actor if actor is not None else acting_role()
    if not role:
        raise wc.WorkflowError(
            "si4ai validate: cannot tell which role or app is running this check, so "
            "self-validation cannot be ruled out. Set SI4AI_GH_APP_ROLE to this desk's "
            "role, or set git config user.name to the desk bot identity (si4ai-<role>[bot]).",
            exit_code=EXIT_UNKNOWN_ACTOR,
        )
    sources: list[tuple[str, str]] = []
    body = ""
    if pr is not None:
        data = wc.gh_api_json(f"repos/{repo}/pulls/{pr}", runner=runner) or {}
        login = str((data.get("user") or {}).get("login") or "")
        sources.append(("PR author", normalize_role(login)))
        body = str(data.get("body") or "")
    commit = wc.gh_api_json(f"repos/{repo}/commits/{sha}", runner=runner) or {}
    for found in _commit_roles(commit if isinstance(commit, dict) else {}):
        sources.append(("latest commit author", found))
    for found in brief_authors(body):
        sources.append(("brief author", found))

    hits = [label for label, found in sources if found and found == role]
    if hits:
        labels = ", ".join(dict.fromkeys(hits))
        where = f"PR #{pr}" if pr is not None else f"commit {sha[:12]}"
        raise SelfValidationRefused(
            f"si4ai validate: refused self-validation of {repo} {where} at {sha[:12]}: "
            f"the acting role '{role}' is the {labels}. A role or app must not validate "
            "its own PR, commit, or brief; hand this review to an independent role "
            "(for example the validator desk)."
        )
    return {"acting_role": role, "checked": [label for label, _ in sources]}

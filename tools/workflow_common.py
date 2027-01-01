#!/usr/bin/env python3
"""Shared stdlib helpers for validator and release workflow scripts.

Provides compact one-line step reporting, log-file capture, GitHub API
calls via gh, persistent clean git checkouts, check-run summaries,
version-consistency inspection, and mill connect command builders.
Standard library only.
"""
from __future__ import annotations

import datetime as dt
import stat
import tempfile
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

KEY_CHECK_PATTERNS = (
    "ci_gate",
    "pytest",
    "build_pack",
    "check_pack",
    "mill_cli_smoke",
    "hygiene",
    "codeql",
)


class WorkflowError(RuntimeError):
    """Raised when a workflow gate fails fast."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-")
    return cleaned or "work"


def default_workdir(prefix: str, repo: str, label: str) -> Path:
    repo_short = repo.split("/")[-1]
    return Path.cwd() / f"{prefix}-{slugify(repo_short)}-{slugify(label)}"


def run_cmd(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    log_path: Path | None = None,
    input_text: str | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess, optionally saving stdout/stderr to log_path."""
    merged_env = github_env()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        env=merged_env,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        header = f"$ {' '.join(argv)}\nexit={proc.returncode}\n"
        body = f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}\n"
        log_path.write_text(header + body, encoding="utf-8")
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        tail = err[-1] if err else f"exit {proc.returncode}"
        raise WorkflowError(f"command failed ({argv[0]}): {tail}", exit_code=proc.returncode)
    return proc


GH_APP_TOKEN_SCRIPT_ENV = "GH_APP_TOKEN_SCRIPT"
_ASKPASS_PATH: str | None = None


def _askpass_path() -> str:
    """Write (once) a GIT_ASKPASS helper that answers from GH_TOKEN in the environment."""
    global _ASKPASS_PATH
    if _ASKPASS_PATH and Path(_ASKPASS_PATH).is_file():
        return _ASKPASS_PATH
    windows = os.name == "nt"
    fd, path = tempfile.mkstemp(prefix="wc-askpass-", suffix=".cmd" if windows else ".sh")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\r\n" if windows else "\n") as fh:
        if windows:
            fh.write(
                "@echo off\n"
                'echo %* | findstr /I "username" >nul && (echo x-access-token) || (echo %GH_TOKEN%)\n'
            )
        else:
            fh.write(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  *[Uu]sername*) echo x-access-token ;;\n"
                '  *) printf "%s\\n" "$GH_TOKEN" ;;\n'
                "esac\n"
            )
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    _ASKPASS_PATH = path
    return path


def github_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for gh and git with GitHub app auth filled in.

    - GH_TOKEN (or GITHUB_TOKEN) already set: used as is.
    - Otherwise, if GH_APP_TOKEN_SCRIPT names a token helper script, run it
      once and use its stdout as GH_TOKEN. No path is hardcoded.
    - git gets GIT_ASKPASS (unless the caller set one) and prompts disabled,
      so https clone, fetch and push authenticate with the token.
    The token is never written to logs or command lines.
    """
    env = dict(os.environ if base is None else base)
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    script = env.get(GH_APP_TOKEN_SCRIPT_ENV, "").strip()
    if not token and script:
        shell_script = script.lower().endswith((".sh", ".bash"))
        direct = os.name != "nt" and os.access(script, os.X_OK) and not shell_script
        proc = subprocess.run(
            [script] if direct else ["bash", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise WorkflowError(f"{GH_APP_TOKEN_SCRIPT_ENV} did not return a token (exit {proc.returncode})")
        token = proc.stdout.strip()
    if token:
        env["GH_TOKEN"] = token
        env.setdefault("GITHUB_TOKEN", token)
        if not env.get("GIT_ASKPASS"):
            env["GIT_ASKPASS"] = _askpass_path()
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def gh_api_json(
    endpoint: str,
    *,
    method: str = "GET",
    fields: dict[str, str] | None = None,
    paginate: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_cmd,
    log_path: Path | None = None,
) -> Any:
    """Call gh api and parse JSON output."""
    argv = ["gh", "api"]
    if method != "GET":
        argv.extend(["-X", method])
    if paginate:
        argv.append("--paginate")
    argv.append(endpoint)
    if fields:
        for key, value in fields.items():
            argv.extend(["-f", f"{key}={value}"])
    proc = runner(argv, log_path=log_path, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorkflowError(f"gh api {method} {endpoint} failed: {detail}")
    text = proc.stdout.strip()
    if not text:
        return None
    try:
        return parse_json_pages(text) if paginate else json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"invalid JSON from gh api {endpoint}: {exc}") from exc


def parse_json_pages(text: str) -> Any:
    """Parse gh --paginate output: one JSON value, or several concatenated pages.

    List pages are joined. Object pages with a list field
    (check-runs: "check_runs") have that list joined.
    """
    decoder = json.JSONDecoder()
    values: list[Any] = []
    idx = 0
    while idx < len(text):
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx >= len(text):
            break
        value, end = decoder.raw_decode(text, idx)
        values.append(value)
        idx = end
    if len(values) == 1:
        return values[0]
    if all(isinstance(v, list) for v in values):
        joined: list[Any] = []
        for v in values:
            joined.extend(v)
        return joined
    if all(isinstance(v, dict) for v in values):
        merged = dict(values[0])
        for key, first in values[0].items():
            if isinstance(first, list):
                items = list(first)
                for v in values[1:]:
                    items.extend(v.get(key) or [])
                merged[key] = items
        return merged
    return values


def find_existing_statuses(
    statuses: Sequence[dict[str, Any]],
    context: str = "validator",
    *,
    creator_login: str | None = None,
    creator_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return commit statuses matching the context, optionally only from one creator.

    With creator_login, the creator login must match exactly; with
    creator_type (for example "Bot"), the creator type must match too, so a
    user account with a look-alike login is not trusted.
    """
    out: list[dict[str, Any]] = []
    for s in statuses:
        if not isinstance(s, dict) or s.get("context") != context:
            continue
        creator = s.get("creator") or {}
        if creator_login is not None and str(creator.get("login") or "") != creator_login:
            continue
        if creator_type is not None and str(creator.get("type") or "") != creator_type:
            continue
        out.append(s)
    return out


def latest_status(statuses: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest status: GitHub lists newest first, but compare created_at when present."""
    items = [s for s in statuses if isinstance(s, dict)]
    if not items:
        return None
    if all(s.get("created_at") for s in items):
        return max(items, key=lambda s: str(s.get("created_at")))
    return items[0]


def is_key_check(name: str) -> bool:
    low = name.lower()
    return any(pat in low for pat in KEY_CHECK_PATTERNS)


def summarize_check_runs(check_runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Summarize GitHub Actions check runs and derive local-rerun skip hints."""
    buckets: dict[str, list[str]] = {
        "success": [],
        "skipped": [],
        "failed": [],
        "pending": [],
    }
    highlights: dict[str, str] = {}
    for run in check_runs:
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "")
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status != "completed":
            bucket = "pending"
            label = status or "pending"
        elif conclusion in ("success", "neutral"):
            bucket = "success"
            label = conclusion
        elif conclusion == "skipped":
            bucket = "skipped"
            label = "skipped"
        else:
            bucket = "failed"
            label = conclusion or "failed"
        buckets[bucket].append(name)
        if is_key_check(name):
            highlights[name] = label

    pytest_runs = {k: v for k, v in highlights.items() if "pytest" in k.lower()}
    pack_runs = {
        k: v
        for k, v in highlights.items()
        if "build_pack" in k.lower() or "check_pack" in k.lower()
    }
    can_skip_full_pytest = bool(pytest_runs) and all(v == "success" for v in pytest_runs.values())
    can_skip_pack = bool(pack_runs) and all(v == "success" for v in pack_runs.values())
    return {
        "total": sum(len(v) for v in buckets.values()),
        "counts": {k: len(v) for k, v in buckets.items()},
        "buckets": buckets,
        "highlights": highlights,
        "can_skip_local_full_pytest": can_skip_full_pytest,
        "can_skip_local_pack": can_skip_pack,
    }



def checkout_dirty_lines(
    repo_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_cmd,
    log_path: Path | None = None,
) -> list[str]:
    """Return uncommitted or untracked entries in an existing checkout, or [] if none."""
    if not (repo_dir / ".git").exists():
        return []
    proc = runner(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        log_path=log_path,
        check=True,
    )
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def require_clean_checkout(
    repo_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_cmd,
    log_path: Path | None = None,
) -> None:
    """STOP before any reset or clean when the persistent checkout is dirty."""
    dirty = checkout_dirty_lines(repo_dir, runner=runner, log_path=log_path)
    if dirty:
        raise WorkflowError(
            f"checkout {repo_dir} is dirty ({len(dirty)} entries, first: {dirty[0].strip()}); "
            "refusing to reset or clean it. Commit, stash or move the changes first.",
            exit_code=2,
        )


def ensure_clean_checkout(
    repo: str,
    repo_dir: Path,
    ref: str,
    *,
    logs_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_cmd,
) -> Path:
    """Create or reset a persistent clean checkout at ref."""
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    if (repo_dir / ".git").exists():
        runner(
            ["git", "-C", str(repo_dir), "fetch", "--prune", "origin"],
            log_path=logs_dir / "git-fetch.log",
            check=True,
        )
    else:
        url = f"https://github.com/{repo}.git"
        runner(
            ["git", "clone", url, str(repo_dir)],
            log_path=logs_dir / "git-clone.log",
            check=True,
        )
    runner(
        ["git", "-C", str(repo_dir), "fetch", "origin", ref],
        log_path=logs_dir / "git-fetch-ref.log",
        check=False,
    )
    runner(
        ["git", "-C", str(repo_dir), "checkout", "--detach", ref],
        log_path=logs_dir / "git-checkout.log",
        check=True,
    )
    runner(
        ["git", "-C", str(repo_dir), "reset", "--hard", ref],
        log_path=logs_dir / "git-reset.log",
        check=True,
    )
    runner(
        ["git", "-C", str(repo_dir), "clean", "-fdx"],
        log_path=logs_dir / "git-clean.log",
        check=True,
    )
    return repo_dir


def check_version_consistency(repo_dir: Path) -> dict[str, Any]:
    """Inspect pyproject.toml, package __init__.py, and CHANGELOG.md versions."""
    found: dict[str, str] = {}
    pyproject = repo_dir / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'(?m)^\s*version\s*=\s*"([^"]+)"', text)
        if m:
            found["pyproject.toml"] = m.group(1)

    for init_file in sorted(repo_dir.glob("*/__init__.py")):
        rel = init_file.relative_to(repo_dir).as_posix()
        if rel.startswith(("tests/", "build/", "dist/")):
            continue
        text = init_file.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'(?m)^\s*__version__\s*=\s*["\']([^"\']+)["\']', text)
        if m:
            found[rel] = m.group(1)

    changelog = repo_dir / "CHANGELOG.md"
    if changelog.is_file():
        text = changelog.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"(?m)^##\s+\[?v?([0-9]+\.[0-9]+\.[0-9][^\s\]]*)\]?", text)
        if m:
            found["CHANGELOG.md"] = m.group(1)

    unique = sorted(set(found.values()))
    consistent = len(unique) <= 1
    return {
        "files": found,
        "unique": unique,
        "consistent": consistent,
    }


def read_inflight_open_fails(inflight_path: Path) -> list[str]:
    """Return FAIL entries in an inflight log without a later DONE pass for the same sha.

    Two formats are read:
    - script lines: "FAIL <time> <repo> <sha> ..." and "DONE <time> <repo> <sha> ..."
    - validator log lines: "# <date> DONE (FAILED ...): ... @<sha> ..." and
      "# <date> DONE (PASSED ...): ... @<sha> ..." (also PASSED WITH WARNINGS).
    A later pass for the same sha (script DONE with a non-failure state, or
    DONE (PASSED...)) closes an earlier failure.
    """
    if not inflight_path.is_file():
        return []
    lines = inflight_path.read_text(encoding="utf-8", errors="replace").splitlines()
    events: list[tuple[str, str, str]] = []  # (kind, sha, raw)
    for line in lines:
        raw = line.strip()
        if not raw:
            continue
        body = raw.lstrip("#").strip() if raw.startswith("#") else raw
        parts = body.split()
        if not parts:
            continue
        sha = next((p.strip("@,;:()") for p in parts if SHORT_SHA_RE.match(p.strip("@,;:()"))), "")
        upper = body.upper()
        m = re.search(r"\bDONE\s*\((FAILED|PASSED)", upper)
        if m:
            events.append(("fail" if m.group(1) == "FAILED" else "pass", sha, raw))
            continue
        tag = parts[0].upper()
        if tag == "FAIL":
            events.append(("fail", sha, raw))
        elif tag == "DONE":
            rest = " ".join(parts[1:]).lower()
            failed = any(w in rest for w in (" failure", " error")) or rest.startswith(("failure", "error"))
            events.append(("fail" if failed else "pass", sha, raw))
    passed_after: dict[str, int] = {}
    for i, (kind, sha, _) in enumerate(events):
        if kind == "pass" and sha:
            passed_after[sha] = i
    out: list[str] = []
    for i, (kind, sha, raw) in enumerate(events):
        if kind != "fail":
            continue
        if sha and passed_after.get(sha, -1) > i:
            continue
        out.append(raw)
    return out


def append_inflight(inflight_path: Path, state: str, fields: Sequence[str]) -> str:
    """Append one status line to the inflight file."""
    inflight_path.parent.mkdir(parents=True, exist_ok=True)
    line = " ".join([state.upper(), utc_now_iso(), *fields])
    with inflight_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return line


def build_mill_send_argv(
    *,
    desk: str,
    roster: str,
    office: str | None,
    to_desks: Sequence[str],
    copy_desks: Sequence[str],
    room: str | None,
    body_file: Path,
) -> list[str]:
    """Build a single-connect mill send command."""
    argv = ["mill", "connect"]
    if office:
        argv.extend(["--office", office])
    argv.extend(["-r", roster, desk, "--", "mill", "send"])
    for target in to_desks:
        argv.extend(["--to-desk", target])
    for copy in copy_desks:
        argv.extend(["--copy-desk", copy])
    if room:
        argv.extend(["--room", room])
    argv.extend(["--body-file", str(body_file)])
    return argv


def which(name: str) -> str | None:
    return shutil.which(name)


def next_pr(repo: str, pr: Any, action: str = "ci wait") -> str:
    return f"next: si4ai {action} {pr} --repo {repo}"


def next_ci(repo: str, pr: Any, ci: dict[str, Any]) -> str:
    """Wait for unfinished or failed CI; otherwise check whether the PR can merge."""
    counts = ci["counts"]
    if not ci.get("total") or counts.get("pending") or counts.get("failed"):
        return next_pr(repo, pr, "ci wait")
    return next_pr(repo, pr, "pr status")


def pr_number_from_url(url: Any) -> str | None:
    match = re.search(r"/pull/([1-9][0-9]*)/?$", str(url or ""))
    return match.group(1) if match else None


def print_step(status: str, step: str, detail: str) -> None:
    print(f"[{status}] {step}: {detail}")


def die(exc: WorkflowError) -> int:
    print(f"[fail] {exc}", file=sys.stderr)
    return exc.exit_code

#!/usr/bin/env python3
"""Shared stdlib helpers for validator and release workflow scripts.

Provides compact one-line step reporting, log-file capture, GitHub API
calls via gh, persistent clean git checkouts, check-run summaries,
version-consistency inspection, and mill connect command builders.
Standard library only.
"""
from __future__ import annotations

import datetime as dt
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
    merged_env = os.environ.copy()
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
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"invalid JSON from gh api {endpoint}: {exc}") from exc


def find_existing_statuses(
    statuses: Sequence[dict[str, Any]],
    context: str = "validator",
) -> list[dict[str, Any]]:
    """Return all commit statuses matching the given context."""
    return [s for s in statuses if isinstance(s, dict) and s.get("context") == context]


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
    """Return any FAIL entries in an inflight log without a later DONE for the same sha."""
    if not inflight_path.is_file():
        return []
    lines = inflight_path.read_text(encoding="utf-8", errors="replace").splitlines()
    done_shas: set[str] = set()
    fail_entries: list[tuple[str, str]] = []
    for line in lines:
        parts = line.strip().split()
        if not parts:
            continue
        tag = parts[0].upper()
        sha = next((p for p in parts if SHORT_SHA_RE.match(p)), "")
        if tag == "DONE" and sha:
            done_shas.add(sha)
        elif tag == "FAIL":
            fail_entries.append((sha, line.strip()))
    return [raw for sha, raw in fail_entries if not sha or sha not in done_shas]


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


def print_step(status: str, step: str, detail: str) -> None:
    print(f"[{status}] {step}: {detail}")


def die(exc: WorkflowError) -> int:
    print(f"[fail] {exc}", file=sys.stderr)
    return exc.exit_code

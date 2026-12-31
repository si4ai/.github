#!/usr/bin/env python3
"""reuse_pass: skip a test job only when an identical run already passed.

Shared by every si4ai repo (the composite actions reuse-pass and reuse-key call
it); a repo keeps no copy. Two modes, standard library only, read-only GitHub API use:

  python3 tools/reuse_pass.py --key JOB      print `key=<fingerprint>` for GITHUB_OUTPUT
  python3 tools/reuse_pass.py --jobs "A B"   write `keys=<json>` and `passed=<json>` to GITHUB_OUTPUT
                                             (keys lets the gate prove a skip again: gate_plan judge)

Two fingerprint versions:
  v1 (legacy whole-tree, default when --input-hash is not set):
    job, runner OS/arch, runner image, Python version, whole git tree,
    workflow blob, lock hash, and PR base sha.
  v2 (per-job input hash, --input-hash):
    (job, input_hash, os, py_version, scope_mode) where input_hash hashes only
    the files declared for that job in ci/test-select.toml [job_inputs] (or
    built-in defaults for pytest, codeql_python, codeql_actions, pack,
    actionlint, etc.). Editing an unrelated file (such as release.yml or a doc)
    does not invalidate pytest or codeql_python, and a selected pass never
    satisfies a full fold/matrix check.

Policy:
  - Never skips DURING: pull_request_target, workflow_dispatch, schedule, or a
    pull request from a fork. A non-fold pull request onto never-base (default
    main) also never skips.
  - Folds into main (PR_BASE_REF == main, PR_HEAD_REF starting with release/)
    may reuse an earlier v2 pass ONLY when scope_mode == "full" and the
    earlier run also recorded scope=full for the exact same (job, input_hash,
    os, py_version).
  - Manual workflow_dispatch and off-peak schedule runs always execute fresh
    and record their v2 fingerprint on success so follow-up pull_request,
    merge_group, fold, and push runs can reuse that pass.
  - Never silent: a rate limit or any API error exits 1 with the reason (and
    the reset time for a rate limit). Nothing here waits or retries.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - python 3.10
    import tomli as tomllib  # type: ignore[no-redef]
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

API = "https://api.github.com"
EVENT = "pull_request"
TREE_EVENTS = ("merge_group", "push")
ALLOWED_EVENTS = (EVENT, *TREE_EVENTS)
# v2 input-hash keys may also reuse passing manual (workflow_dispatch) and
# off-peak scheduled (schedule) runs on this repo's own branch.
V2_RECORD_EVENTS = (EVENT, *TREE_EVENTS, "workflow_dispatch", "schedule")
CONCLUSIVE = ("success", "failure", "timed_out")
KEY_PREFIX = "reuse-key v1 "
KEY_PREFIX_V2 = "reuse-key v2 "
SCOPE_MODES = ("selected", "full", "mapped")
PAGE = 100
MAX_PAGES = 5
MAX_PARENTS = 3
DETAILS = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
SELECT_CONFIG_REL = "ci/test-select.toml"

# Directories that are never runtime package roots when auto-detecting layout.
_NON_PKG_DIRS = frozenset({
    "tests", "test", "tools", "ci", "docs", "doc", "scripts", "templates",
    "workflow-templates", "actions", "build", "dist", "verify", "sql",
})


class ApiError(Exception):
    """A failed GitHub API call; the message says why."""


class RateLimited(ApiError):
    """A GitHub API rate limit; the message carries the reset time."""


def _header(exc: urllib.error.HTTPError, name: str) -> str:
    try:
        return str(exc.headers.get(name) or "").strip()
    except Exception:  # noqa: BLE001 - odd header containers
        return ""


def reset_text(exc: urllib.error.HTTPError, now: Callable[[], float] = time.time) -> str:
    """'resets at HH:MM:SS UTC (in Ns), HH:MM:SS PT' from the response headers."""
    reset, after = _header(exc, "x-ratelimit-reset"), _header(exc, "retry-after")
    try:
        at = float(reset) if reset else now() + float(after) if after else None
    except ValueError:
        at = None
    if at is None:
        return "no reset time sent"
    text = "resets at %s UTC (in %ds)" % (time.strftime("%H:%M:%S", time.gmtime(at)), max(0, int(at - now())))
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        text += ", %s PT" % datetime.fromtimestamp(at, ZoneInfo("America/Los_Angeles")).strftime("%H:%M:%S")
    except Exception:  # noqa: BLE001 - a runner with no zone data prints UTC only
        pass
    return text


def http_fetch(path: str, token: str) -> object:
    req = urllib.request.Request(
        API + path,
        headers={"Authorization": f"Bearer {token}", "accept": "application/vnd.github+json",
                 "User-Agent": "si4ai-reuse-pass"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = " ".join(exc.read().decode("utf-8", "replace").split())[:200]
        except Exception:  # noqa: BLE001 - the body is only for the log
            pass
        limited = exc.code == 429 or (
            exc.code == 403
            and (_header(exc, "x-ratelimit-remaining") == "0" or bool(_header(exc, "retry-after"))
                 or "rate limit" in body.lower())
        )
        if limited:
            raise RateLimited("GitHub API rate limit, %s (status %d)" % (reset_text(exc), exc.code)) from exc
        raise ApiError("GitHub API error: status %d on %s: %s" % (exc.code, path.split("?")[0], body)) from exc
    except urllib.error.URLError as exc:
        raise ApiError("GitHub API unreachable: %s" % exc.reason) from exc


# ---- glob matching & per-job input hashing ---------------------------------

def match_glob(path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a glob (** = zero or more dirs)."""
    return _match(path.split("/"), pattern.split("/"))


def _match(path: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not path
    if pattern[0] == "**":
        if _match(path, pattern[1:]):
            return True
        return bool(path) and _match(path[1:], pattern)
    if not path or not _segment(path[0], pattern[0]):
        return False
    return _match(path[1:], pattern[1:])


def _segment(text: str, pattern: str) -> bool:
    i = 0
    j = 0
    star = -1
    mark = -1
    while i < len(text):
        if j < len(pattern) and (pattern[j] == "?" or pattern[j] == text[i]):
            i += 1
            j += 1
        elif j < len(pattern) and pattern[j] == "*":
            star = j
            mark = i
            j += 1
        elif star >= 0:
            mark += 1
            i = mark
            j = star + 1
        else:
            return False
    while j < len(pattern) and pattern[j] == "*":
        j += 1
    return j == len(pattern)


def detect_package_globs(root: Path) -> list[str]:
    """Detect source package globs from src/, pyproject.toml, or top-level packages."""
    globs: list[str] = []
    if (root / "src").is_dir():
        globs.append("src/**")
    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        try:
            data = tomllib.loads(pyproj.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - malformed pyproject falls back to fs scan
            data = {}
        tool = data.get("tool") or {}
        st = tool.get("setuptools") or {}
        for pkg in st.get("packages") or []:
            if isinstance(pkg, str) and pkg:
                top = pkg.split(".")[0]
                g = f"{top}/**"
                if (root / top).is_dir() and g not in globs:
                    globs.append(g)
        pkg_data = st.get("package-data") or {}
        if isinstance(pkg_data, dict):
            for pkg, pats in pkg_data.items():
                if isinstance(pats, list):
                    for pat in pats:
                        if isinstance(pat, str) and pat:
                            g = pat if "/" in pat else f"**/{pat}"
                            if g not in globs:
                                globs.append(g)
        hatch = ((tool.get("hatch") or {}).get("build") or {}).get("targets") or {}
        for target in ("wheel", "sdist"):
            for inc in (hatch.get(target) or {}).get("packages") or []:
                if isinstance(inc, str) and inc:
                    g = f"{inc.rstrip('/')}/**"
                    if g not in globs:
                        globs.append(g)
    try:
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name.startswith("venv"):
                continue
            if child.name in _NON_PKG_DIRS:
                continue
            if (child / "__init__.py").is_file():
                g = f"{child.name}/**"
                if g not in globs:
                    globs.append(g)
    except OSError:
        pass
    return globs or ["src/**"]


def default_job_inputs(root: Path) -> dict[str, list[str]]:
    """Built-in per-job input globs when ci/test-select.toml does not override a job."""
    pkg = detect_package_globs(root)
    return {
        "pytest": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "pytest_full": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "pytest_windows": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "pytest_macos": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "pytest_linux_arm64": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "pytest_os": [*pkg, "tests/**", "pyproject.toml", "tools/**", ".github/workflows/**", ".github/actions/**",
             "workflow-templates/**", "tools/ci-lock/**", "ci/test-select.toml", "conftest.py"],
        "codeql_python": [*pkg, "pyproject.toml"],
        "codeql_actions": [".github/workflows/**"],
        "actionlint": [".github/workflows/**"],
        "pack": [
            "pyproject.toml", "MANIFEST.in", *pkg, "build_backend/**",
            "ci/hygiene.toml", "ci/check_dist.py", "ci/wheel_smoke.sh",
            "tools/check_pack.py",
        ],
        "package": ["pyproject.toml", "MANIFEST.in", *pkg, "build_backend/**"],
        "hygiene": ["**"],
    }


def load_job_inputs(root: Path) -> dict[str, list[str]]:
    """Load [job_inputs] overrides from ci/test-select.toml merged onto defaults."""
    merged = default_job_inputs(root)
    cfg_path = root / SELECT_CONFIG_REL
    if not cfg_path.is_file():
        return merged
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - fall back to defaults if unparseable
        return merged
    raw = data.get("job_inputs")
    if isinstance(raw, dict):
        for job, globs in raw.items():
            if isinstance(job, str) and isinstance(globs, list) and all(isinstance(g, str) for g in globs):
                merged[job] = list(globs)
    return merged


def _list_repo_files(root: Path) -> list[str]:
    """Tracked git files (POSIX relative paths), or walked files if not a git repo."""
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if proc.returncode == 0:
        return sorted(p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p)
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel.startswith(".git/"):
            continue
        out.append(rel)
    return out


def input_hash(
    root: Path,
    job: str,
    job_inputs: dict[str, list[str]] | None = None,
    *,
    extra_globs: list[str] | None = None,
) -> str:
    """sha256 over the names and bytes of every tracked file matching job's input globs.

    Falls back to the whole git tree SHA when a job has no declared or default globs.
    Returns '' if the glob list is explicitly empty (e.g. pr_text, which is not file-hashed).
    """
    mapping = job_inputs if job_inputs is not None else load_job_inputs(root)
    globs = mapping.get(job)
    if globs is None:
        if extra_globs:
            globs = list(extra_globs)
        else:
            try:
                return _git(root, "rev-parse", "HEAD^{tree}")
            except subprocess.CalledProcessError:
                return ""
    else:
        globs = list(globs) + list(extra_globs or [])
    if not globs:
        return ""
    matched = [rel for rel in _list_repo_files(root) if any(match_glob(rel, g) for g in globs)]
    h = hashlib.sha256()
    for rel in matched:
        p = root / rel
        if p.is_file():
            h.update(rel.encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# ---- the fingerprint -------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return out.stdout.strip()


def lock_hash(root: Path, lock_glob: str) -> str:
    """sha256 over the names and bytes of every file the glob matches; '' when none match."""
    files = sorted(p for p in root.glob(lock_glob) if p.is_file())
    if not files:
        return ""
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def components(env: dict[str, str], root: Path, workflow: str, lock_glob: str) -> dict[str, str]:
    """What must be equal for a v1 whole-tree pass to count. An empty value makes the key unusable."""
    event = env.get("EVENT_NAME", "")
    base = env.get("PR_BASE_SHA", "")
    if not base and event in TREE_EVENTS:
        base = "none"
    return {
        "os": "%s-%s" % (env.get("RUNNER_OS", ""), env.get("RUNNER_ARCH", "")),
        "image": "%s-%s" % (env.get("ImageOS", ""), env.get("ImageVersion", "")),
        "py": platform.python_version(),
        "tree": _git(root, "rev-parse", "HEAD^{tree}"),
        "wf": _git(root, "rev-parse", "HEAD:" + workflow),
        "lock": lock_hash(root, lock_glob),
        "base": base,
    }


def key_for(job: str, comps: dict[str, str]) -> str:
    """The v1 step name a job records and the lookup compares; '' when a part is missing."""
    if not job or any(not v or v == "-" for v in comps.values()):
        return ""
    return KEY_PREFIX + " ".join(["job=" + job] + ["%s=%s" % (k, comps[k]) for k in sorted(comps)])


def input_key_for(
    job: str,
    digest: str,
    *,
    os_name: str,
    py_version: str,
    scope_mode: str = "selected",
) -> str:
    """The v2 per-job input-hash key: (job, input_hash, os, py_version, scope_mode).

    Returns '' if any part is empty or scope_mode is invalid.
    """
    if not job or not digest or not os_name or os_name == "-" or not py_version:
        return ""
    if scope_mode not in SCOPE_MODES:
        return ""
    parts = {
        "input": digest,
        "os": os_name,
        "py": py_version,
        "scope": scope_mode,
    }
    return KEY_PREFIX_V2 + " ".join(["job=" + job] + ["%s=%s" % (k, parts[k]) for k in sorted(parts)])


def is_v2_key(key: str) -> bool:
    return (key or "").startswith(KEY_PREFIX_V2)


def _os_from_env(env: dict[str, str]) -> str:
    os_part = (env.get("RUNNER_OS") or "").strip()
    arch_part = (env.get("RUNNER_ARCH") or "").strip()
    if os_part and arch_part:
        return f"{os_part}-{arch_part}"
    return os_part


# ---- the policy ------------------------------------------------------------

def _is_fold_pr(env: dict[str, str], base: str = "main", head_prefix: str = "release/") -> bool:
    return (
        env.get("EVENT_NAME", "") == EVENT
        and (env.get("PR_BASE_REF") or "").strip() == base
        and (env.get("PR_HEAD_REF") or "").strip().startswith(head_prefix)
    )


def refusal(env: dict[str, str], never_base: str = "main", *, scope_mode: str = "") -> str:
    """Why this run may never skip anything, or '' when skipping is allowed.

    When scope_mode == 'full', a release fold PR into never_base (release/* -> main)
    is allowed to reuse an earlier full pass with the exact same v2 key; a selected
    pass has scope=selected so it can never match a full fold lookup.
    """
    event = env.get("EVENT_NAME", "")
    if event in TREE_EVENTS:
        return ""
    if event != EVENT:
        return "event %s never skips (only %s do)" % (event or "none", ", ".join(ALLOWED_EVENTS))
    if env.get("PR_HEAD_REPO", "") != env.get("GITHUB_REPOSITORY", "x"):
        return "a pull request from a fork runs every job fresh"
    base_ref = env.get("PR_BASE_REF", "")
    if base_ref in ("", never_base):
        if scope_mode == "full" and never_base and _is_fold_pr(env, base=never_base):
            return ""
        return "a pull request onto %s runs every job fresh" % (base_ref or "an unknown base")
    return ""


# ---- the lookup ------------------------------------------------------------

def _tree_from_keys(keys: dict[str, str]) -> str:
    """extract the tree=<sha> component from any non-empty v1 fingerprint key."""
    for key in keys.values():
        for part in (key or "").split():
            if part.startswith("tree=") and len(part) > 5:
                return part[5:]
    return ""


def _any_v2_key(keys: dict[str, str]) -> bool:
    return any(is_v2_key(k) for k in keys.values() if k)


def candidates(
    fetch: Callable[[str], object],
    repo: str,
    pr: str,
    head: str,
    tree: str = "",
    *,
    input_hash_mode: bool = False,
) -> list[str]:
    """Commits whose check runs are searched for an earlier pass.

    v1 (whole-tree):
      With a PR number: head + PR commits with head's tree.
      Without a PR number (merge_group, push, tag): head + recent same-repo
      workflow run commits whose head_commit.tree_id matches tree.
    v2 (per-job input hash):
      Head, plus PR commits (if pr is set), plus recent same-repo workflow run
      commits (including workflow_dispatch and schedule runs) so an unrelated
      file edit or a manual/off-peak run can satisfy an unchanged job's key.
      Whether a run counts is always decided by the exact key in verify().
    """
    shas: list[str] = [head]
    if pr:
        commits: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            batch = list(fetch(f"/repos/{repo}/pulls/{pr}/commits?per_page={PAGE}&page={page}"))
            commits.extend(batch)
            if len(batch) < PAGE:
                break
        if input_hash_mode:
            for c in reversed(commits):
                sha = str(c.get("sha") or "")
                if sha and sha not in shas:
                    shas.append(sha)
        else:
            trees = {c["sha"]: c["commit"]["tree"]["sha"] for c in commits}
            same = [sha for sha in reversed(list(trees)) if head in trees and trees[sha] == trees[head] and sha != head]
            return [head] + same
    if not input_hash_mode and not tree:
        return shas
    allowed = V2_RECORD_EVENTS if input_hash_mode else ALLOWED_EVENTS
    data = fetch(f"/repos/{repo}/actions/runs?per_page={PAGE}")
    for run in (data.get("workflow_runs") or []) if isinstance(data, dict) else []:
        if (run.get("repository") or {}).get("full_name") != repo:
            continue
        if (run.get("head_repository") or {}).get("full_name") != repo:
            continue
        if run.get("event") not in allowed:
            continue
        if not input_hash_mode and (run.get("head_commit") or {}).get("tree_id") != tree:
            continue
        sha = str(run.get("head_sha") or "")
        if sha and sha not in shas:
            shas.append(sha)
    return shas


def check_runs(fetch: Callable[[str], object], repo: str, sha: str) -> tuple[list[dict], bool]:
    """Every attempt of every check run on a sha (filter=all), and whether the list was cut off."""
    runs: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        data = fetch(f"/repos/{repo}/commits/{sha}/check-runs?filter=all&per_page={PAGE}&page={page}")
        batch = list(data.get("check_runs") or [])
        runs.extend(batch)
        if len(batch) < PAGE or len(runs) >= int(data.get("total_count") or 0):
            return runs, False
    return runs, True


def newest_conclusive(runs: list[dict], job: str) -> dict | None:
    rows = [r for r in runs if r.get("name") == job and r.get("status") == "completed"
            and (r.get("conclusion") or "") in CONCLUSIVE]
    if not rows:
        return None
    return max(rows, key=lambda r: (r.get("completed_at") or "", int(r.get("id") or 0)))


def verify(fetch: Callable[[str], object], repo: str, run: dict, key: str, workflow: str,
           seen: dict[str, dict]) -> str:
    """'' when the earlier job really is this repo's own passing run with this key, else why not."""
    m = DETAILS.search(run.get("details_url") or "")
    if not m:
        return "check run has no workflow job link"
    run_id, job_id = m.group(1), m.group(2)
    if run_id not in seen:
        seen[run_id] = fetch(f"/repos/{repo}/actions/runs/{run_id}")
    wr = seen[run_id]
    if (wr.get("repository") or {}).get("full_name") != repo or \
            (wr.get("head_repository") or {}).get("full_name") != repo:
        return "earlier run is not from this repository's own branch"
    allowed = V2_RECORD_EVENTS if is_v2_key(key) else ALLOWED_EVENTS
    if wr.get("event") not in allowed:
        return "earlier run event is %s, not in %s" % (wr.get("event"), ", ".join(allowed))
    if workflow and not is_v2_key(key) and not str(wr.get("path") or "").startswith(workflow):
        return "earlier run is another workflow"
    job = fetch(f"/repos/{repo}/actions/jobs/{job_id}")
    if job.get("conclusion") != "success":
        return "earlier job conclusion is %s" % job.get("conclusion")
    steps = [s for s in job.get("steps") or [] if s.get("name") == key and s.get("conclusion") == "success"]
    if not steps:
        return "earlier job recorded a different key (code, workflow, lock, runner or python differ)"
    return ""


OS_REUSE_JOBS: dict[str, tuple[str, str]] = {
    # job -> (os name prefix recorded by that runner, architecture or "")
    "pytest_windows": ("Windows", ""),
    "pytest_macos": ("macOS", ""),
    "pytest_linux_arm64": ("Linux", "ARM64"),
}
DEFAULT_OS_PYTHON_VERSIONS = ("3.10", "3.13")


def os_python_versions(env: dict[str, str]) -> list[str]:
    raw = (env.get("REUSE_OS_PYTHON_VERSIONS") or "").strip()
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    if isinstance(data, list):
        out = [str(v).strip() for v in data if str(v).strip()]
        if out:
            return out
    return list(DEFAULT_OS_PYTHON_VERSIONS)


def leg_job_name(name: str) -> str:
    """The called job part of a check run name: `caller / job (m)` -> `job (m)`."""
    return (name or "").rsplit(" / ", 1)[-1].strip()


def is_os_leg(name: str, job: str) -> bool:
    leg = leg_job_name(name)
    return leg == job or (leg.startswith(job + " (") and leg.endswith(")"))


def leg_python(name: str) -> str:
    leg = leg_job_name(name)
    if "(" not in leg or not leg.endswith(")"):
        return ""
    inside = leg[leg.index("(") + 1:-1]
    return inside.split(",")[-1].strip()


def parse_v2_key(key: str) -> dict[str, str]:
    if not is_v2_key(key):
        return {}
    out: dict[str, str] = {}
    for part in key[len(KEY_PREFIX_V2):].split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def recorded_v2_key(job_json: dict, job: str) -> str:
    for st in job_json.get("steps") or []:
        name = str(st.get("name") or "")
        parts = parse_v2_key(name)
        if parts.get("job") == job and st.get("conclusion") == "success":
            return name
    return ""


def _py_matches(recorded: str, version: str) -> bool:
    recorded = (recorded or "").strip()
    version = (version or "").strip()
    return bool(recorded) and bool(version) and (recorded == version or recorded.startswith(version + "."))


def find_os_job(
    fetch: Callable[[str], object],
    repo: str,
    pool: list[dict],
    job: str,
    digest: str,
    scope_mode: str,
    versions: list[str],
    workflow: str,
    seen: dict[str, dict],
) -> tuple[dict | None, str]:
    """(one passing leg check run, '') when every expected matrix leg of an OS
    job passed with this input hash, scope, and OS; else (None, why).

    The lookup runs on Linux, so it cannot rebuild the OS runner's key from its
    own environment. It reads the v2 key each leg recorded and compares the
    input hash, scope, OS, and Python version. A leg whose conclusion was
    masked by continue-on-error still counts only when it recorded its key,
    which happens only after pytest succeeded.
    """
    os_prefix, arch = OS_REUSE_JOBS[job]
    legs = [r for r in pool if is_os_leg(str(r.get("name") or ""), job)]
    if not legs:
        return None, "no earlier run of this OS job"
    first: dict | None = None
    for version in versions:
        rows = []
        for r in legs:
            if r.get("status") != "completed" or (r.get("conclusion") or "") not in CONCLUSIVE:
                continue
            named = leg_python(str(r.get("name") or ""))
            if named and not _py_matches(named, version) and named != version:
                continue
            rows.append(r)
        if not rows:
            return None, "no earlier conclusive leg for Python %s" % version
        run = max(rows, key=lambda r: (r.get("completed_at") or "", int(r.get("id") or 0)))
        if run.get("conclusion") != "success":
            return None, "newest conclusive leg for Python %s is %s" % (version, run.get("conclusion"))
        m = DETAILS.search(run.get("details_url") or "")
        if not m:
            return None, "leg check run has no workflow job link"
        run_id, job_id = m.group(1), m.group(2)
        if run_id not in seen:
            seen[run_id] = fetch(f"/repos/{repo}/actions/runs/{run_id}")
        wr = seen[run_id]
        if (wr.get("repository") or {}).get("full_name") != repo or \
                (wr.get("head_repository") or {}).get("full_name") != repo:
            return None, "earlier run is not from this repository's own branch"
        if wr.get("event") not in V2_RECORD_EVENTS:
            return None, "earlier run event is %s" % wr.get("event")
        job_json = fetch(f"/repos/{repo}/actions/jobs/{job_id}")
        key = recorded_v2_key(job_json, job)
        if not key:
            return None, "leg for Python %s recorded no passing v2 key" % version
        parts = parse_v2_key(key)
        if parts.get("input") != digest:
            return None, "leg for Python %s recorded a different input hash" % version
        if parts.get("scope") != scope_mode:
            return None, "leg for Python %s recorded scope %s, not %s" % (version, parts.get("scope"), scope_mode)
        os_part = parts.get("os", "")
        if not os_part.startswith(os_prefix) or (arch and not os_part.endswith(arch)):
            return None, "leg for Python %s ran on %s, not %s" % (version, os_part, job)
        if not _py_matches(parts.get("py", ""), version):
            return None, "leg recorded Python %s, not %s" % (parts.get("py"), version)
        if first is None:
            first = run
    return first, ""


def find(
    fetch: Callable[[str], object],
    repo: str,
    pr: str,
    head: str,
    jobs: list[str],
    keys: dict[str, str],
    workflow: str,
    log: Callable[[str], None] = print,
) -> dict[str, dict | None]:
    """job -> the earlier passing check run, or None."""
    out: dict[str, dict | None] = {j: None for j in jobs}
    why: dict[str, str] = {}
    pool: list[dict] = []
    cut = False
    v2_mode = _any_v2_key(keys)
    for sha in candidates(fetch, repo, pr, head, tree=_tree_from_keys(keys), input_hash_mode=v2_mode):
        runs, more_cut = check_runs(fetch, repo, sha)
        pool.extend(runs)
        cut = cut or more_cut
    seen: dict[str, dict] = {}
    for job in jobs:
        if not keys.get(job):
            why[job] = "no usable key (a fingerprint part is empty)"
            continue
        if v2_mode and job in OS_REUSE_JOBS:
            parts = parse_v2_key(keys[job])
            run, bad = find_os_job(
                fetch, repo, pool, job, parts.get("input", ""),
                parts.get("scope", ""), os_python_versions(os.environ), workflow, seen,
            )
            if run is None:
                why[job] = bad
            else:
                out[job] = run
            continue
        run = newest_conclusive(pool, job)
        if run is None:
            why[job] = "no earlier conclusive run on this tree in this pull request"
        elif run["conclusion"] != "success":
            why[job] = "newest conclusive run is %s: %s" % (run["conclusion"], run.get("html_url"))
        else:
            bad = verify(fetch, repo, run, keys[job], workflow, seen)
            if bad:
                why[job] = bad
            else:
                out[job] = run
    if cut:
        log("reuse: more than %d check runs on a candidate; nothing is reused" % (PAGE * MAX_PAGES))
        out = {j: None for j in jobs}
        why = {j: "check run list too long" for j in jobs}
    for job in jobs:
        run = out[job]
        if run:
            log("reuse: %s passed earlier on the same fingerprint: %s" % (job, run.get("html_url")))
        else:
            log("reuse: %s runs: %s" % (job, why.get(job, "no earlier pass")))
    return out


def main(argv: list[str] | None = None, env: dict[str, str] | None = None,
         fetch: Callable[[str], object] | None = None, root: Path | None = None) -> int:
    env = dict(os.environ) if env is None else env
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", metavar="JOB", help="print the fingerprint key for JOB")
    ap.add_argument("--jobs", default="", help="space-separated job names to look up")
    ap.add_argument("--workflow", default=".github/workflows/ci.yml")
    ap.add_argument("--lock-glob", default="tools/ci-lock/*.txt")
    ap.add_argument("--never-base", default="main", help="a pull request onto this branch never skips")
    ap.add_argument("--input-hash", action="store_true",
                    help="use v2 per-job input hashing (job, input_hash, os, py_version, scope_mode)")
    ap.add_argument("--scope-mode", default="",
                    help="scope mode for v2 keys: selected, full, or mapped (default: selected)")
    args = ap.parse_args(argv)
    root = root or Path.cwd()
    out_path = env.get("GITHUB_OUTPUT")
    use_v2 = args.input_hash or str(env.get("REUSE_INPUT_HASH", "")).lower() in ("1", "true", "yes")
    scope_mode = args.scope_mode or env.get("REUSE_SCOPE_MODE", "") or ("selected" if use_v2 else "")

    def emit(name: str, value: str) -> None:
        print("%s=%s" % (name, value))
        if out_path:
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write("%s=%s\n" % (name, value))

    if args.key:
        if use_v2:
            digest = input_hash(root, args.key)
            key = input_key_for(
                args.key,
                digest,
                os_name=_os_from_env(env),
                py_version=platform.python_version(),
                scope_mode=scope_mode or "selected",
            )
            emit("key", key)
        else:
            emit("key", key_for(args.key, components(env, root, args.workflow, args.lock_glob)))
        return 0
    jobs = args.jobs.split()
    if not jobs:
        print("reuse: --jobs or --key is required", file=sys.stderr)
        return 2
    no = refusal(env, args.never_base, scope_mode=scope_mode if use_v2 else "")
    if no:
        print("reuse: " + no + "; every job runs")
        emit("keys", "{}")
        emit("passed", json.dumps({j: "" for j in jobs}, sort_keys=True, separators=(",", ":")))
        return 0
    repo, head, token = env.get("GITHUB_REPOSITORY", ""), env.get("HEAD_SHA", ""), env.get("GH_TOKEN", "")
    pr = env.get("PR_NUMBER", "")
    if not (repo and head and (token or fetch)):
        print("reuse: GITHUB_REPOSITORY, HEAD_SHA and GH_TOKEN are required", file=sys.stderr)
        return 2
    if env.get("EVENT_NAME", "") == EVENT and not pr:
        print("reuse: PR_NUMBER is required for pull_request", file=sys.stderr)
        return 2
    get = fetch or (lambda path: http_fetch(path, token))
    if use_v2:
        job_inputs = load_job_inputs(root)
        os_name = _os_from_env(env)
        py_ver = platform.python_version()
        keys = {
            j: input_key_for(
                j,
                input_hash(root, j, job_inputs),
                os_name=os_name,
                py_version=py_ver,
                scope_mode=scope_mode or "selected",
            )
            for j in jobs
        }
    else:
        comps = components(env, root, args.workflow, args.lock_glob)
        keys = {j: key_for(j, comps) for j in jobs}
    emit("keys", json.dumps(keys, sort_keys=True, separators=(",", ":")))
    try:
        found = find(get, repo, env.get("PR_NUMBER", ""), head, jobs, keys, args.workflow)
    except ApiError as exc:
        print("reuse failed: %s" % exc)
        return 1
    passed = {j: (r.get("html_url") if r else "") for j, r in found.items()}
    emit("passed", json.dumps(passed, sort_keys=True, separators=(",", ":")))
    if env.get("GITHUB_STEP_SUMMARY"):
        lines = ["### Reused passes", "", "| job | result |", "| --- | --- |"]
        lines += ["| %s | %s |" % (j, "skipped, passed earlier: " + u if u else "runs") for j, u in passed.items()]
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

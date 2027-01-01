"""classify shared-pin bumps and narrow docs-only or spin-only changes.

Imported by tools/gate_plan.py select. Kept apart from the planner so the
classification rules and their precision/recall notes live in one place.

Filter tradeoffs
----------------
Selection decides which jobs run, so a wrong skip can merge a regression
while a wrong run only costs runner time. The rules here are therefore
recall-biased: a change is narrowed only when it is proven to touch nothing
else (every changed line is a shared pin, every changed path is ordinary
documentation, or every changed path is under verify/spin/). Anything
unknown, unreadable, or mixed keeps the broader plan that path selection
already produced. Blocking checks (ci_gate, the pin consistency check) stay
precision-biased: they fail only on a proven mismatch.

Pin-only bumps
--------------
A pin-only diff changes nothing except si4ai/.github commit SHAs in
.github/workflows/** (uses: ...@sha, or ref: next to repository:
si4ai/.github) and/or .github/si4ai-pin. The product code is identical, so
the jobs worth running depend on what changed between the two shared
commits:

  publish   only actions/publish-pypi/**, release workflows, release tools
            or docs changed: workflow lint (actionlint) and the pin check.
  runner    only tools/run_os_pytest.py changed: a pytest smoke run
            (collection) plus the OS pytest jobs the event already plans.
  docs      only Markdown changed: workflow lint and the pin check.
  broad     anything else, or the shared commits cannot be compared:
            keep the plan from path selection (recall-biased fallback).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

PIN_FILE = ".github/si4ai-pin"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
USES_PIN_RE = re.compile(r"^(\s*(?:-\s*)?uses:\s*['\"]?si4ai/\.github(?:/[^@\s'\"]+)?@)([^\s'\"#]+)(.*)$")
REPO_RE = re.compile(r"^\s*repository:\s*['\"]?si4ai/\.github['\"]?\s*(?:#.*)?$")
REF_RE = re.compile(r"^(\s*ref:\s*['\"]?)([^\s'\"#]+)(.*)$")
KEY_RE = re.compile(r"^(\s*)(?:-\s*)?[A-Za-z_][\w-]*:")
ZERO_SHA = "0" * 40

PUBLISH_PREFIXES = (
    "actions/publish-pypi/",
    ".github/workflows/release",
    "tools/release_",
    "docs/release",
)
RUNNER_PATHS = ("tools/run_os_pytest.py",)

# Jobs that a narrowed class turns off. Always-on checks (hygiene, hidden
# code, pr text, role trailer) are not listed: they keep running.
HEAVY_PREFIXES = ("pytest", "codeql", "pack", "package", "protocol", "spin", "sql")
LIGHT_JOBS = ("actionlint",)

DOC_SUFFIXES = (".md", ".rst", ".adoc")
PACKAGED_DOCS = ("readme.md", "license", "license.md", "license.txt", "changelog.md", "manifest.in")


def _git(root: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=root, check=False, capture_output=True)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def change_range(env: dict[str, str]) -> tuple[str, str] | None:
    """(base, head) for the event, matching the template's changed-file step."""
    event = env.get("EVENT_NAME", "")
    base = head = ""
    if event == "pull_request":
        base, head = env.get("PR_BASE", ""), env.get("PR_HEAD", "")
    elif event == "merge_group":
        base, head = env.get("MQ_BASE", ""), env.get("MQ_HEAD", "")
    elif event == "push":
        base, head = env.get("PUSH_BEFORE", ""), env.get("PUSH_AFTER", "")
    base, head = base.strip(), head.strip()
    if not base or not head or base == ZERO_SHA:
        return None
    return base, head


def _pin_lines(text: str) -> list[tuple[str, str]]:
    """Each line as (text with any shared pin blanked, the pin or '')."""
    out: list[tuple[str, str]] = []
    lines = text.splitlines()
    ref_lines: dict[int, None] = {}
    for i, line in enumerate(lines):
        if not REPO_RE.match(line):
            continue
        indent = len(line) - len(line.lstrip())
        for j in range(i + 1, len(lines)):
            nxt = lines[j]
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                continue
            k = KEY_RE.match(nxt)
            if k and len(k.group(1)) < indent:
                break
            r = REF_RE.match(nxt)
            if r and len(r.group(1)) - len(r.group(1).lstrip()) == indent:
                ref_lines[j] = None
                break
    for i, line in enumerate(lines):
        m = USES_PIN_RE.match(line)
        if m:
            out.append((m.group(1) + "<pin>" + m.group(3), m.group(2)))
            continue
        if i in ref_lines:
            r = REF_RE.match(line)
            assert r is not None
            out.append((r.group(1) + "<pin>" + r.group(3), r.group(2)))
            continue
        out.append((line, ""))
    return out


def _file_at(root: Path, rev: str, path: str) -> str | None:
    return _git(root, "show", f"{rev}:{path}")


def pin_only_change(root: Path, base: str, head: str, changed: list[str]) -> tuple[str, str] | None:
    """(old pin, new pin) when the diff only moves shared pins, else None."""
    if not changed:
        return None
    for f in changed:
        if f != PIN_FILE and not (f.startswith(".github/workflows/") and f.endswith((".yml", ".yaml"))):
            return None
    old: set[str] = set()
    new: set[str] = set()
    for f in changed:
        before = _file_at(root, base, f)
        after = _file_at(root, head, f)
        if before is None or after is None:
            return None  # added or deleted file: not a pure pin move
        if f == PIN_FILE:
            b, a = before.strip(), after.strip()
            if b == a:
                return None
            old.add(b)
            new.add(a)
            continue
        pb, pa = _pin_lines(before), _pin_lines(after)
        if [t for t, _ in pb] != [t for t, _ in pa]:
            return None
        for (_, x), (_, y) in zip(pb, pa):
            if x != y:
                old.add(x)
                new.add(y)
    if len(old) != 1 or len(new) != 1:
        return None
    o, n = old.pop(), new.pop()
    if not SHA_RE.match(o) or not SHA_RE.match(n) or o == n:
        return None
    return o, n


def shared_root(root: Path, env: dict[str, str]) -> Path | None:
    for cand in (env.get("SHARED_GITHUB_ROOT", ""), str(root / ".si4ai-github")):
        if cand and (Path(cand) / ".git").exists():
            return Path(cand)
    return None


def classify_shared(shared: Path | None, old: str, new: str) -> tuple[str, list[str], str]:
    """(class, shared paths changed, reason). Unknown compares return 'broad'."""
    if shared is None:
        return "broad", [], "no local si4ai/.github checkout to compare the pins"
    for sha in (old, new):
        if _git(shared, "cat-file", "-e", f"{sha}^{{commit}}") is None:
            _git(shared, "fetch", "--quiet", "--no-tags", "origin", sha)
        if _git(shared, "cat-file", "-e", f"{sha}^{{commit}}") is None:
            return "broad", [], f"shared commit {sha[:12]} is not available locally"
    raw = _git(shared, "diff", "--name-only", "--no-renames", old, new)
    if raw is None:
        return "broad", [], "git diff between the shared pins failed"
    paths = sorted(p for p in raw.splitlines() if p.strip())
    if not paths:
        return "docs", [], "the shared pins have identical trees"
    if all(p.startswith(PUBLISH_PREFIXES) for p in paths):
        return "publish", paths, "only the shared publish/release path changed"
    if all(p in RUNNER_PATHS for p in paths):
        return "runner", paths, "only the shared OS pytest runner changed"
    if all(p.endswith(".md") for p in paths):
        return "docs", paths, "only shared documentation changed"
    return "broad", paths, "shared change is not a known narrow class"


def pytest_targets(entries) -> list[str]:
    """Keep only .py file targets and their pytest ::node ids."""
    targets = []
    for entry in entries or []:
        if entry:
            target = str(entry)
            if target.split("::", 1)[0].endswith(".py"):
                targets.append(target)
    return targets


def filter_test_plan(res: dict) -> dict:
    """keep only python pytest targets; if none remain, run the full suite."""
    updates: dict[str, list[str]] = {}
    for key in ("selected_tests", "mapped_tests"):
        if key in res:
            original = res[key] or []
            filtered = pytest_targets(original)
            if filtered != list(original):
                updates[key] = filtered
    if not updates:
        return res
    out = dict(res)
    out.update(updates)
    if (
        res.get("selected_tests")
        and not out.get("selected_tests")
        and res.get("pytest_mode") in ("selected", "mapped")
    ):
        out["pytest_mode"] = "full"
        out["flags"] = {**(res.get("flags") or {}), "pytest": "true"}
        out["pytest_fallback_reason"] = "no selected pytest target is a .py file; falling back to full pytest"
    return out


def _is_heavy(job: str) -> bool:
    return job.startswith(HEAVY_PREFIXES)


def narrow_pin_only(res: dict, cls: str) -> dict:
    flags = dict(res["flags"])
    if cls == "broad":
        return filter_test_plan(res)
    for job in list(flags):
        if _is_heavy(job):
            flags[job] = "false"
    flags["actionlint"] = "true"
    mode, tests = "none", []
    if cls == "runner":
        flags["pytest"] = "true"
        mode = "smoke"
        for job in list(flags):
            if job in ("pytest_windows", "pytest_macos", "pytest_linux_arm64", "pytest_os"):
                flags[job] = res["flags"].get(job, "false")
    out = dict(res)
    out.update(flags=flags, pytest_mode=mode, selected_tests=tests, codeql_languages=[])
    return filter_test_plan(out)


def is_ordinary_doc(path: str) -> bool:
    """docs/** or Markdown outside tests/, excluding packaged root files."""
    low = path.lower()
    if low.startswith("tests/") or "/tests/" in low:
        return False
    if "/" not in low and low in PACKAGED_DOCS:
        return False
    if low.startswith("verify/spin/") or low.startswith("docs/protocol"):
        return False  # spin and protocol docs feed the spin checks
    if low.startswith(("docs/", "doc/")):
        return True
    return low.endswith(DOC_SUFFIXES)


def narrow_docs_only(res: dict, files: list[str]) -> dict:
    """Ordinary docs run doc/hygiene checks only; declared mapped tests stay."""
    if not files or not all(is_ordinary_doc(f) for f in files):
        return filter_test_plan(res)
    flags = dict(res["flags"])
    mapped = list(res.get("mapped_tests") or [])
    for job in list(flags):
        if _is_heavy(job) and not (mapped and job == "pytest"):
            flags[job] = "false"
    out = dict(res)
    out["flags"] = flags
    if mapped:
        out["pytest_mode"] = "mapped"
        out["selected_tests"] = sorted(mapped)
    else:
        out["pytest_mode"] = "none"
        out["selected_tests"] = []
    out["codeql_languages"] = []
    out["docs_only"] = True
    return filter_test_plan(out)


def narrow_spin_only(res: dict, files: list[str], sel_cfg: dict) -> dict:
    """verify/spin/** only: the spin/protocol jobs plus their mapped tests."""
    if not files or not all(f.startswith("verify/spin/") for f in files):
        return filter_test_plan(res)
    flags = dict(res["flags"])
    spin_jobs = {
        j for j in flags
        if "spin" in j or j.startswith("protocol")
    }
    for rule in sel_cfg.get("rule") or []:
        if isinstance(rule, dict) and any(str(p).startswith("verify/spin/") for p in rule.get("paths") or []):
            spin_jobs |= {str(j) for j in rule.get("jobs") or [] if "spin" in str(j) or str(j).startswith("protocol")}
    if not spin_jobs:
        spin_jobs = {"protocol_conformance"}
    mapped = list(res.get("mapped_tests") or [])
    for job in list(flags):
        if _is_heavy(job) and job not in spin_jobs and not (mapped and job == "pytest"):
            flags[job] = "false"
    for job in spin_jobs:
        flags[job] = "true"
    out = dict(res)
    out["flags"] = flags
    out["codeql_languages"] = []
    if mapped:
        flags["pytest"] = "true"
        out["pytest_mode"] = "mapped"
        out["selected_tests"] = sorted(mapped)
    elif res.get("pytest_mode") == "selected" and res.get("selected_tests"):
        out["pytest_mode"] = "selected"
    else:
        flags["pytest"] = "false"
        out["pytest_mode"] = "none"
        out["selected_tests"] = []
    return filter_test_plan(out)


def apply_narrowing(
    res: dict,
    files: list[str],
    root: Path,
    env: dict[str, str],
    sel_cfg: dict,
) -> dict:
    """Apply pin-only, docs-only and spin-only narrowing; record the reason."""
    out = dict(res)
    out["change_class"] = "paths"
    rng = change_range(env)
    if rng and files:
        pins = pin_only_change(root, rng[0], rng[1], files)
        if pins:
            cls, shared_paths, reason = classify_shared(shared_root(root, env), *pins)
            out = narrow_pin_only(out, cls)
            out = dict(out)
            out["change_class"] = f"pin-{cls}"
            out["pin_change"] = {"old": pins[0], "new": pins[1], "shared_paths": shared_paths, "reason": reason}
            return filter_test_plan(out)
    if files and all(is_ordinary_doc(f) for f in files):
        docs = dict(narrow_docs_only(out, files))
        docs["change_class"] = "docs"
        return filter_test_plan(docs)
    if files and all(f.startswith("verify/spin/") for f in files):
        spin = dict(narrow_spin_only(out, files, sel_cfg))
        spin["change_class"] = "spin"
        spin["docs_only"] = False
        return filter_test_plan(spin)
    return filter_test_plan(out)


def drop_empty_os_jobs(jobs: list[str], env: dict[str, str]) -> list[str]:
    """remove an OS pytest job the outer select proved has no OS tests.

    OS_RUN_<TARGET>=false means rco tests --os found nothing for that OS.
    Unset or any other value keeps the job (fail closed). A manual dispatch
    that names the suite keeps it.
    """
    suite = (env.get("DISPATCH_SUITE") or "").strip()
    if env.get("EVENT_NAME") == "workflow_dispatch" and suite and suite not in ("auto",):
        return jobs
    drop = set()
    for target in ("windows", "macos", "linux_arm64"):
        if (env.get(f"OS_RUN_{target.upper()}") or "").strip().lower() == "false":
            drop.add(f"pytest_{target}")
    return [j for j in jobs if j not in drop]


class SelectorError(RuntimeError):
    """rco tests failed or answered with an unknown select mode."""


def rco_selector(root: Path, env: dict[str, str]):
    """A Linux code-to-test selector backed by `rco tests BASE HEAD --json`.

    Returns None when no commit range is known or rco is not installed, so
    the caller keeps its recall-biased full fallback. The returned callable
    raises SelectorError on an rco error or an unknown select value (full
    fallback), returns every test file when rco says run all, and returns
    the selected list otherwise, including an explicit empty list.
    """
    import shutil

    rng = change_range(env)
    rco = shutil.which("rco")
    if rng is None or not rco:
        return None

    def select(_files: list[str]) -> list[str]:
        proc = subprocess.run(
            [rco, "tests", rng[0], rng[1], "--json", "--repo", str(root)],
            cwd=root, check=False, capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise SelectorError(f"rco tests failed (exit {proc.returncode})")
        try:
            report = json.loads(proc.stdout)
        except ValueError as exc:
            raise SelectorError(f"rco tests wrote invalid json ({exc})") from exc
        mode = report.get("select") if isinstance(report, dict) else None
        if mode == "all":
            picked = pytest_targets(report.get("all_tests")) or pytest_targets(report.get("tests"))
            if picked:
                return picked
            return pytest_targets(
                sorted(
                    p.relative_to(root).as_posix()
                    for p in (root / "tests").rglob("*.py")
                    if p.is_file()
                )
            )
        if mode not in ("tests", "none"):
            raise SelectorError(f"rco tests returned unknown select {mode!r}")
        if mode == "none":
            return []
        return pytest_targets(report.get("tests") or [])

    return select

# Core jobs owned by the shared .github/workflows/ci-core.yml workflow.
CORE_JOBS: frozenset[str] = frozenset({
    "select",
    "reuse",
    "hygiene",
    "hidden_code",
    "pytest",
    "pytest_py311",
    "pytest_py313",
    "pytest_windows",
    "pytest_macos",
    "pytest_linux_arm64",
    "codeql_python",
    "codeql_actions",
    "pack",
    "actionlint",
    "validator",
    "core_gate",
})

# Subset of CORE_JOBS actually implemented as jobs in .github/workflows/ci-core.yml.
CORE_IMPLEMENTED_JOBS: frozenset[str] = frozenset({
    "select",
    "reuse",
    "hygiene",
    "hidden_code",
    "pytest",
    "pytest_py311",
    "pytest_py313",
    "pytest_windows",
    "codeql_python",
    "codeql_actions",
    "pack",
    "actionlint",
    "validator",
    "core_gate",
})

PYTHON_MATRIX_GLOBS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements*.txt",
    "requirements/*.txt",
    "poetry.lock",
    "uv.lock",
    "pdm.lock",
    "Pipfile.lock",
    "tools/ci-lock/*",
)

DEFAULT_PYTHON_MATRIX_JOBS: tuple[str, ...] = ("pytest_py311", "pytest_py313")


def is_python_matrix_trigger(files: list[str]) -> bool:
    """True when any changed file alters packaging, dependencies, or lockfiles."""
    from fnmatch import fnmatch

    for raw in files:
        rel = raw.strip().removeprefix("./")
        if not rel:
            continue
        if any(fnmatch(rel, pat) for pat in PYTHON_MATRIX_GLOBS):
            return True
    return False


def needs_full_python_matrix(flags: dict[str, str], env: dict[str, str]) -> bool:
    """policy #1: Python 3.10 only on ordinary release/* PRs; full 3.10/3.11/3.13
    matrix on dependency/pyproject/lockfile edits, release folds into main,
    main merge_group/push, and scheduled or manual workflow_dispatch runs.
    """
    if str(flags.get("python_matrix_full", "")).lower() == "true":
        return True
    event = (env.get("EVENT_NAME") or "").strip()
    if event in ("schedule", "workflow_dispatch"):
        return True
    base_ref = (env.get("PR_BASE_REF") or "").removeprefix("refs/heads/").strip()
    head_ref = (env.get("PR_HEAD_REF") or "").removeprefix("refs/heads/").strip()
    if event == "pull_request" and base_ref == "main" and head_ref.startswith("release/"):
        return True
    mq_base = (env.get("MQ_BASE_REF") or "").removeprefix("refs/heads/").strip()
    if event == "merge_group" and mq_base == "main":
        return True
    gh_ref = (env.get("GITHUB_REF") or "").removeprefix("refs/heads/").strip()
    if event == "push" and gh_ref == "main":
        return True
    return False

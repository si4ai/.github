#!/usr/bin/env python3
"""Pre-push and pre-PR preflight for builder desks.

One deterministic check to run before git push or gh pr create:

  python3 tools/builder_preflight.py --base origin/main [--head HEAD]
      [--root DIR] [--allow-dirty] [--pr-title TEXT] [--pr-body-file PATH]
      [--run-tests] [--arm-auto-merge PR]

Checks, in order:
  tree      the working tree is clean (a failure unless --allow-dirty)
  roles     every commit in base..head has a Role: trailer
  ascii     changed files, commit messages, and the PR title and body are ASCII
  hygiene   tools/check_hygiene.py --strict on base..head
  pr text   with --pr-title or --pr-body-file, check_hygiene.py --strict on a
            temporary pull_request event holding that title and body
  tests     with --run-tests, the tests rco selects for base..head, run with
            pytest -n 1 (skipped when rco is not installed)
  merge     with --arm-auto-merge PR, print: gh pr merge PR --auto

The hygiene and role checks use the tools next to this script, so a desk
can run the shared copy against any repo checkout given by --root.

Prints a compact summary of at most 15 lines. Exit 0 when every check
passes, 1 when any check fails, 2 on a usage or git error. Standard
library only.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import check_role_trailer as roles_check  # noqa: E402

MAX_LINES = 15


class PreflightError(Exception):
    """A usage or git error; exit 2."""


def git(root: Path, *args: str, check: bool = True) -> bytes:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True)
    if check and proc.returncode != 0:
        raise PreflightError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def resolve(root: Path, rev: str) -> str:
    out = git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    if not out.strip():
        raise PreflightError(f"unknown revision {rev}")
    return out.decode().strip()


def is_ascii(data: bytes) -> bool:
    return all(b < 128 for b in data)


def check_tree(root: Path, allow_dirty: bool) -> tuple[str, bool]:
    lines = [ln for ln in git(root, "status", "--porcelain").decode("utf-8", "replace").splitlines() if ln]
    if not lines:
        return "clean", True
    if allow_dirty:
        return f"dirty ({len(lines)} paths), allowed", True
    return f"dirty ({len(lines)} paths); commit or pass --allow-dirty", False


def check_roles(root: Path, base: str, head: str) -> tuple[str, bool]:
    revs = git(root, "rev-list", f"{base}..{head}").decode().split()
    missing = []
    for rev in revs:
        body = git(root, "log", "-1", "--format=%B", rev).decode("utf-8", "replace")
        if not roles_check.role_values(body):
            missing.append(rev[:12])
    if missing:
        return f"missing Role: trailer in {', '.join(missing)}", False
    return f"ok ({len(revs)} commits)", True


def check_ascii(
    root: Path, base: str, head: str, pr_title: str | None, pr_body: str | None
) -> tuple[str, bool]:
    bad: list[str] = []
    for rev in git(root, "rev-list", f"{base}..{head}").decode().split():
        if not is_ascii(git(root, "log", "-1", "--format=%B", rev)):
            bad.append(f"commit {rev[:12]}")
    merge_base = git(root, "merge-base", base, head).decode().strip()
    names = git(root, "diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", merge_base, head)
    for raw in names.split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8", "replace")
        blob = git(root, "show", f"{head}:{path}", check=False)
        if b"\0" in blob[:8000]:
            continue
        if not is_ascii(raw) or not is_ascii(blob):
            bad.append(path)
    if pr_title is not None and not is_ascii(pr_title.encode("utf-8")):
        bad.append("PR title")
    if pr_body is not None and not is_ascii(pr_body.encode("utf-8")):
        bad.append("PR body")
    if bad:
        shown = ", ".join(bad[:5]) + (" ..." if len(bad) > 5 else "")
        return f"non-ASCII in {shown}", False
    return "ok", True


def run_hygiene(root: Path, args: list[str]) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(TOOLS / "check_hygiene.py"), "--root", str(root), "--strict", *args],
        cwd=root,
        capture_output=True,
        text=True,
    )
    detail = ""
    if proc.returncode != 0:
        hits = [ln[2:] for ln in proc.stdout.splitlines() if ln.startswith("- ")]
        detail = "; ".join(hits[:3]) or proc.stderr.strip()[:120]
    return proc.returncode == 0, detail


def check_tests(root: Path, base: str, head: str) -> tuple[str, bool]:
    rco = shutil.which("rco")
    if not rco:
        return "skipped (rco not installed)", True
    sel = subprocess.run(
        [rco, "tests", "--list", "--repo", str(root), base, head],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if sel.returncode != 0:
        return f"rco tests failed: {sel.stderr.strip()[:100]}", False
    nodes = [ln.strip() for ln in sel.stdout.splitlines() if ln.strip()]
    if not nodes:
        return "ok (rco selected no tests)", True
    files = sorted({n.split("::", 1)[0] for n in nodes})
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    run = subprocess.run(
        [*cmd, "-n", "1", *files], cwd=root, capture_output=True, text=True
    )
    if run.returncode != 0 and "unrecognized arguments: -n" in run.stderr:
        # pytest-xdist is not installed here; run the same selection serially.
        run = subprocess.run([*cmd, *files], cwd=root, capture_output=True, text=True)
    last = (run.stdout.strip().splitlines() or [""])[-1]
    if run.returncode != 0:
        return f"failed ({len(files)} files): {last[:100]}", False
    return f"ok ({len(files)} files): {last[:80]}", True


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="pre-push and pre-PR preflight for builder desks")
    ap.add_argument("--root", type=Path, default=Path("."), help="git work tree (default .)")
    ap.add_argument("--base", required=True, help="base revision, e.g. origin/main or origin/release/0.3.3")
    ap.add_argument("--head", default="HEAD", help="head revision (default HEAD)")
    ap.add_argument("--allow-dirty", action="store_true", help="do not fail on uncommitted changes")
    ap.add_argument("--pr-title", default=None, help="draft PR title to check")
    ap.add_argument("--pr-body-file", type=Path, default=None, help="draft PR body file to check")
    ap.add_argument("--run-tests", action="store_true", help="run the tests rco selects for the range")
    ap.add_argument("--arm-auto-merge", type=int, default=None, metavar="PR", help="print the gh auto-merge command for PR")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    try:
        base = resolve(root, args.base)
        head = resolve(root, args.head)
        pr_body = None
        if args.pr_body_file is not None:
            pr_body = args.pr_body_file.read_text(encoding="utf-8", errors="replace")
        results: list[tuple[str, str, bool]] = []
        results.append(("tree", *check_tree(root, args.allow_dirty)))
        results.append(("roles", *check_roles(root, base, head)))
        results.append(("ascii", *check_ascii(root, base, head, args.pr_title, pr_body)))
        ok, detail = run_hygiene(root, ["--base", base, "--head", head])
        results.append(("hygiene", "ok" if ok else f"findings: {detail}", ok))
        if args.pr_title is not None or pr_body is not None:
            with tempfile.TemporaryDirectory() as tmp:
                event = Path(tmp) / "event.json"
                event.write_text(
                    json.dumps(
                        {
                            "action": "opened",
                            "pull_request": {
                                "number": args.arm_auto_merge or 0,
                                "title": args.pr_title or "",
                                "body": pr_body or "",
                                "user": {"login": "builder", "type": "User"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                ok, detail = run_hygiene(root, ["--base", base, "--head", head, "--event", str(event)])
            results.append(("pr text", "ok" if ok else f"findings: {detail}", ok))
        if args.run_tests:
            results.append(("tests", *check_tests(root, base, head)))
    except (PreflightError, OSError) as exc:
        print(f"builder preflight: error: {exc}")
        return 2
    passed = all(ok for _n, _d, ok in results)
    lines = [f"builder preflight: {base[:12]}..{head[:12]}"]
    lines += [f"{'PASS' if ok else 'FAIL'} {name}: {detail}" for name, detail, ok in results]
    if args.arm_auto_merge is not None:
        lines.append(f"auto-merge: gh pr merge {args.arm_auto_merge} --auto")
    lines.append("result: pass" if passed else "result: fail")
    print("\n".join(lines[:MAX_LINES]))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

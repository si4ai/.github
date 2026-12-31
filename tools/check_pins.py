#!/usr/bin/env python3
"""Check that every si4ai/.github reference in a repo uses one full commit SHA.

Product repos pin the shared CI repo in two shapes:

    uses: si4ai/.github/.github/workflows/pack.yml@<sha>
    - uses: actions/checkout@...
      with:
        repository: si4ai/.github
        ref: <sha>

and optionally keep the pin once in .github/si4ai-pin. This check reads the
caller's tree (default: the current directory) and fails when:

  - any reference is not a full 40-character lowercase hex commit SHA
    (a branch such as @main, a tag, or a short SHA floats or is ambiguous);
  - two references name different SHAs (a stale pin left behind by a bump);
  - .github/si4ai-pin exists and disagrees with the workflow references.

One central check replaces the per-repo unit tests that hardcode the pin
constant, so a pin bump no longer edits test files (which made CI treat the
bump as a code change).

Precision and recall: this is a CI blocker, so it is precision-biased. It
only judges lines that are a uses: or ref: value, or the pin file; prose in
comments is ignored. A repo with no si4ai/.github reference passes.

    python3 .si4ai-github/tools/check_pins.py [--root DIR]

Exit 0 when consistent, 1 on any finding, 2 on a usage error.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

WORKFLOW_DIR = ".github/workflows"
PIN_FILE = ".github/si4ai-pin"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?si4ai/\.github(?:/[^@\s'\"]+)?@([^\s'\"#]+)")
REPO_RE = re.compile(r"^\s*repository:\s*['\"]?si4ai/\.github['\"]?\s*(?:#.*)?$")
REF_RE = re.compile(r"^(\s*)ref:\s*['\"]?([^\s'\"#]+)")
KEY_RE = re.compile(r"^(\s*)(?:-\s*)?[A-Za-z_][\w-]*:")


def _workflow_files(root: Path) -> list[Path]:
    base = root / WORKFLOW_DIR
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir() if p.is_file() and p.suffix in (".yml", ".yaml"))


def collect_refs(root: Path) -> list[tuple[str, int, str]]:
    """(file, line, ref) for every si4ai/.github reference in the workflows."""
    found: list[tuple[str, int, str]] = []
    for path in _workflow_files(root):
        rel = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for i, line in enumerate(lines):
            m = USES_RE.match(line)
            if m:
                found.append((rel, i + 1, m.group(1)))
                continue
            if not REPO_RE.match(line):
                continue
            # The checkout's ref: is a sibling key inside the same with: block.
            indent = len(line) - len(line.lstrip())
            ref = None
            for j in range(i + 1, len(lines)):
                nxt = lines[j]
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                k = KEY_RE.match(nxt)
                if k and len(k.group(1)) < indent:
                    break
                r = REF_RE.match(nxt)
                if r and len(r.group(1)) == indent:
                    ref = (j + 1, r.group(2))
                    break
            if ref is None:
                found.append((rel, i + 1, "(no ref: checks out the default branch)"))
            else:
                found.append((rel, ref[0], ref[1]))
    pin = root / PIN_FILE
    if pin.is_file():
        found.append((PIN_FILE, 1, pin.read_text(encoding="utf-8", errors="replace").strip()))
    return found


def check(root: Path) -> tuple[list[str], str]:
    """(problems, the single pin when consistent)."""
    refs = collect_refs(root)
    problems: list[str] = []
    for rel, line, ref in refs:
        if not SHA_RE.match(ref):
            problems.append(f"{rel}:{line}: si4ai/.github reference {ref!r} is not a full 40-character commit SHA")
    shas = sorted({ref for _, _, ref in refs if SHA_RE.match(ref)})
    if len(shas) > 1:
        where = "; ".join(f"{rel}:{line}@{ref[:12]}" for rel, line, ref in refs if SHA_RE.match(ref))
        problems.append("si4ai/.github pins disagree (" + ", ".join(s[:12] for s in shas) + "): " + where)
    return problems, (shas[0] if len(shas) == 1 and not problems else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="check si4ai/.github pin consistency")
    parser.add_argument("--root", default=".", help="caller repository root (default: .)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"check_pins: root {args.root!r} is not a directory", file=sys.stderr)
        return 2
    problems, pin = check(root)
    for p in problems:
        print("::error::" + p)
    if problems:
        print(f"check_pins: RED ({len(problems)} finding(s))")
        return 1
    refs = collect_refs(root)
    print(f"check_pins: GREEN ({len(refs)} reference(s){', pin ' + pin[:12] if pin else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

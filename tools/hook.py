#!/usr/bin/env python3
"""Run a git hook with the shared scanner: tools/hook.py HOOK [ARGS...] --root REPO.

The caller's .githooks shim (templates/githooks/hook) fetches this repo at
the caller's pin and runs this file. Which scanner a repo uses is its own
choice, one line in its ci/hygiene.toml:

    hook_scanner = "hygiene"   # default: check_hygiene.py --staged --strict
    hook_scanner = "pack"      # precommit_hygiene.py staged / msg (check_pack rules)

pre-commit scans the staged files. commit-msg scans the message with the
"pack" scanner and does nothing with "hygiene", which has no message mode
(the PR text and every pushed commit message are checked in CI). A scan
that cannot run exits nonzero: a hook never passes by failing to look.
"""
from __future__ import annotations

import os
import sys
import sys as _sys
from pathlib import Path as _Path
_tools_dir = str(_Path(__file__).resolve().parent)
if _tools_dir not in _sys.path:
    _sys.path.insert(0, _tools_dir)
import _toml_compat as tomllib  # noqa: E402
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

SCANNERS = ("hygiene", "pack")


def scanner_for(root: Path) -> str:
    path = root / "ci" / "hygiene.toml"
    if not path.is_file():
        return "hygiene"
    name = tomllib.loads(path.read_text(encoding="utf-8")).get("hook_scanner", "hygiene")
    if name not in SCANNERS:
        raise ValueError(f"hook_scanner must be one of {', '.join(SCANNERS)}, not {name!r}")
    return name


def main(argv: list[str]) -> int:
    args = list(argv)
    if "--root" not in args or len(args) < 3:
        print("usage: hook.py HOOK [ARGS...] --root REPO", file=sys.stderr)
        return 2
    i = args.index("--root")
    if i + 1 >= len(args):
        print("usage: hook.py HOOK [ARGS...] --root REPO", file=sys.stderr)
        return 2
    root = Path(args[i + 1]).resolve()
    del args[i:i + 2]
    hook, rest = args[0], args[1:]
    os.environ["SI4AI_CHECK_ROOT"] = str(root)
    try:
        scanner = scanner_for(root)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"hook: bad ci/hygiene.toml: {exc}", file=sys.stderr)
        return 1
    if hook == "pre-commit":
        if scanner == "pack":
            import precommit_hygiene
            return precommit_hygiene.main(["staged"])
        import check_hygiene
        return check_hygiene.main(["--root", str(root), "--staged", "--strict"])
    if hook == "commit-msg":
        if scanner != "pack":
            return 0
        if not rest:
            print("hook: commit-msg needs the message file", file=sys.stderr)
            return 2
        import precommit_hygiene
        return precommit_hygiene.main(["msg", rest[0]])
    print(f"hook: no scan for {hook!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

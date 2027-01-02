"""Shared protocol conformance decision for ci-core.yml.

ci-core.yml runs one `protocol_conformance` job in every caller repo. The job
calls this script twice:

    python3 .si4ai-github/tools/protocol_conform.py decide
    python3 .si4ai-github/tools/protocol_conform.py run

decide reads the caller checkout (current directory) and writes to
GITHUB_OUTPUT (and stdout):

    present=true|false   conformance.toml exists at the repo root
    run=true|false       rco conform should run for this event
    spin=true|false      a non-legacy protocol uses the spin backend
    tier=pr|release      pr: --base, changed protocols only; release: every protocol
    base=<sha>           comparison commit, empty when none is usable
    reason=<text>

A repo without conformance.toml is skipped (exit 0), so repos that have not
added a manifest yet stay green. With a manifest, the check runs on every
protocol (--tier release) for a release fold into main, a merge queue or push
on main, a v* tag, workflow_dispatch and schedule. On any other event it runs
only when a relevant file changed since the event base (--tier pr --base):
the manifest, a file or directory it declares (model and its #include files,
code, tests, concurrency and fault tests, traces, path-like state stores,
transition anchors), or any file that is not documentation. Import-graph
dependencies of declared code are not listed in the manifest, so every
non-doc change counts as relevant; only documentation-only changes skip.
No usable base runs the check (fail closed). An unreadable manifest runs the
check too, and rco conform then reports the manifest error.

run executes `rco conform` for the decision in the environment
(CONFORM_TIER, CONFORM_BASE) and returns its exit code.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

MANIFEST = "conformance.toml"
DOC_SUFFIXES = (".md", ".markdown", ".rst", ".txt")
INCLUDE = re.compile(r'#include\s+"([^"\n]+)"')
PATH_KEYS = ("code", "tests", "concurrency_tests", "fault_tests", "traces")
ZERO = "0" * 40


_ROOT = Path(".")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(_ROOT), *args], capture_output=True, text=True, check=False)


def _have(sha: str) -> bool:
    if not sha or sha == ZERO:
        return False
    return _git("cat-file", "-e", sha + "^{commit}").returncode == 0


def _ref(ref: str) -> str:
    ref = (ref or "").strip()
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def event_base(env: dict[str, str]) -> tuple[str, str]:
    """(base, head) commits for this event; base is '' when none is usable."""
    event = env.get("EVENT_NAME", "")
    if event == "pull_request":
        base, head = env.get("PR_BASE", ""), env.get("PR_HEAD", "")
        if _have(base) and _have(head):
            mb = _git("merge-base", base, head)
            return (mb.stdout.strip() if mb.returncode == 0 else ""), head
        return "", head
    if event == "merge_group":
        base, head = env.get("MQ_BASE", ""), env.get("MQ_HEAD", "")
    elif event == "push":
        base, head = env.get("PUSH_BEFORE", ""), env.get("PUSH_AFTER", "") or "HEAD"
    else:
        return "", "HEAD"
    if _have(base) and _have(head):
        return base, head
    return "", head


def full_event(env: dict[str, str]) -> bool:
    """Release fold, main merge queue or push, v* tag, dispatch, schedule."""
    event = env.get("EVENT_NAME", "")
    if event in ("workflow_dispatch", "schedule"):
        return True
    if event == "pull_request":
        return (
            _ref(env.get("PR_BASE_REF", "")) == "main"
            and _ref(env.get("PR_HEAD_REF", "")).startswith("release/")
        )
    if event == "merge_group":
        base = _ref(env.get("MQ_BASE_REF", ""))
        if not base:
            ref = _ref(env.get("GITHUB_REF", ""))
            if ref.startswith("gh-readonly-queue/") and "/pr-" in ref:
                base = ref[len("gh-readonly-queue/"):].rsplit("/pr-", 1)[0]
        return base == "main"
    if event == "push":
        ref = (env.get("GITHUB_REF", "") or "").strip()
        return ref == "refs/heads/main" or ref.startswith("refs/tags/v")
    return False


def _model_includes(root: Path, model: str) -> set[str]:
    out: set[str] = set()
    todo = [root / model]
    seen: set[Path] = set()
    while todo:
        path = todo.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for inc in INCLUDE.findall(text):
            target = (path.parent / inc).resolve()
            try:
                rel = target.relative_to(root.resolve()).as_posix()
            except ValueError:
                continue
            out.add(rel)
            todo.append(target)
    return out


def manifest_files(root: Path, data: dict) -> tuple[set[str], bool]:
    """(declared repo paths, any non-legacy spin protocol)."""
    files: set[str] = {MANIFEST}
    spin = False
    protocols = data.get("protocol") or {}
    if not isinstance(protocols, dict):
        return files, spin
    for body in protocols.values():
        if not isinstance(body, dict):
            continue
        if body.get("backend") == "spin" and body.get("mode", "shadow") != "legacy":
            spin = True
        model = body.get("model")
        if isinstance(model, str) and model:
            files.add(model)
            files |= _model_includes(root, model)
        for key in PATH_KEYS:
            for item in body.get(key) or []:
                if isinstance(item, str) and item:
                    files.add(item)
        for item in body.get("state_stores") or []:
            if isinstance(item, str) and ("/" in item or "." in item):
                files.add(item)
        for tr in body.get("transitions") or []:
            if isinstance(tr, dict):
                for anchor in tr.get("anchors") or []:
                    if isinstance(anchor, str) and anchor:
                        files.add(anchor.split("::", 1)[0])
    return files, spin


def _declared_hit(changed: str, declared: set[str]) -> bool:
    return any(changed == d or changed.startswith(d.rstrip("/") + "/") for d in declared)


def _is_doc(path: str) -> bool:
    return path.startswith("docs/") or path.lower().endswith(DOC_SUFFIXES)


def decide(root: Path, env: dict[str, str]) -> dict[str, str]:
    global _ROOT
    _ROOT = root
    out = {"present": "false", "run": "false", "spin": "false", "tier": "pr", "base": "", "reason": ""}
    manifest = root / MANIFEST
    if not manifest.is_file():
        out["reason"] = f"no {MANIFEST}; protocol conformance skipped"
        return out
    out["present"] = "true"
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        declared, spin = manifest_files(root, data)
        readable = True
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        declared, spin, readable = {MANIFEST}, True, False
    out["spin"] = "true" if spin else "false"
    base, head = event_base(env)
    out["base"] = base
    if full_event(env):
        out.update(run="true", tier="release", reason="fold, main, tag, dispatch or schedule: every protocol")
        return out
    if not readable:
        out.update(run="true", reason=f"{MANIFEST} is unreadable; rco conform reports the error")
        return out
    if not base:
        out.update(run="true", reason="no usable base: running the protocol check")
        return out
    diff = _git("diff", "--name-only", "--no-renames", base, head)
    if diff.returncode != 0:
        out.update(run="true", reason="git diff failed: running the protocol check")
        return out
    changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    hits = [p for p in changed if _declared_hit(p, declared) or not _is_doc(p)]
    if hits:
        out.update(run="true", reason=f"relevant change: {hits[0]}")
    else:
        out["reason"] = "only documentation changed outside the manifest; protocol check skipped"
    return out


def run(env: dict[str, str]) -> int:
    tier = env.get("CONFORM_TIER") or "pr"
    base = env.get("CONFORM_BASE") or ""
    exe = shutil.which("rco") or "rco"
    cmd = [exe, "conform", "--tier", tier, "--log", env.get("CONFORM_LOG") or "conform.log"]
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        cmd = [os.environ.get("COMSPEC") or "cmd.exe", "/c", *cmd]
    if base:
        cmd += ["--base", base]
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=False).returncode


def _write(out: dict[str, str]) -> None:
    lines = [f"{k}={v}" for k, v in out.items()]
    print("\n".join(lines))
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def main(argv: list[str]) -> int:
    if argv == ["decide"]:
        _write(decide(Path.cwd(), dict(os.environ)))
        return 0
    if argv == ["run"]:
        return run(dict(os.environ))
    print("usage: protocol_conform.py decide|run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

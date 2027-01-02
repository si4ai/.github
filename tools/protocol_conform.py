"""Shared protocol conformance decision for ci-core.yml.

ci-core.yml runs one `protocol_conformance` job in every caller repo. The job
calls this script twice:

    python3 .si4ai-github/tools/protocol_conform.py decide
    python3 .si4ai-github/tools/protocol_conform.py run

decide reads the caller checkout (current directory) and writes to
GITHUB_OUTPUT (and stdout):

    present=true|false   conformance.toml exists at the repo root
    run=true|false       rco conform should run for this event
    spin=true|false      a non-legacy spin protocol needs model checking
    tier=pr|release      pr: --base, changed protocols only; release: every protocol
    base=<sha>           comparison commit, empty when none is usable
    reason=<text>

A repo without conformance.toml is skipped (exit 0), so repos that have not
added a manifest yet stay green. With a manifest, the check runs on every
protocol (--tier release) for a release fold into main, a merge queue or push
on main, a v* tag, workflow_dispatch and schedule. On any other event (including ordinary PRs into release/*), it runs only when
a .pml model, a declared model, one of its #include files, or conformance.toml
changed since the event base (--tier pr --base). Otherwise it skips completely.
SPIN runs on those same model changes when a non-legacy protocol uses the spin
backend. workflow_dispatch, schedule and events without a usable base or diff
run the check and SPIN (fail closed). An unreadable manifest runs the check
too, and rco conform then reports the manifest error.

run executes `rco conform` for the decision in the environment
(CONFORM_TIER, CONFORM_BASE, CONFORM_SPIN) and returns its exit code.
CONFORM_SPIN=false runs the installed rco CLI with only SPIN model checking
disabled; anchors, drift, traces and contracts are still checked. An unset
CONFORM_SPIN preserves the normal rco command.
"""
from __future__ import annotations

import os
import posixpath
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

MANIFEST = "conformance.toml"
INCLUDE = re.compile(r'#include\s+"([^"\n]+)"')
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


def _protocols(data: dict) -> list[dict]:
    protocols = data.get("protocol") or {}
    if not isinstance(protocols, dict):
        return []
    return [
        body for body in protocols.values()
        if isinstance(body, dict) and body.get("mode", "shadow") != "legacy"
    ]


def _has_spin(data: dict) -> bool:
    return any(body.get("backend") == "spin" for body in _protocols(data))


def model_changed(root: Path, data: dict, changed: list[str]) -> str:
    """The first changed model, model include or manifest, or ''."""
    models = {MANIFEST}
    models.update(path for path in changed if path.endswith(".pml"))
    for body in _protocols(data):
        model = body.get("model")
        if isinstance(model, str) and model:
            models.add(posixpath.normpath(model))
    # An undeclared .pml model may have includes of its own.
    for model in sorted(models - {MANIFEST}):
        models |= _model_includes(root, model)
    return next((path for path in changed if path in models), "")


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
        spin = _has_spin(data)
        readable = True
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        data, spin, readable = {}, True, False
    base, head = event_base(env)
    out["base"] = base
    full = full_event(env)
    if full:
        out.update(run="true", tier="release", reason="fold, main, tag, dispatch or schedule: every protocol")
    if not readable or not base:
        reason = (f"{MANIFEST} is unreadable; rco conform reports the error" if not readable
                  else "no usable base: running the protocol check")
        out.update(run="true", spin="true" if spin else "false", reason=out["reason"] if full and readable else reason)
        return out
    if full and env.get("EVENT_NAME") in ("workflow_dispatch", "schedule"):
        out["spin"] = "true" if spin else "false"
        return out
    diff = _git("diff", "--name-only", "-z", "--no-renames", base, head)
    if diff.returncode != 0:
        out.update(run="true", spin="true" if spin else "false", reason="git diff failed: running the protocol check")
        return out
    changed = [p for p in diff.stdout.split("\0") if p]
    trigger = model_changed(root, data, changed)
    if trigger:
        out.update(run="true", spin="true" if spin else "false")
        change = f"model change: {trigger}"
    elif full:
        change = "models unchanged; SPIN skipped"
    else:
        out["reason"] = "no model, include or manifest change; protocol check deferred to the fold into main"
        return out
    out["reason"] = f'{out["reason"]}; {change}' if full else change
    return out


def _rco_python(exe: str) -> str:
    """Python interpreter of the installed rco launcher."""
    try:
        with open(exe, "rb") as fh:
            first = fh.readline().decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return sys.executable
    if first.startswith("#!"):
        parts = first[2:].strip().split()
        if len(parts) == 1 and "python" in Path(parts[0]).name and Path(parts[0]).is_file():
            return parts[0]
    return sys.executable


def _run_without_spin(args: list[str]) -> int:
    """Call the rco >= 0.5.0 CLI, omitting only the SPIN backend's model checks."""
    from rco.cli import main as rco_main
    from rco.conform import run as conform_run
    from rco.conform.adapters import BackendCapability
    from rco.conform.results import CheckResult, Status
    from rco.conform.spin import SpinAdapter

    original_check = conform_run._check_protocol
    original_run = SpinAdapter.run_checks
    original_capabilities = SpinAdapter.capabilities
    omitted = False

    def omit(self, spec, model):
        nonlocal omitted
        omitted = True
        # rco requires a nonempty result list; the count is corrected below.
        return [CheckResult(spec.name, "spin", Status.PASS, "pass", "SPIN skipped")]

    def capabilities(self):
        return BackendCapability("spin", "skipped", self.flags(), None, False, False)

    def check_protocol(decl, repo, backends, summary, notes):
        nonlocal omitted
        omitted = False
        passed = summary.passed
        try:
            return original_check(decl, repo, backends, summary, notes)
        finally:
            if omitted:
                summary.passed = passed
                notes.append(f"{decl.name}: SPIN model check skipped; model inputs unchanged")

    SpinAdapter.run_checks = omit
    SpinAdapter.capabilities = capabilities
    conform_run._check_protocol = check_protocol
    try:
        return int(rco_main(["conform", *args]))
    finally:
        conform_run._check_protocol = original_check
        SpinAdapter.run_checks = original_run
        SpinAdapter.capabilities = original_capabilities


def run(env: dict[str, str]) -> int:
    tier = env.get("CONFORM_TIER") or "pr"
    base = env.get("CONFORM_BASE") or ""
    exe = shutil.which("rco") or "rco"
    skip_spin = False
    if env.get("CONFORM_SPIN") == "false":
        try:
            data = tomllib.loads(Path(MANIFEST).read_text(encoding="utf-8"))
            skip_spin = bool(_has_spin(data))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            pass  # the normal rco command reports the manifest error
    args = ["--tier", tier, "--log", env.get("CONFORM_LOG") or "conform.log"]
    if base:
        args += ["--base", base]
    if skip_spin:
        cmd = [_rco_python(exe), str(Path(__file__).resolve()), "_run-without-spin", *args]
        print("+ rco conform", " ".join(args), "(SPIN model checks skipped)", flush=True)
        return subprocess.run(cmd, check=False).returncode
    cmd = [exe, "conform", *args]
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        cmd = [os.environ.get("COMSPEC") or "cmd.exe", "/c", *cmd]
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
    if argv and argv[0] == "_run-without-spin":
        return _run_without_spin(argv[1:])
    print("usage: protocol_conform.py decide|run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

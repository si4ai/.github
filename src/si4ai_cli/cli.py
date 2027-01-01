"""si4ai: thin dispatcher for shared si4ai/.github tools (ship, validate, ci).

Mints GH_TOKEN when unset, wraps under tw unless already inside tw, and writes
one public-safe receipt line (tool, version, head_sha) to stderr.
"""
from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .telemetry import recorded

VERSION = "0.1.0"
TOOLS = Path(__file__).resolve().parents[2] / "tools"
SCRIPTS = {("ship",): "release_ship.py", ("changelog",): "changelog_generate.py", ("validate", "preflight"): "validator_preflight.py", ("validate", "post"): "validator_post.py"}
ROLE_RE = re.compile(r"^si4ai-([a-z0-9][a-z0-9-]*)\[bot\]$")
USAGE = """usage: si4ai ship|changelog|validate preflight|post [args...]
       si4ai ci triage|check-drift|canary|wait|bump-pin [options...]
       si4ai pr status [<pr>] [options...]

Helpers (Markdown by default; --format json for scripts):
  si4ai ci wait <pr|run>   wait for CI silently, then summarize (+triage)
  si4ai pr status [<pr>]   one compact PR summary
  si4ai ci bump-pin <sha>  bump the si4ai/.github pin across workflow files
  si4ai changelog          generate/verify CHANGELOG.md with security provenance
"""

class CliError(Exception):
    """A loud, actionable failure before the wrapped tool runs."""


def find_tools() -> Path:
    if not (TOOLS / "workflow_common.py").is_file():
        raise CliError(
            f"si4ai: shared tools/ not found next to {TOOLS.parent.name}/; install editably "
            "from a si4ai/.github checkout: python -m pip install -e <checkout>"
        )
    return TOOLS


def helper_path(env: dict[str, str]) -> Path:
    named = env.get("GH_APP_TOKEN_SCRIPT", "").strip()
    if named:
        return Path(named)
    base = env.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if base else Path.home() / ".config"
    return root / "mill-git" / "gh-app-token.sh"


def detect_role(env: dict[str, str]) -> str:
    role = env.get("SI4AI_GH_APP_ROLE", "").strip()
    if role:
        return role
    proc = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True, check=False)
    match = ROLE_RE.match(proc.stdout.strip())
    if match:
        return match.group(1)
    raise CliError(
        "si4ai: GH_TOKEN is not set and the desk role is unknown, so no token can be minted. "
        "Set GH_TOKEN, or set SI4AI_GH_APP_ROLE to this desk's role, or set git config user.name "
        "to the desk bot identity (si4ai-<role>[bot])."
    )


def mint_token(env: dict[str, str]) -> None:
    """Set GH_TOKEN in env when neither GH_TOKEN nor GITHUB_TOKEN is set."""
    if env.get("GH_TOKEN") or env.get("GITHUB_TOKEN"):
        if not env.get("GH_TOKEN"):
            env["GH_TOKEN"] = env["GITHUB_TOKEN"]
        return
    script = helper_path(env)
    fix = "Set GH_TOKEN, or point GH_APP_TOKEN_SCRIPT at the desk token helper."
    if not script.is_file():
        raise CliError(f"si4ai: GH_TOKEN is not set and no desk token helper was found. {fix}")
    role = detect_role(env)
    shell_script = script.suffix.lower() in (".sh", ".bash")
    direct = os.name != "nt" and os.access(script, os.X_OK) and not shell_script
    argv = [str(script), role] if direct else ["bash", str(script), role]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, env=env)
    except OSError as exc:
        raise CliError(f"si4ai: could not run the desk token helper ({exc.strerror}). {fix}") from exc
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise CliError(
            f"si4ai: the desk token helper did not return a token for role {role} "
            f"(exit {proc.returncode}). {fix}"
        )
    env["GH_TOKEN"] = token
    env.setdefault("GITHUB_TOKEN", token)


def git_head(cwd: Path | None) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, check=False
    )
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def head_sha() -> str:
    """HEAD of the git checkout in the working directory, else of the si4ai/.github checkout."""
    return git_head(None) or git_head(TOOLS.parent) or "none"


def receipt(tool: str) -> None:
    print(f"tool={tool} version={VERSION} head_sha={head_sha()}", file=sys.stderr, flush=True)


def under_tw(env: dict[str, str]) -> bool:
    return bool(env.get("MILL_TW_WATCH", "").strip())


def command_for(script: Path, args: list[str], env: dict[str, str], help_only: bool) -> list[str]:
    cmd = [sys.executable, str(script), *args]
    if help_only or under_tw(env):
        return cmd
    tw = shutil.which("tw", path=env.get("PATH"))
    if not tw:
        raise CliError(
            "si4ai: tw is not on PATH, and the tw output cap must stay on. Install the mill "
            "client so tw is on PATH, or run this command under tw (then MILL_TW_WATCH is set)."
        )
    return [tw, "--", *cmd]


def resolve(argv: list[str]) -> tuple[str, Path, list[str]] | int:
    if argv and argv[0] in ("ship", "changelog"):
        return argv[0], find_tools() / SCRIPTS[(argv[0],)], argv[1:]
    if argv and argv[0] == "ci":
        ci_map = {"triage": "ci_triage.py", "check-drift": "check_drift.py", "canary": "ci_canary.py", "wait": "gh_helper.py", "bump-pin": "gh_helper.py"}
        rest = argv[1:]
        if not rest or rest[0] in ("-h", "--help"):
            print(USAGE + "ci steps: triage, check-drift, canary, wait, bump-pin (--help each; all support --json or --format json)")
            receipt("ci")
            return 0
        if rest[0] not in ci_map:
            near = difflib.get_close_matches(rest[0], list(ci_map), n=1)
            hint = f" Did you mean '{near[0]}'?" if near else ""
            raise CliError(f"si4ai ci: expected {', '.join(ci_map)}, got {rest[0]}.{hint}")
        keep = rest[0] in ("triage", "wait", "bump-pin")  # these scripts dispatch on their step name
        return "ci", find_tools() / ci_map[rest[0]], (rest if keep else rest[1:])
    if argv and argv[0] == "pr":
        rest = argv[1:]
        if rest and rest[0] not in ("status", "-h", "--help"):
            raise CliError(f"si4ai pr: expected status, got {rest[0]}. Try: si4ai pr status --help")
        return "pr", find_tools() / "gh_helper.py", (["status", *rest[1:]] if rest[:1] == ["status"] else ["status", "--help"])
    if argv and argv[0] == "validate":
        rest = argv[1:]
        if rest and rest[0] in ("preflight", "post"):
            return "validate", find_tools() / SCRIPTS[("validate", rest[0])], rest[1:]
        if rest and rest[0] in ("-h", "--help"):
            print(USAGE + "\nvalidate steps:\n  preflight  tools/validator_preflight.py\n"
                  "  post       tools/validator_post.py")
            receipt("validate")
            return 0
        got = rest[0] if rest else "(none)"
        raise CliError(f"si4ai validate: expected preflight or post, got {got}.\n{USAGE}")
    got = argv[0] if argv else "(none)"
    raise CliError(f"si4ai: unknown or missing verb {got}; v1 has ship, validate, ci, pr and changelog.\n{USAGE}")


@recorded(VERSION)
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE, file=sys.stdout if args else sys.stderr)
        return 0 if args else 2
    tool = args[0] if args[0] in ("ship", "validate", "ci", "pr", "changelog") else ""
    try:
        resolved = resolve(args)
        if isinstance(resolved, int):
            return resolved
        tool, script, rest = resolved
        if not script.is_file():
            raise CliError(f"si4ai: {script.name} is missing from the shared tools/. Reinstall editably.")
        help_only = any(a in ("-h", "--help") for a in rest)
        env = dict(os.environ)
        if not help_only and (tool != "changelog" or "--fetch-prs" in rest):
            mint_token(env)
        cmd = command_for(script, rest, env, help_only)
        code = subprocess.run(cmd, env=env, check=False).returncode
    except CliError as exc:
        print(str(exc), file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        code = 130
    if tool:
        receipt(tool)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

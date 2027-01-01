#!/usr/bin/env python3
"""release_pass_gate: no PyPI publish without a Validator Pass at this code.

  python3 tools/release_pass_gate.py      (in GitHub Actions, in the caller's checkout)

A Validator Pass belongs to one commit: a `validator` status in state success,
created by si4ai-validator[bot] (login and type "Bot", the Validator App
5431726), the newest verdict on that sha. Only the App can post it, so the gate
keys off that and nothing a person or a script can write.

The gate passes the tag sha when a Pass covers it. It walks the candidates
nearest first: the tag sha itself, then its ancestors (git rev-list
--topo-order, at most MAX_CANDIDATES). For each commit with a Pass it lists
`git diff --raw passed..tag` and accepts the Pass only when every changed file
is one of these two and nothing else:

  (a) a changelog file at the repo root: CHANGELOG*.md, or any file under
      changelog.d/
  (b) a file whose every changed line differs from its old line only by the old
      release version replacing the old one: same number of lines, line by line,
      no line added or removed (0.8.21 to 0.8.22, 0.8.23rc1 to 0.8.23). That
      covers the pyproject version line, a __version__ line and a doc version
      pin. A doc wording change, a new line, a renamed or added or deleted
      file, a mode change, a symlink or a submodule is not covered.

Any change to behavior, or to how agents use the software (code, config, tests,
skills, docs), needs a fresh Pass at the new sha.

The old and new versions come from the version source at the passed sha and at
the tag sha: the literal [project] version of pyproject.toml, else the module
that [tool.setuptools.dynamic] version attr names (rco.__version__ is
src/rco/__init__.py or rco/__init__.py). VERSION_FILES overrides the source
with space separated paths (pyproject.toml or a .py file that holds
__version__). When a version cannot be read at both commits, or the two are the
same, only changelog files carry.

Fail closed: a rate limit (with its reset time), any API or git error, an odd
tag name or no covering Pass exits 1, never 0. The log names the passed sha and
every changed path with the rule that allowed it or the reason it did not.

Reads GITHUB_REPOSITORY, GH_TOKEN (statuses read), TAG_SHA (default
GITHUB_SHA), TAG_NAME (default GITHUB_REF_NAME, optional), VERSION_FILES
(default auto), MAX_CANDIDATES (default 100), REPO_DIR (default .). Writes
passed, passed_sha, exact and changed to GITHUB_OUTPUT and a step summary.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import sys as _sys
from pathlib import Path as _Path
_tools_dir = str(_Path(__file__).resolve().parent)
if _tools_dir not in _sys.path:
    _sys.path.insert(0, _tools_dir)
import _toml_compat as tomllib  # noqa: E402
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reuse_pass import ApiError, http_fetch  # noqa: E402  # shared API helper, rate limit with reset time
from validator_carry import app_verdict  # noqa: E402  # newest verdict by the Validator App

SHA_RE = re.compile(r"[0-9a-f]{40}")
TAG_RE = re.compile(r"v[0-9]+(?:\.[0-9]+){2,3}(?:(?:a|b|rc)[0-9]+)?")
VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?")
CHANGELOG_RE = re.compile(r"CHANGELOG[^/]*\.md")
CHANGELOG_DIR = "changelog.d/"
DEFAULT_MAX_CANDIDATES = 100
LOG_REFUSED = 25  # paths named per refused candidate; the count is always exact
PYPROJECT = "pyproject.toml"
INIT_VERSION_RE = re.compile(r"""^__version__\s*=\s*(?:"([^"\n]*)"|'([^'\n]*)')\s*(?:#.*)?$""")
FILE_MODES = ("100644", "100755")  # a symlink (120000) or submodule (160000) never counts

Git = Callable[..., bytes]


class GateError(Exception):
    """The gate cannot decide; the job fails."""


def run_git(root: str, *args: str) -> bytes:
    try:
        done = subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        raise GateError("git %s failed: %s" % (args[0], detail.decode("utf-8", "replace").strip()[:200] or exc)) from exc
    return done.stdout


# ---- the diff --------------------------------------------------------------

def changed(git: Git, passed: str, tag: str) -> list[tuple[str, str, str, str]]:
    """(status, old mode, new mode, path) for every path that differs, no rename detection."""
    raw = git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", "%s..%s" % (passed, tag), "--")
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    out: list[tuple[str, str, str, str]] = []
    i = 0
    while i < len(parts):
        meta = parts[i].decode("ascii", "replace")
        m = re.fullmatch(r":(\d{6}) (\d{6}) [0-9a-f]{40} [0-9a-f]{40} ([A-Z])", meta)
        if not m or i + 1 >= len(parts):
            raise GateError("cannot read the diff entry %r" % meta[:60])
        out.append((m.group(3), m.group(1), m.group(2), parts[i + 1].decode("utf-8", "backslashreplace")))
        i += 2
    return out


def is_changelog(path: str) -> bool:
    return bool(CHANGELOG_RE.fullmatch(path)) or (path.startswith(CHANGELOG_DIR) and ".." not in path.split("/"))


def swap_version(line: str, old_version: str, new_version: str) -> str:
    """line with each whole-word old version replaced; a leading v (v0.8.22) counts as part of the word."""
    out, pos = [], 0
    for m in re.finditer(re.escape(old_version), line):
        a, b = m.start(), m.end()
        prev, nxt = line[a - 1] if a else "", line[b] if b < len(line) else ""
        if prev == "v" and (a < 2 or not line[a - 2].isalnum()):
            prev = ""
        after_dot_digit = nxt == "." and b + 1 < len(line) and line[b + 1].isdigit()
        if (prev and (prev.isalnum() or prev == ".")) or (nxt and nxt.isalnum()) or after_dot_digit:
            continue
        out.append(line[pos:a] + new_version)
        pos = b
    return "".join(out) + line[pos:]


def version_swap_only(old: str, new: str, old_version: str, new_version: str) -> str:
    """'' when new is old with the old version replaced by the new one on some lines, else the reason."""
    a, b = old.split("\n"), new.split("\n")
    if len(a) != len(b):
        return "a line was added or removed"
    for n, (x, y) in enumerate(zip(a, b), 1):
        if x != y and swap_version(x, old_version, new_version) != y:
            return "line %d changes more than the version" % n
    return ""


def classify(entry: tuple[str, str, str, str], versions: tuple[str, str] | None, git: Git, passed: str, tag: str) -> tuple[bool, str]:
    """(allowed, rule or reason) for one changed path."""
    status, old_mode, new_mode, path = entry
    if status == "T" or {old_mode, new_mode} - set(FILE_MODES) - {"000000"}:
        return False, "symlink, submodule or mode change"
    if is_changelog(path):
        return True, "changelog"
    if status != "M" or old_mode != new_mode:
        return False, "file added or removed: needs a fresh Pass"
    if versions is None:
        return False, "no version swap to check (version unreadable or unchanged): needs a fresh Pass"
    try:
        old = git("show", "%s:%s" % (passed, path)).decode("utf-8")
        new = git("show", "%s:%s" % (tag, path)).decode("utf-8")
    except (GateError, UnicodeDecodeError):
        return False, "not readable as text at both commits"
    why = version_swap_only(old, new, versions[0], versions[1])
    return (False, why + ": needs a fresh Pass") if why else (True, "version swap only (%s to %s)" % versions)


def covers(git: Git, passed: str, tag: str, version_files: tuple[str, ...]) -> tuple[bool, list[tuple[str, bool, str]]]:
    """True when a pass at `passed` covers `tag`, with the verdict per changed path."""
    if passed == tag:
        return True, []
    versions = read_versions(git, passed, tag, version_files)
    rows = []
    for entry in changed(git, passed, tag):
        ok, why = classify(entry, versions, git, passed, tag)
        rows.append((entry[3], ok, why))
    return all(ok for _, ok, _ in rows), rows


# ---- the version source ----------------------------------------------------

def read_version(git: Git, sha: str, path: str) -> str | None:
    try:
        text = git("show", "%s:%s" % (sha, path)).decode("utf-8")
    except (GateError, UnicodeDecodeError):
        return None
    if path == PYPROJECT:
        try:
            value = (tomllib.loads(text).get("project") or {}).get("version")
        except tomllib.TOMLDecodeError:
            return None
        return value if isinstance(value, str) and VERSION_RE.fullmatch(value) else None
    found = [m for m in (INIT_VERSION_RE.match(line.rstrip("\r")) for line in text.split("\n")) if m]
    if len(found) != 1:
        return None
    value = found[0].group(1) or found[0].group(2) or ""
    return value if VERSION_RE.fullmatch(value) else None


def read_versions(git: Git, passed: str, tag: str, version_files: tuple[str, ...]) -> tuple[str, str] | None:
    """(old, new) release version from the first version file readable at both commits, None when same or unreadable."""
    for path in version_files:
        old, new = read_version(git, passed, path), read_version(git, tag, path)
        if old and new:
            return None if old == new else (old, new)
    return None


def detect_version_files(git: Git, tag: str) -> tuple[str, ...]:
    """pyproject.toml for a literal [project] version, else the module of the dynamic attr."""
    try:
        data = tomllib.loads(git("show", "%s:%s" % (tag, PYPROJECT)).decode("utf-8"))
    except (GateError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()
    if isinstance((data.get("project") or {}).get("version"), str):
        return (PYPROJECT,)
    attr = (((data.get("tool") or {}).get("setuptools") or {}).get("dynamic") or {}).get("version")
    name = attr.get("attr") if isinstance(attr, dict) else None
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][\w.]*\.__version__", name):
        return ()
    module = name.rsplit(".", 1)[0].replace(".", "/")
    for cand in ("src/%s/__init__.py" % module, "%s/__init__.py" % module, "src/%s.py" % module, "%s.py" % module):
        try:
            git("cat-file", "-e", "%s:%s" % (tag, cand))
        except GateError:
            continue
        return (cand,)
    return ()


def parse_version_files(value: str, git: Git, tag: str) -> tuple[str, ...]:
    value = value.strip()
    if value in ("", "auto"):
        return detect_version_files(git, tag)
    if value == "none":
        return ()
    files = tuple(value.split())
    for f in files:
        if f != PYPROJECT and not (f.endswith(".py") and not f.startswith("/") and ".." not in f.split("/")):
            raise GateError("VERSION_FILES entry %r must be pyproject.toml or a repo relative .py file" % f)
    return files


# ---- the walk --------------------------------------------------------------

def candidates(git: Git, tag: str, limit: int) -> list[str]:
    out = git("rev-list", "--topo-order", "--max-count=%d" % (limit + 1), tag).decode("ascii", "replace").split()
    if not out or out[0] != tag:
        raise GateError("tag sha %s is not a commit of this checkout (fetch-depth 0 is needed)" % tag[:12])
    return out[: limit + 1]


def evaluate(git: Git, fetch: Callable[[str], object], repo: str, tag: str, tag_name: str,
             version_files: str, limit: int, out: Callable[[str], None] = print) -> tuple[str, list[str]]:
    """(passed sha, changed paths) when a Pass covers the tag; raises GateError when none does."""
    if not SHA_RE.fullmatch(tag):
        raise GateError("TAG_SHA must be a full 40 hex sha")
    if tag_name and not TAG_RE.fullmatch(tag_name):
        raise GateError("tag %s is not vX.Y.Z or a pre-release vX.Y.ZrcN (aN, bN)" % tag_name)
    kind = "pre-release (release branch)" if re.search(r"(?:a|b|rc)[0-9]+$", tag_name or "") else "release (main)"
    files = parse_version_files(version_files, git, tag)
    out("release_pass_gate: tag %s sha %s, %s" % (tag_name or "(none)", tag, kind))
    out("release_pass_gate: version source: %s" % (", ".join(files) or "none (changelog files carry only)"))
    seen = 0
    for sha in candidates(git, tag, limit):
        verdict = app_verdict(fetch, repo, sha)
        if not verdict:
            continue
        seen += 1
        if verdict.get("state") != "success":
            out("  skip %s: newest Validator verdict is %s" % (sha, verdict.get("state")))
            continue
        ok, rows = covers(git, sha, tag, files)
        if ok:
            exact = sha == tag
            out("release_pass_gate: OK: Validator Pass at %s covers %s (%s)" % (sha, tag, "same commit" if exact else "carried: changelog files and version swaps only"))
            for path, _, why in rows:
                out("  changed %s: %s" % (path, why))
            return sha, [p for p, _, _ in rows]
        out("  skip %s: Pass there, but the diff to the tag is not allowed:" % sha)
        refused = [(path, why) for path, allowed, why in rows if not allowed]
        for path, why in refused[:LOG_REFUSED]:
            out("    %s: %s" % (path, why))
        if len(refused) > LOG_REFUSED:
            out("    ... and %d more file(s) not allowed" % (len(refused) - LOG_REFUSED))
    raise GateError("no Validator Pass covers %s: looked at %d commit(s) back, %d with a Validator verdict; the release needs a fresh Pass at this sha" % (tag, limit, seen))


def main(env: dict[str, str] | None = None, fetch: Callable[[str], object] | None = None, git: Git | None = None) -> int:
    env = dict(os.environ) if env is None else env
    repo = env.get("GITHUB_REPOSITORY", "")
    tag = env.get("TAG_SHA") or env.get("GITHUB_SHA", "")
    name = env.get("TAG_NAME") or env.get("GITHUB_REF_NAME", "")
    if not (repo and tag and (env.get("GH_TOKEN") or fetch)):
        print("release_pass_gate: GITHUB_REPOSITORY, TAG_SHA and GH_TOKEN are required", file=sys.stderr)
        return 2
    root = env.get("REPO_DIR", ".")
    get_git = git or (lambda *a: run_git(root, *a))
    get = fetch or (lambda path: http_fetch(path, env["GH_TOKEN"]))
    lines: list[str] = []

    def out(line: str) -> None:
        lines.append(line)
        print(line)

    passed, files, error = "", [], ""
    try:
        limit = int(env.get("MAX_CANDIDATES") or DEFAULT_MAX_CANDIDATES)
        if not 1 <= limit <= 500:
            raise GateError("MAX_CANDIDATES must be 1 to 500")
        passed, files = evaluate(get_git, get, repo, tag, name, env.get("VERSION_FILES", "auto"), limit, out)
    except (GateError, ApiError, ValueError) as exc:
        error = str(exc)
        out("release_pass_gate: FAIL: %s" % error)
    path = env.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("passed=%s\npassed_sha=%s\nexact=%s\nchanged=%d\n" % (str(not error).lower(), passed, str(passed == tag and not error).lower(), len(files)))
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("### release_pass_gate\n\n```\n" + "\n".join(lines) + "\n```\n")
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())

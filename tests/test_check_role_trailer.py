"""tools/check_role_trailer.py reports commits that lack a known Role: trailer.

A fact report: it exits 0 even when it finds something. --strict fails on a
commit with no known role and passes when every commit names a configured
role. A git failure exits 2. Moved from repo-context-optimizer, with its
cases unchanged.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import check_role_trailer as crt  # noqa: E402

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "builder",
    "GIT_AUTHOR_EMAIL": "builder@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "builder",
    "GIT_COMMITTER_EMAIL": "builder@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged = os.environ.copy()
    merged.update(_GIT_ENV)
    merged.update(env or {})
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=merged, text=True)
    return proc.stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str, env: dict[str, str] | None = None) -> str:
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "--allow-empty", "-qm", message, env=env)
    return _git(repo, "rev-parse", "HEAD", env=env).strip()


def _main(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = crt.main(argv)
    return code, out.getvalue()


class RoleTrailer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _write(self.repo, "ci/hygiene.toml", 'roles = ["builder", "auditor"]\n')
        _write(self.repo, "README.md", "demo\n")
        self.base = _commit(self.repo, "base\n\nRole: builder\n")

    def args(self, *extra: str) -> list[str]:
        return ["--root", str(self.repo), "--base", self.base, "--head", "HEAD", *extra]

    def test_missing_role_is_a_finding_and_default_exit_is_zero(self) -> None:
        _write(self.repo, "docs/note.md", "hello\n")
        _commit(self.repo, "add notes\n")
        code, out = _main(self.args("--json"))
        self.assertEqual(code, 0)
        kinds = {item["kind"] for item in json.loads(out)["findings"]}
        self.assertIn("missing role trailer", kinds)
        self.assertEqual(crt.main(self.args("--strict")), 1)

    def test_known_role_is_clean_under_strict(self) -> None:
        _write(self.repo, "docs/note.md", "hello\n")
        _commit(self.repo, "add notes\n\nRole: auditor\n")
        self.assertEqual(crt.main(self.args("--strict")), 0)

    def test_unknown_role_and_role_flag(self) -> None:
        _write(self.repo, "docs/note.md", "hello\n")
        _commit(self.repo, "add notes\n\nRole: gardener\n")
        code, out = _main(self.args("--json", "--role", "builder", "--role", "auditor"))
        self.assertEqual(code, 0)
        kinds = {item["kind"] for item in json.loads(out)["findings"]}
        self.assertIn("no known role", kinds)
        self.assertIn("unknown role", kinds)
        self.assertEqual(crt.main(self.args("--strict", "--role", "gardener")), 0)

    def test_bot_author_may_omit_trailer(self) -> None:
        _write(self.repo, "docs/note.md", "hello\n")
        bot = {
            "GIT_AUTHOR_NAME": "dependabot[bot]",
            "GIT_AUTHOR_EMAIL": "49699333+dependabot[bot]@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "dependabot[bot]",
            "GIT_COMMITTER_EMAIL": "49699333+dependabot[bot]@users.noreply.github.com",
        }
        _commit(self.repo, "chore: bump example\n", env=bot)
        self.assertEqual(crt.main(self.args("--strict")), 0)

    def test_crash_on_missing_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(crt.main(["--root", empty, "--base", "HEAD"]), 2)


if __name__ == "__main__":
    unittest.main()

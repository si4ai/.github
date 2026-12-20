"""Unit tests for tools/builder_preflight.py.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SCRIPT = TOOLS / "builder_preflight.py"
sys.path.insert(0, str(TOOLS))

import builder_preflight as bp  # noqa: E402

ROLE = "Role: builder"
# Built at run time so this file holds no non-ASCII byte and no name token.
ACCENT = "caf" + chr(0xE9)
NAME = ("zor" + "vath").capitalize()


def git(root: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="si4ai-builder[bot]",
        GIT_AUTHOR_EMAIL="1+si4ai-builder[bot]@users.noreply.github.com",
        GIT_COMMITTER_NAME="si4ai-builder[bot]",
        GIT_COMMITTER_EMAIL="1+si4ai-builder[bot]@users.noreply.github.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "README.md").write_text(
            "plain text with a role trailer and a builder desk\n", encoding="utf-8"
        )
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "init\n\n" + ROLE)
        self.base = git(self.root, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def commit(self, path: str, text: str, message: str) -> None:
        (self.root / path).write_text(text, encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", message)

    def run_preflight(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        argv = ["--root", str(self.root), "--base", self.base, *extra]
        with redirect_stdout(out):
            rc = bp.main(argv)
        return rc, out.getvalue()


class Clean(RepoCase):
    def test_clean_change_passes_with_compact_summary(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight()
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS tree: clean", out)
        self.assertIn("PASS roles: ok (1 commits)", out)
        self.assertIn("PASS ascii: ok", out)
        self.assertIn("PASS hygiene: ok", out)
        self.assertIn("result: pass", out)
        self.assertLessEqual(len(out.splitlines()), 15)

    def test_help_exits_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--arm-auto-merge", proc.stdout)

    def test_unknown_base_exits_two(self) -> None:
        rc, out = self.run_preflight("--base", "no-such-rev")
        self.assertEqual(rc, 2, out)


class BadInput(RepoCase):
    def test_dirty_tree_fails_unless_allowed(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        (self.root / "a.txt").write_text("changed\n", encoding="utf-8")
        rc, out = self.run_preflight()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL tree: dirty", out)
        rc, out = self.run_preflight("--allow-dirty")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS tree: dirty (1 paths), allowed", out)

    def test_missing_role_trailer_fails(self) -> None:
        self.commit("a.txt", "added line\n", "add a line")
        rc, out = self.run_preflight()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL roles: missing Role: trailer", out)

    def test_non_ascii_in_file_fails(self) -> None:
        self.commit("a.txt", ACCENT + "\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL ascii: non-ASCII in a.txt", out)

    def test_non_ascii_in_commit_message_fails(self) -> None:
        self.commit("a.txt", "added\n", "add " + ACCENT + "\n\n" + ROLE)
        rc, out = self.run_preflight()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL ascii: non-ASCII in commit", out)

    def test_name_token_in_range_fails_hygiene(self) -> None:
        self.commit("a.txt", "added\n", "patch from " + NAME + "\n\n" + ROLE)
        rc, out = self.run_preflight()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL hygiene", out)
        self.assertNotIn(NAME, out)


class PrText(RepoCase):
    def body_file(self, text: str) -> str:
        path = Path(self.tmp.name) / "body.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_clean_pr_text_passes(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight(
            "--pr-title", "add a line", "--pr-body-file", self.body_file("adds a line\n")
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS pr text: ok", out)

    def test_name_token_in_pr_body_fails(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight(
            "--pr-title", "add a line",
            "--pr-body-file", self.body_file("patch from " + NAME + "\n"),
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL pr text", out)
        self.assertNotIn(NAME, out)

    def test_non_ascii_pr_title_fails(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight("--pr-title", "add " + ACCENT)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL ascii: non-ASCII in PR title", out)


class OptionalFlags(RepoCase):
    def test_auto_merge_command_has_no_merge_method(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        rc, out = self.run_preflight("--arm-auto-merge", "42")
        self.assertEqual(rc, 0, out)
        self.assertIn("auto-merge: gh pr merge 42 --auto", out)
        self.assertNotIn("--merge", out.replace("--arm-auto-merge", ""))

    def test_run_tests_reports_when_rco_is_missing(self) -> None:
        self.commit("a.txt", "added line\n", "add a line\n\n" + ROLE)
        old = os.environ.get("PATH", "")
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        (empty / "git").symlink_to(shutil.which("git"))
        os.environ["PATH"] = str(empty)
        try:
            rc, out = self.run_preflight("--run-tests")
        finally:
            os.environ["PATH"] = old
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS tests: skipped (rco not installed)", out)


if __name__ == "__main__":
    unittest.main()

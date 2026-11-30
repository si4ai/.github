"""A commit subject is read as a title in the commit-message scans.

Validator letters 7494 and 7497 (W1): each scan sets title=True on its
own, so each needs its own pin:
- check_hygiene.scan_range: commit messages in a range.
- check_pack._message_fails: the --commits range and the PR squash message.
- check_pack.scan_git_messages: every commit message in the clone.
- check_pack.scan_head_message: the queued HEAD message.
Ordinary words in Title Case on the subject line pass; the same words on
a body line still flag; a name on the subject still flags.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402

WORDS = ("weekly", "job", "digest", "outcome", "owner")
C = {w: w.capitalize() for w in WORDS}
C["name"] = "zorvath".capitalize()  # made up; not an ordinary word
SUBJECT_OK = "{weekly} {job} {digest} {outcome}".format(**C)
SUBJECT_NAME = "{weekly} {job} {digest} for {name}".format(**C)
BODY_MID = "the {owner} {outcome} ran".format(**C)
VOCAB = set(WORDS) | {"the", "for", "ran", "body", "line"}


def _git(root: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="ci", GIT_AUTHOR_EMAIL="ci@example.com",
               GIT_COMMITTER_NAME="ci", GIT_COMMITTER_EMAIL="ci@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


class HygieneScanRangeSubject(unittest.TestCase):
    def scan(self, message: str) -> list:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _git(root, "init", "-q", "-b", "main")
            (root / "words.txt").write_text(" ".join(sorted(VOCAB)) + "\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "base")
            base = _git(root, "rev-parse", "HEAD")
            (root / "note.txt").write_text("ok\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", message)
            cfg = check_hygiene.load_hygiene_config(root)
            found = check_hygiene.scan_range(root, base, "HEAD", cfg)
            return [f for f in found if f.kind == "personal name token"]

    def test_subject_words_pass(self) -> None:
        self.assertEqual([], self.scan(SUBJECT_OK + "\n\nbody line\n"))

    def test_same_words_on_body_line_flag(self) -> None:
        self.assertTrue(self.scan("subject\n\n" + BODY_MID + "\n"))

    def test_name_on_subject_flags(self) -> None:
        self.assertTrue(self.scan(SUBJECT_NAME + "\n"))


class PackMessageFailsSubject(unittest.TestCase):
    def fails(self, message: str) -> list[str]:
        out = check_pack._message_fails(
            "0" * 40, "ci@example.com", message, (), VOCAB, where="the test message"
        )
        return [f for f in out if f.startswith("personal name token")]

    def test_subject_words_pass(self) -> None:
        self.assertEqual([], self.fails(SUBJECT_OK + "\n\nbody line\n"))

    def test_same_words_on_body_line_flag(self) -> None:
        self.assertTrue(self.fails("subject\n\n" + BODY_MID + "\n"))

    def test_name_on_subject_flags(self) -> None:
        self.assertTrue(self.fails(SUBJECT_NAME + "\n"))


def _repo(root: Path, message: str) -> None:
    _git(root, "init", "-q", "-b", "main")
    (root / "note.txt").write_text("ok\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", message)


class _PackRepoScan(unittest.TestCase):
    """Run a check_pack git scan on a one-commit repo (full clone, no cut)."""

    def run_scan(self, message: str) -> list[str]:
        raise NotImplementedError

    def fails(self, message: str) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _repo(root, message)
            with mock.patch.object(check_pack, "mill_root", lambda: root), \
                    mock.patch.object(check_pack, "ordinary_words", lambda *a, **k: set(VOCAB)):
                out = self.run_scan(message)
        return [f for f in out if f.startswith("personal name token")]


class PackGitMessagesSubject(_PackRepoScan):
    def run_scan(self, message: str) -> list[str]:
        return check_pack.scan_git_messages()

    def test_subject_words_pass(self) -> None:
        self.assertEqual([], self.fails(SUBJECT_OK + "\n\nbody line\n"))

    def test_same_words_on_body_line_flag(self) -> None:
        self.assertTrue(self.fails("subject\n\n" + BODY_MID + "\n"))

    def test_name_on_subject_flags(self) -> None:
        self.assertTrue(self.fails(SUBJECT_NAME + "\n"))


class PackHeadMessageSubject(_PackRepoScan):
    def run_scan(self, message: str) -> list[str]:
        return check_pack.scan_head_message()

    def test_subject_words_pass(self) -> None:
        self.assertEqual([], self.fails(SUBJECT_OK + "\n\nbody line\n"))

    def test_same_words_on_body_line_flag(self) -> None:
        self.assertTrue(self.fails("subject\n\n" + BODY_MID + "\n"))

    def test_name_on_subject_flags(self) -> None:
        self.assertTrue(self.fails(SUBJECT_NAME + "\n"))


if __name__ == "__main__":
    unittest.main()

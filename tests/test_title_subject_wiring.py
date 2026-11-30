"""A commit subject is read as a title in the commit-message scans.

Validator letter 7494, W1: nothing pinned the title=True wiring in
check_hygiene.scan_range (commit messages in a range) or in
check_pack._message_fails (queued message, commit range and the PR squash
message). Ordinary words in Title Case on the subject line pass; the same
words on a body line still flag; a name on the subject still flags.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()

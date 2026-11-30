"""The PR text check allows the calling repo's own word file mid-line.

The hygiene gate reads tools/hygiene_words.txt (or the words_file and words
in ci/hygiene.toml) from the caller's tree as its allow-list. The PR text
check used only the shared desk-word list, so a word the caller allows
still flagged mid-line in a PR body. Both now read the same words.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import check_pack  # noqa: E402
import check_pr_text  # noqa: E402

TREES, UNBLOCKED, BUMPING = (w.capitalize() for w in ("trees", "unblocked", "bumping"))
NAME = "zorvath".capitalize()  # made up; in no word file
BODY = f"the pin moved. both {TREES} match.\nthe words were \"{UNBLOCKED}\" and \"{BUMPING}\".\n"
VOCAB = frozenset({"the", "pin", "moved", "both", "match", "words", "were", "and", "for"})


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class RepoWords(unittest.TestCase):
    def test_reads_default_word_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write(root, "tools/hygiene_words.txt", "# comment\ntrees\nUnblocked  # note\n")
            self.assertEqual({"trees", "unblocked"}, check_pr_text.repo_words(root))

    def test_reads_config_words_file_and_extra_words(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write(root, "ci/hygiene.toml", 'words_file = "docs/words.txt"\nwords = ["bumping"]\n')
            _write(root, "docs/words.txt", "trees\n")
            _write(root, "tools/hygiene_words.txt", "unblocked\n")
            self.assertEqual({"trees", "bumping"}, check_pr_text.repo_words(root))

    def test_no_file_adds_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(frozenset(), check_pr_text.repo_words(Path(d)))

    def test_bad_config_adds_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write(root, "ci/hygiene.toml", "words = [\n")
            _write(root, "tools/hygiene_words.txt", "trees\n")
            self.assertEqual(frozenset(), check_pr_text.repo_words(root))


class ScanWithRepoWords(unittest.TestCase):
    def test_mid_line_words_flag_without_repo_words(self) -> None:
        out = check_pr_text.scan([("PR #1 body", BODY)], vocab=VOCAB, allow=frozenset())
        self.assertEqual(["PR #1 body:1: personal name token", "PR #1 body:2: personal name token"], out)

    def test_mid_line_words_pass_with_repo_words(self) -> None:
        allow = frozenset({"trees", "unblocked", "bumping"})
        self.assertEqual([], check_pr_text.scan([("PR #1 body", BODY)], vocab=VOCAB, allow=allow))

    def test_name_still_flags_with_repo_words(self) -> None:
        allow = frozenset({"trees", "unblocked", "bumping"})
        out = check_pr_text.scan([("PR #1 body", f"the pin moved for {NAME}.\n")], vocab=VOCAB, allow=allow)
        self.assertEqual(["PR #1 body:1: personal name token"], out)


class EventReadsCallerTree(unittest.TestCase):
    """main('event') with the caller checked out at the root, as pr_text.yml runs it."""

    def run_event(self, words: str | None) -> int:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            if words is not None:
                _write(root, "tools/hygiene_words.txt", words)
            event = {"pull_request": {"number": 1, "title": "map: modules", "body": BODY,
                                      "user": {"type": "User", "login": "builder"}}}
            _write(root, "event.json", json.dumps(event))
            env = {"GITHUB_EVENT_NAME": "issues", "GITHUB_EVENT_PATH": str(root / "event.json")}
            with mock.patch.object(check_pack, "mill_root", lambda: root), \
                    mock.patch.object(check_pack, "ordinary_words", lambda *a, **k: set(VOCAB)), \
                    mock.patch.object(check_pr_text, "event_texts",
                                      lambda name, ev: [("PR #1 body", ev["pull_request"]["body"], False)]), \
                    mock.patch.dict(os.environ, env), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                return check_pr_text.main(["event"])

    def test_caller_word_file_clears_the_hits(self) -> None:
        self.assertEqual(0, self.run_event("trees\nunblocked\nbumping\n"))

    def test_without_caller_word_file_it_fails(self) -> None:
        self.assertEqual(1, self.run_event(None))


if __name__ == "__main__":
    unittest.main()

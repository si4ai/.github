"""Table header rows are not personal-name starts.

Run: python3 -m unittest discover -s tests -v

A Title Case ordinary word on the Markdown line above a table separator
is skipped the same way a line or sentence start is. A planted name in
that row still flags. Data-row cells, ATX headings, a capital after a
colon, and a mid-line capital still flag. Reports never print the match.
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import check_hygiene as ch  # noqa: E402

_PLANTED_NAME = "Q" + "vexlorn"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "ci",
    "GIT_AUTHOR_EMAIL": "ci@example.com",
    "GIT_COMMITTER_NAME": "ci",
    "GIT_COMMITTER_EMAIL": "ci@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

_HEADER_VOCAB = {
    "repo",
    "head",
    "commits",
    "total",
    "saved",
    "imported",
    "files",
    "covered",
    "grep",
    "hits",
}


def git(root: Path, *args: str) -> str:
    env = dict(os.environ, **_GIT_ENV)
    return subprocess.run(
        ["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


class TableHeaderTests(unittest.TestCase):
    def test_ordinary_words_in_header_are_not_names(self) -> None:
        text = (
            "| Repo | Head | Commits | Total saved | Imported files covered | Grep hits |\n"
            "|---|---|---|---|---|---|\n"
            "| example | a | 1 | 0 | 0 | 0 |\n"
        )
        self.assertFalse(ch.text_has_personal_name_token(text, set(), _HEADER_VOCAB))
        aligned = "| Repo | Head |\n| :--- | ---: |\n| a | b |\n"
        self.assertFalse(ch.text_has_personal_name_token(aligned, set(), _HEADER_VOCAB))
        merged = (
            "+| Repo | Head | Commits | Total saved | Imported files covered | Grep hits |\n"
            "+|---|---|---|---|---|---|\n"
            "+| example | a | 1 | 0 | 0 | 0 |\n"
        )
        self.assertFalse(ch.text_has_personal_name_token(merged, set(), _HEADER_VOCAB))

    def test_planted_name_in_header_still_flags(self) -> None:
        text = f"| Repo | Head | {_PLANTED_NAME} |\n|---|---|---|\n"
        self.assertTrue(
            ch.text_has_personal_name_token(text, set(), {"repo", "head"})
        )

    def test_header_word_not_in_vocab_still_flags(self) -> None:
        text = "| Repo | Head |\n|---|---|\n"
        self.assertTrue(ch.text_has_personal_name_token(text, set(), {"repo"}))

    def test_data_cell_mid_line_colon_and_heading_still_flag(self) -> None:
        vocab = {
            "losses",
            "isolated",
            "within",
            "caught",
            "reason",
            "trees",
            "segment",
            "result",
        }
        data = (
            "| Segment | Result |\n"
            "|---|---|\n"
            "| Losses | Isolated runs. Within a few. Caught 1. |\n"
        )
        self.assertTrue(ch.text_has_personal_name_token(data, set(), vocab))
        self.assertTrue(
            ch.text_has_personal_name_token("see the Reason listed here.\n", set(), vocab)
        )
        self.assertTrue(
            ch.text_has_personal_name_token(
                "Code computes everything: Trees (the signatures).\n", set(), vocab
            )
        )
        self.assertTrue(
            ch.text_has_personal_name_token("## Losses at the tip\n", set(), vocab)
        )

    def test_header_in_commit_diff_is_clean_under_strict(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            (repo / "tools").mkdir()
            (repo / "tools" / "hygiene_words.txt").write_text("hello\nnotes\nexample\nrole\n")
            (repo / "docs").mkdir()
            (repo / "docs" / "guide.md").write_text(
                "hello example user repo head total imported grep commits saved files covered hits\n"
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "base\n\nRole: ci\n")
            base = git(repo, "rev-parse", "HEAD")
            (repo / "docs" / "table.md").write_text(
                "| Repo | Head | Total saved | Imported files | Grep hits |\n"
                "|---|---|---|---|---|\n"
                "| example | a | 1 | 2 | 3 |\n"
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "add table\n\nRole: ci\n")
            self.assertEqual(
                ch.main(["--root", str(repo), "--base", base, "--head", "HEAD", "--strict"]),
                0,
            )


if __name__ == "__main__":
    unittest.main()

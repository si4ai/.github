"""bundled english words stop ordinary capitalized words being read as names.

tools/english_words.txt joins the ordinary-word set (vocab) of
check_hygiene, check_pack and check_pr_text. A word there passes where
sentence case puts a capital (a line, bullet or sentence start, a heading,
a title) even when the tree never uses it in lower case. Mid-line it still
flags, and personal names, which the list leaves out, still flag.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402
import check_pr_text  # noqa: E402
import common_allow  # noqa: E402

# Ordinary words, built at run time so this file does not feed them to the
# tree vocabulary it tests.
ORDINARY = [
    w.capitalize()
    for w in (
        "profiled",
        "unnecessary",
        "differential",
        "replaced",
        "skipped",
        "verified",
        "completed",
        "optimized",
    )
]
# Made-up name-shaped tokens, joined at run time.
NAMES = [("zor" + "vath").capitalize(), ("zor" + "blat").capitalize(), ("re" + "yes").capitalize()]
STARTS = {
    "line start": "{w} the cold scan and removed bottlenecks\n",
    "bullet": "- {w} 16 of 16 outputs\n",
    "numbered bold": "2. **{w} graph build on repos with no pairs\n",
    "sentence start": "the scan was slow. {w} it again\n",
    "heading": "## " + "summary causes".title() + " {w}\n",
}


def git(root: Path, *args: str) -> None:
    env = {
        "GIT_AUTHOR_NAME": "ci",
        "GIT_AUTHOR_EMAIL": "ci@example.com",
        "GIT_COMMITTER_NAME": "ci",
        "GIT_COMMITTER_EMAIL": "ci@example.com",
        "PATH": "/usr/bin:/bin",
        "HOME": str(root),
    }
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


class BundledList(unittest.TestCase):
    def test_list_is_ascii_lowercase_and_holds_the_ordinary_words(self) -> None:
        raw = (TOOLS / "english_words.txt").read_bytes()
        self.assertTrue(raw.isascii())
        for word in ORDINARY:
            self.assertIn(word.lower(), common_allow.ENGLISH, word)
        self.assertTrue(all(w == w.lower() and w.isalpha() for w in common_allow.ENGLISH))

    def test_list_leaves_out_personal_names(self) -> None:
        for name in NAMES + ["mark", "john", "smith", "robert"]:
            self.assertNotIn(name.lower(), common_allow.ENGLISH, name)

    def test_missing_file_adds_nothing(self) -> None:
        self.assertEqual(common_allow.load_english(TOOLS / "no-such-list.txt"), frozenset())


class RepoWithoutTheWords(unittest.TestCase):
    """A repo whose tree never uses the ordinary words in lower case."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q")
        (self.root / "readme.txt").write_text("plain text\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "init")
        words = self.root / "words.txt"
        words.write_text("", encoding="utf-8")
        self.allow, self.vocab = check_hygiene.ordinary_words(self.root, words)
        self.pack_vocab = check_pack.ordinary_words(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def checks(self, vocab_h: set[str], vocab_p: set[str]):
        yield "hygiene", lambda t: check_hygiene.text_has_personal_name_token(
            t, self.allow, vocab_h
        )
        yield "pack", lambda t: check_pack.text_has_personal_name_token(t, vocab_p)
        yield "pr_text", lambda t: any(
            k == "personal name token"
            for _l, k in check_pr_text.kinds(t, name_token=True, vocab=vocab_p)
        )

    def test_ordinary_words_pass_at_start_positions(self) -> None:
        for tool, check in self.checks(self.vocab, self.pack_vocab):
            for word in ORDINARY:
                for place, tmpl in STARTS.items():
                    with self.subTest(tool=tool, word=word, place=place):
                        self.assertFalse(check(tmpl.format(w=word)))

    def test_ordinary_words_in_a_commit_subject_or_title_pass(self) -> None:
        for word in ORDINARY:
            text = f"perf: scan {word} cold paths\n"
            with self.subTest(word=word):
                self.assertFalse(
                    check_hygiene.text_has_personal_name_token(
                        text, self.allow, self.vocab, title=True
                    )
                )

    def test_ordinary_words_still_flag_mid_line(self) -> None:
        for tool, check in self.checks(self.vocab, self.pack_vocab):
            for word in ORDINARY:
                with self.subTest(tool=tool, word=word):
                    self.assertTrue(check(f"the scan was {word} today\n"))

    def test_personal_names_still_flag_at_start_positions(self) -> None:
        for tool, check in self.checks(self.vocab, self.pack_vocab):
            for name in NAMES:
                for place, tmpl in STARTS.items():
                    with self.subTest(tool=tool, name=name, place=place):
                        self.assertTrue(check(tmpl.format(w=name)))
                with self.subTest(tool=tool, name=name, place="mid-line"):
                    self.assertTrue(check(f"the patch from {name} landed\n"))


if __name__ == "__main__":
    unittest.main()

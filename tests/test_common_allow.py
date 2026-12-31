"""tools/common_allow.txt is the shared allow list for pack and PR text.

check_pack (and through it check_pr_text) reads it through common_allow.py:
[anywhere] words pass mid-line, [line_start] words pass only where sentence
case puts a capital, [address] holds exact product versions shaped like an
IP. check_hygiene file scans use the caller's word file plus entries marked
# check_hygiene.
A broken file fails loudly.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402
import common_allow  # noqa: E402


def _load(text: str) -> dict[str, frozenset[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "common_allow.txt"
        path.write_text(text, encoding="utf-8")
        return common_allow.load(path)


class Loader(unittest.TestCase):
    def test_sections_casefold_words_and_keep_addresses(self) -> None:
        got = _load("# c\n[anywhere]\nCursor  # note\n[line_start]\nJira\n[address]\n8.4.13.1\n")
        self.assertEqual(got["anywhere"], {"cursor"})
        self.assertEqual(got["line_start"], {"jira"})
        self.assertEqual(got["address"], {"8.4.13.1"})

    def test_unknown_section_raises(self) -> None:
        with self.assertRaises(ValueError):
            _load("[names]\nx\n")

    def test_entry_before_a_section_raises(self) -> None:
        with self.assertRaises(ValueError):
            _load("cursor\n")

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(OSError):
            common_allow.load(Path(tempfile.gettempdir()) / "no-such-common-allow.txt")

    def test_shared_file_has_no_entry_in_two_word_sections(self) -> None:
        self.assertFalse(common_allow.ANYWHERE & common_allow.LINE_START)


class CheckPackReadsTheData(unittest.TestCase):
    def test_desk_words_are_the_anywhere_section(self) -> None:
        self.assertIs(check_pack.DESK_WORD_ALLOWLIST, common_allow.ANYWHERE)
        self.assertIs(check_pack.ADDRESS_ALLOWLIST, common_allow.ADDRESS)

    def test_the_mill_drift_words_pass_mid_line(self) -> None:
        for text in ("times in America/Los_Angeles", "a bump from Dependabot here"):
            with self.subTest(text):
                self.assertFalse(check_pack.text_has_personal_name_token(text))

    def test_a_line_start_word_fails_mid_line_and_passes_at_a_start(self) -> None:
        self.assertIn("jira", common_allow.LINE_START)
        vocab = check_pack.ordinary_words(Path(tempfile.gettempdir()))
        self.assertTrue(check_pack.text_has_personal_name_token("filed in Jira today", vocab))
        self.assertFalse(check_pack.text_has_personal_name_token("Jira was busy", vocab))

    def test_the_product_version_address_passes_and_a_host_fails(self) -> None:
        self.assertFalse(check_pack.text_has_forbidden_address("mysql 8.4.13.1 zip"))
        self.assertTrue(check_pack.text_has_forbidden_address("host " + ".".join(["8", "8", "4", "4"]) + " here"))


class CheckHygieneReadsTheData(unittest.TestCase):
    def test_file_scan_uses_only_the_caller_word_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            words = Path(tmp) / "words.txt"
            words.write_text("trees\n", encoding="utf-8")
            allow, vocab = check_hygiene.ordinary_words(Path(tmp), words, ("extra",))
        self.assertEqual(allow, {"trees", "extra"} | common_allow.TECHNICAL)
        # Use a word the name-token scan can see: the list also holds two-letter
        # words (by, db, go), which are never name tokens, and set order varies
        # with the hash seed, so next(iter(...)) made this test fail at random.
        sample = min(
            w for w in common_allow.ANYWHERE - common_allow.TECHNICAL
            if len(w) >= 3 and w.isascii() and w.isalpha()
        )
        self.assertNotIn(sample, allow)
        self.assertTrue(
            check_hygiene.text_has_personal_name_token(
                f"a fix in {sample.capitalize()} today", allow, vocab
            )
        )
        self.assertFalse(
            check_hygiene.text_has_personal_name_token("a row of trees here", allow, vocab)
        )
        self.assertNotIn("jira", vocab)

    def test_the_product_version_address_passes(self) -> None:
        self.assertFalse(check_hygiene.text_has_forbidden_address("mysql 8.4.13.1 zip"))
        self.assertTrue(check_hygiene.text_has_forbidden_address("host " + ".".join(["8", "8", "4", "4"]) + " here"))


if __name__ == "__main__":
    unittest.main()

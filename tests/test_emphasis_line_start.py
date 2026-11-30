"""An emphasis opener at a line or sentence start does not hide the start.

RCO #154's body had list items like "- **What matches release:**". The
"**" in front of the first word made the line-start rule miss it, so an
ordinary word there was held to the mid-line allow-list and flagged. The
line-start and sentence-start rules in check_pack and check_hygiene now
skip up to three "*" before the word. A name in that place still flags,
and a bold word in the middle of a line keeps the allow-list rule.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402
import check_pr_text  # noqa: E402

WHAT, NEXT = "what".capitalize(), "next".capitalize()
NAME = "zorvath".capitalize()  # made up; not an ordinary word
VOCAB = frozenset({"what", "next", "matches", "drifted", "release", "the", "and", "done", "item"})

PASS = [
    f"- **{WHAT} matches release:**",
    f"- **{WHAT} drifted:**",
    f"**{WHAT} drifted:**",
    f"* **{WHAT} drifted**",
    f"1. *{WHAT}* drifted",
    f"- [x] **{WHAT}** drifted",
    f"the item is done. **{NEXT}** release",
    f"the item is **done.** {NEXT} release",
]
FLAG = [
    f"- **{NAME} matches release:**",
    f"the item is done. **{NAME}** release",
    f"the **{WHAT}** item",
]


class PackEmphasisStart(unittest.TestCase):
    def test_ordinary_word_after_emphasis_passes(self) -> None:
        for line in PASS:
            with self.subTest(line=line):
                self.assertFalse(check_pack.text_has_personal_name_token(line, VOCAB))

    def test_name_or_mid_line_still_flags(self) -> None:
        for line in FLAG:
            with self.subTest(line=line):
                self.assertTrue(check_pack.text_has_personal_name_token(line, VOCAB))


class HygieneEmphasisStart(unittest.TestCase):
    def test_ordinary_word_after_emphasis_passes(self) -> None:
        for line in PASS:
            with self.subTest(line=line):
                self.assertFalse(check_hygiene.text_has_personal_name_token(line, set(), set(VOCAB)))

    def test_name_or_mid_line_still_flags(self) -> None:
        for line in FLAG:
            with self.subTest(line=line):
                self.assertTrue(check_hygiene.text_has_personal_name_token(line, set(), set(VOCAB)))


class PrTextEmphasisStart(unittest.TestCase):
    def test_body_list_with_bold_starts(self) -> None:
        body = "## " + WHAT + " changed\n\n" + "\n".join(PASS[:2]) + "\n"
        self.assertEqual([], check_pr_text.scan([("PR #1 body", body)], vocab=VOCAB, allow=frozenset()))

    def test_body_bold_name_flags(self) -> None:
        out = check_pr_text.scan([("PR #1 body", FLAG[0] + "\n")], vocab=VOCAB, allow=frozenset())
        self.assertEqual(["PR #1 body:1: personal name token"], out)


if __name__ == "__main__":
    unittest.main()

"""Markdown heading marks and table header rows count as a start of sentence.

An ordinary word (one the tree uses in lower case) in Title Case on an ATX
heading, a setext heading or a table header row is not a name. The same
word mid-line, after a colon, in a data row, inside a fenced block, on a
definition list, a link-reference label or an HTML heading still flags. A
token that is not an ordinary word flags everywhere.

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

VOCAB = {"job", "candidate", "owner", "weekly", "digest", "outcome", "from", "the", "ran"}
ALLOW: set[str] = set()
# Title Case is built at run time so this file passes the scan it tests.
W = {w: w.capitalize() for w in VOCAB}
W["name"] = "zorvath".capitalize()  # made up; not an ordinary word

PASS_CASES = {
    "atx heading": "## {weekly} {job} {digest}\n\nbody text\n",
    "atx heading level one": "# {job} {outcome}\n",
    "setext equals": "{candidate} {owner}\n===============\n",
    "setext dashes": "{job} {outcome}\n-----------\n",
    "table header": "| {job} | {owner} |\n| --- | --- |\n| ok | ok |\n",
    "table header no outer pipes": "{job} | {owner}\n--- | ---\nok | ok\n",
}

FAIL_CASES = {
    "name in atx heading": "## {digest} from {name}\n",
    "name in table header": "| {job} | {name} |\n| --- | --- |\n",
    "name in setext heading": "{digest} from {name}\n=====\n",
    "mid-line prose": "the {job} ran\n",
    "capital after colon": "note: {job} ran\n",
    "table data row": "| {job} | {owner} |\n| --- | --- |\n| {job} | ok |\n",
    "mermaid label": "```mermaid\n# {job}\nA[{job} {owner}]\n```\n",
    "fenced table": "```\n| {job} | {owner} |\n| --- | --- |\n```\n",
    "definition list": "term\n: {job} ran\n",
    "link reference label": "[{job}]: https://example.com/\n",
    "html heading": "<h2>{job} {owner}</h2>\n",
}
PASS_CASES = {k: v.format(**W) for k, v in PASS_CASES.items()}
FAIL_CASES = {k: v.format(**W) for k, v in FAIL_CASES.items()}
DATA_ROW = FAIL_CASES["table data row"]


class TokensAreNotAllowListed(unittest.TestCase):
    def test_fixture_words_are_not_desk_words(self) -> None:
        for word in VOCAB - {"from", "the", "ran"}:
            self.assertNotIn(word, check_pack.DESK_WORD_ALLOWLIST, word)


class HygieneHeadingStart(unittest.TestCase):
    def check(self, text: str) -> bool:
        return check_hygiene.text_has_personal_name_token(text, ALLOW, VOCAB)

    def test_heading_and_table_header_words_pass(self) -> None:
        for label, text in PASS_CASES.items():
            with self.subTest(label):
                self.assertFalse(self.check(text))

    def test_other_positions_still_flag(self) -> None:
        for label, text in FAIL_CASES.items():
            with self.subTest(label):
                self.assertTrue(self.check(text))

    def test_diff_plus_prefix_heading(self) -> None:
        self.assertFalse(self.check("+## {job} {owner}\n".format(**W)))


class PackHeadingStart(unittest.TestCase):
    def check(self, text: str) -> bool:
        return check_pack.text_has_personal_name_token(text, VOCAB)

    def test_heading_and_table_header_words_pass(self) -> None:
        for label, text in PASS_CASES.items():
            with self.subTest(label):
                self.assertFalse(self.check(text))

    def test_other_positions_still_flag(self) -> None:
        for label, text in FAIL_CASES.items():
            with self.subTest(label):
                self.assertTrue(self.check(text))


class PrTextHeadingStart(unittest.TestCase):
    """The PR text check reads line by line; heading context comes from the whole body."""

    def flagged(self, text: str) -> bool:
        hits = check_pr_text.kinds(text, name_token=True, vocab=VOCAB)
        return any(kind == "personal name token" for _line, kind in hits)

    def test_heading_and_table_header_words_pass(self) -> None:
        for label, text in PASS_CASES.items():
            with self.subTest(label):
                self.assertFalse(self.flagged(text))

    def test_other_positions_still_flag(self) -> None:
        for label, text in FAIL_CASES.items():
            with self.subTest(label):
                self.assertTrue(self.flagged(text))

    def test_reports_the_data_row_line_only(self) -> None:
        hits = check_pr_text.kinds(DATA_ROW, name_token=True, vocab=VOCAB)
        self.assertEqual([(3, "personal name token")], hits)


if __name__ == "__main__":
    unittest.main()


# The first word of a bullet item is a sentence start too: "-", "*", "+",
# "1." and "1)" items, nested or indented, and task-list boxes. The
# ordinary-word test is the exact lower-case form in the tree; no word is
# cut (the human): an inflected form whose exact form is not in the tree
# still flags.
B_VOCAB = {"unblocked", "bumping", "blocks", "job", "case", "prep", "only", "the", "version", "ran"}
BW = {w: w.capitalize() for w in ("unblocked", "bumping", "case", "job", "blocks", "reblocks")}
BW["name"] = W["name"]

BULLET_PASS = {
    "dash unblocked": "- {unblocked} prep only\n",
    "dash bumping": "- {bumping} the version\n",
    "numbered dot case": "1. {case} only\n",
    "numbered paren": "2) {job} ran\n",
    "nested star": "  * {job} ran\n",
    "nested plus": "    + {blocks} the job\n",
    "task box open": "- [ ] {job} ran\n",
    "task box done": "- [x] {bumping} the version\n",
    "paragraph start": "{unblocked} prep only\n",
}
BULLET_FAIL = {
    "name at bullet start": "- {name} ran\n",
    "name after task box": "- [ ] {name} ran\n",
    "inflected word mid-line": "the {bumping} ran\n",
    "inflected form not in tree": "- {reblocks} ran\n",
    "name at numbered start": "1. {name} ran\n",
}
BULLET_PASS = {k: v.format(**BW) for k, v in BULLET_PASS.items()}
BULLET_FAIL = {k: v.format(**BW) for k, v in BULLET_FAIL.items()}


class BulletStart(unittest.TestCase):
    def checks(self):
        yield "hygiene", lambda t: check_hygiene.text_has_personal_name_token(t, ALLOW, B_VOCAB)
        yield "pack", lambda t: check_pack.text_has_personal_name_token(t, B_VOCAB)
        yield "pr_text", lambda t: any(
            k == "personal name token"
            for _l, k in check_pr_text.kinds(t, name_token=True, vocab=B_VOCAB)
        )

    def test_bullet_start_words_pass(self) -> None:
        for tool, check in self.checks():
            for label, text in BULLET_PASS.items():
                with self.subTest(tool=tool, case=label):
                    self.assertFalse(check(text))

    def test_names_and_mid_line_still_flag(self) -> None:
        for tool, check in self.checks():
            for label, text in BULLET_FAIL.items():
                with self.subTest(tool=tool, case=label):
                    self.assertTrue(check(text))


# A name-shaped token must not pass through a cut-down root (validator
# letter 7492, D1): "re" + "yes" and "red" + "ding" / "ing" keep flagging
# wherever a sentence start is read, even when the short roots are ordinary. The
# tokens are joined at run time so the tree never holds them lower-case.
N_VOCAB = {"yes", "red", "notes", "from", "owner", "review", "fixed", "it", "to"}
SURNAMES = ["re" + "yes", "red" + "ding", "red" + "ing"]
N_PLACES = {
    "line start": "{n} fixed it\n",
    "atx heading": "## {notes} {from_} {n}\n",
    "task box": "- [ ] {n} to review\n",
    "table header": "| {owner} | {n} |\n| --- | --- |\n",
    "bullet": "- {n} fixed it\n",
}


class ShortRootNames(unittest.TestCase):
    def checks(self):
        yield "hygiene", lambda t: check_hygiene.text_has_personal_name_token(t, ALLOW, N_VOCAB)
        yield "pack", lambda t: check_pack.text_has_personal_name_token(t, N_VOCAB)
        yield "pr_text", lambda t: any(
            k == "personal name token"
            for _l, k in check_pr_text.kinds(t, name_token=True, vocab=N_VOCAB)
        )

    def test_surname_shaped_tokens_still_flag(self) -> None:
        for tool, check in self.checks():
            for raw in SURNAMES:
                for place, tmpl in N_PLACES.items():
                    text = tmpl.format(
                        n=raw.capitalize(), notes="notes".capitalize(),
                        from_="from".capitalize(), owner="owner".capitalize(),
                    )
                    with self.subTest(tool=tool, name=raw, place=place):
                        self.assertTrue(check(text))

    def test_no_word_is_cut(self) -> None:
        c = {w: w.capitalize() for w in ("bumping", "unblocked", "updated")}
        roots = {"bump", "block", "blocked", "update", "it"}
        for word in c.values():
            with self.subTest(word=word):
                self.assertTrue(check_pack.text_has_personal_name_token(word + " it\n", roots))
                self.assertTrue(
                    check_hygiene.text_has_personal_name_token(word + " it\n", ALLOW, roots)
                )


# Titles are Title Case: every ordinary word in a PR title (or a commit
# subject, which a squash merge copies from the title) is read like a
# sentence start. A name in a title still flags. A document title is its
# first heading, already covered above.
T_VOCAB = {"weekly", "job", "digest", "owner", "outcome", "from", "the"}
T = {w: w.capitalize() for w in T_VOCAB}
T["name"] = W["name"]
TITLE_OK = "{weekly} {job} {digest} from the {owner} {outcome}".format(**T)
TITLE_NAME = "{weekly} {job} {digest} from {name}".format(**T)


class TitleCase(unittest.TestCase):
    def pr_text_hits(self, where: str, text: str) -> list[str]:
        return check_pr_text.scan([(where, text)], vocab=T_VOCAB)

    def test_pr_title_words_pass(self) -> None:
        self.assertEqual([], self.pr_text_hits("PR title", TITLE_OK))

    def test_same_text_in_body_still_flags(self) -> None:
        self.assertTrue(self.pr_text_hits("PR body", "x " + TITLE_OK))

    def test_name_in_pr_title_flags(self) -> None:
        self.assertTrue(self.pr_text_hits("PR title", TITLE_NAME))

    def test_hygiene_title_keyword(self) -> None:
        h = check_hygiene.text_has_personal_name_token
        self.assertFalse(h(TITLE_OK, ALLOW, T_VOCAB, title=True))
        self.assertTrue(h(TITLE_NAME, ALLOW, T_VOCAB, title=True))
        self.assertTrue(h("x " + TITLE_OK, ALLOW, T_VOCAB))

    def test_pack_commit_subject_is_a_title_body_is_not(self) -> None:
        c = check_pack.text_has_personal_name_token
        self.assertFalse(c(TITLE_OK + "\n\nbody line\n", T_VOCAB, title=True))
        self.assertTrue(c(TITLE_NAME + "\n", T_VOCAB, title=True))
        self.assertTrue(c("subject\n\nx " + TITLE_OK + "\n", T_VOCAB, title=True))

    def test_hygiene_event_title(self) -> None:
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d) / "event.json"
            ev.write_text(json.dumps({"pull_request": {"title": TITLE_OK, "body": "ok"}}))
            self.assertEqual([], check_hygiene.scan_event(ev, ALLOW, T_VOCAB))
            ev.write_text(json.dumps({"pull_request": {"title": TITLE_NAME, "body": "ok"}}))
            self.assertTrue(check_hygiene.scan_event(ev, ALLOW, T_VOCAB))

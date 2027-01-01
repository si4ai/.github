"""shared ordinary words pass; personal names beside them still fail."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402
import check_pr_text  # noqa: E402
import common_allow  # noqa: E402

ORDINARY = tuple(
    w.capitalize()
    for w in (
        "adjacent", "balanced", "behavior", "budget", "callable", "can",
        "clear", "could", "customer", "cycle", "daily", "deploy", "exception",
        "invoice", "lower", "marketing", "operations", "please", "precision",
        "queue", "replace", "research", "resolve", "sequence", "static",
        "system", "topic", "wake",
    )
)
# build names at run time so the test file itself stays clean.
NAMES = tuple(
    w.capitalize()
    for w in ("jo" + "hn", "ro" + "bert", "smi" + "th", "zelo" + "quine")
)


class SharedOrdinaryTokens(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = dict(
            os.environ,
            GIT_AUTHOR_NAME="ci",
            GIT_AUTHOR_EMAIL="ci@example.com",
            GIT_COMMITTER_NAME="ci",
            GIT_COMMITTER_EMAIL="ci@example.com",
        )
        self.git("init", "-q")
        (self.root / "ci").mkdir()
        (self.root / "ci" / "hygiene.toml").write_text(
            'deny_list = "deny.txt"\n', encoding="utf-8"
        )
        (self.root / "deny.txt").write_text("", encoding="utf-8")
        (self.root / "sample.txt").write_text("plain text\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, env=self.env, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def stage(self, text: str):
        (self.root / "sample.txt").write_text(text, encoding="utf-8")
        self.git("add", "sample.txt")

    def scan(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(TOOLS / "check_hygiene.py"),
             "--root", str(self.root), "--strict", "--json", *args],
            cwd=self.root, env=self.env, capture_output=True, text=True,
        )

    def checks(self):
        cfg = check_hygiene.load_hygiene_config(self.root)
        allow, vocab = check_hygiene._word_sets(self.root, cfg)
        pack_vocab = check_pack.ordinary_words(self.root)
        return (
            ("hygiene", lambda t: check_hygiene.text_has_personal_name_token(t, allow, vocab)),
            ("pack", lambda t: check_pack.text_has_personal_name_token(t, pack_vocab)),
            ("pr_text", lambda t: any(
                k == "personal name token"
                for _l, k in check_pr_text.kinds(t, name_token=True, vocab=pack_vocab)
            )),
        )

    def test_ordinary_words_pass_in_each_shared_scanner(self) -> None:
        for tool, check in self.checks():
            for word in ORDINARY:
                for template in (
                    '    except {w}:',
                    '    """{w} the stored data."""',
                    '    "text": "{w} the stored data.",',
                    "    # {w} the stored data",
                    "    -- {w} the stored data",
                ):
                    with self.subTest(tool=tool, word=word, template=template):
                        self.assertFalse(check(template.format(w=word) + "\n"))

    def test_personal_names_still_fail_beside_ordinary_words(self) -> None:
        for tool, check in self.checks():
            for name in NAMES:
                for word in ORDINARY:
                    with self.subTest(tool=tool, name=name, word=word):
                        self.assertTrue(check(f'    "text": "{word} and {name} are here."\n'))
                with self.subTest(tool=tool, name=name, place="start"):
                    self.assertTrue(check(f"{name} wrote the note.\n"))

    def test_shared_allow_lists_leave_out_personal_names(self) -> None:
        for name in NAMES:
            for words in (common_allow.ANYWHERE, common_allow.TECHNICAL, common_allow.LINE_START):
                self.assertNotIn(name.casefold(), words)

    def test_strict_staged_and_range_scans_fail_closed(self) -> None:
        base = self.git("rev-parse", "HEAD")
        ordinary = "".join(f'    "text": "{w} is here."\n' for w in ORDINARY)
        self.stage(ordinary)
        clean = self.scan("--staged")
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.git("commit", "-q", "-m", "docs: add ordinary words")
        middle = self.git("rev-parse", "HEAD")
        clean_range = self.scan("--base", base, "--head", middle)
        self.assertEqual(clean_range.returncode, 0, clean_range.stdout + clean_range.stderr)

        self.stage(ordinary + f'    "text": "{ORDINARY[0]} and {NAMES[0]} are here."\n')
        failed = self.scan("--staged")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("personal name token", failed.stdout)
        self.git("commit", "-q", "-m", "docs: add fixture")
        failed_range = self.scan("--base", middle, "--head", "HEAD")
        self.assertEqual(failed_range.returncode, 1, failed_range.stdout + failed_range.stderr)
        self.assertIn("personal name token", failed_range.stdout)

    def test_deny_list_overrides_ordinary_word_allowance(self) -> None:
        word = ORDINARY[0]
        (self.root / "deny.txt").write_text(word.casefold() + "\n", encoding="utf-8")
        self.stage(f'    "text": "{word} is here."\n')
        result = self.scan("--staged")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny-list", result.stdout)


if __name__ == "__main__":
    unittest.main()

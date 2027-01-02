"""OS byte and Windows portability checks wired into check_hygiene.

Covers CRLF and bare CR in tracked text blobs, shlex.split without
posix=, the os_bytes_allow config list, the allow-crlf marker, Windows
script suffixes, and that byte-order marks stay reported once.
Planted bytes are assembled at runtime.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import check_hygiene as h  # noqa: E402
import os_bytes  # noqa: E402

SCRIPT = ROOT / "tools" / "check_hygiene.py"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "builder",
    "GIT_AUTHOR_EMAIL": "builder@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "builder",
    "GIT_COMMITTER_EMAIL": "builder@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}

CR = b"\r"
LF = b"\n"
CRLF = CR + LF


def kinds(findings) -> list[str]:
    return [item.kind for item in findings]


class LineEndingUnitTests(unittest.TestCase):
    def test_lf_only_is_clean(self):
        self.assertEqual(os_bytes.line_ending_findings("a.txt", b"one" + LF + b"two" + LF), [])

    def test_crlf_reports_first_line(self):
        data = b"one" + LF + b"two" + CRLF + b"three" + CRLF
        self.assertEqual(
            os_bytes.line_ending_findings("docs/a.md", data),
            [(os_bytes.CRLF_KIND, 2)],
        )

    def test_bare_cr_reports(self):
        data = b"one" + LF + b"two" + CR + b"three" + LF
        self.assertEqual(
            os_bytes.line_ending_findings("src/a.py", data),
            [(os_bytes.BARE_CR_KIND, 2)],
        )

    def test_crlf_and_bare_cr_both_report(self):
        data = b"a" + CRLF + b"b" + CR + b"c"
        self.assertEqual(
            kinds_only := [k for k, _ in os_bytes.line_ending_findings("x.txt", data)],
            [os_bytes.CRLF_KIND, os_bytes.BARE_CR_KIND],
        )
        self.assertEqual(len(kinds_only), 2)

    def test_binary_blob_skipped(self):
        data = b"\x89PNG" + b"\0\0" + CRLF
        self.assertEqual(os_bytes.line_ending_findings("img/logo.png", data), [])

    def test_windows_scripts_may_use_crlf(self):
        for name in ("setup.ps1", "run.BAT", "install.cmd", "mod.psm1"):
            self.assertEqual(os_bytes.line_ending_findings("scripts/" + name, b"echo hi" + CRLF), [], name)

    def test_marker_allows_intentional_fixture(self):
        data = b"# hygiene: allow-crlf" + CRLF + b"payload" + CRLF
        self.assertEqual(os_bytes.line_ending_findings("tests/fixtures/crlf.txt", data), [])

    def test_allow_list_prefix_and_exact(self):
        data = b"a" + CRLF
        self.assertEqual(os_bytes.line_ending_findings("models/v1/head.json", data, ("models",)), [])
        self.assertEqual(os_bytes.line_ending_findings("models/v1/head.json", data, ("models/v1/head.json",)), [])
        self.assertEqual(len(os_bytes.line_ending_findings("modelsx/head.json", data, ("models",))), 1)


class ShlexUnitTests(unittest.TestCase):
    def test_missing_posix_reported(self):
        src = b"import shlex\n\ndef f(s):\n    return shlex.split(s)\n"
        self.assertEqual(os_bytes.shlex_findings("src/a.py", src), [(os_bytes.SHLEX_KIND, 4)])

    def test_explicit_posix_ok(self):
        src = b"import shlex\na = shlex.split(s, posix=False)\nb = shlex.split(s, True, False)\nc = shlex.split(s, comments=True, posix=True)\n"
        self.assertEqual(os_bytes.shlex_findings("src/a.py", src), [])

    def test_alias_and_from_import(self):
        src = b"import shlex as sh\nfrom shlex import split as shsplit\nx = sh.split(s)\ny = shsplit(s)\n"
        self.assertEqual([line for _, line in os_bytes.shlex_findings("pkg/a.py", src)], [3, 4])

    def test_kwargs_splat_counts_as_passed(self):
        src = b"import shlex\nx = shlex.split(s, **opts)\n"
        self.assertEqual(os_bytes.shlex_findings("pkg/a.py", src), [])

    def test_other_split_not_flagged(self):
        src = b"def split(s):\n    return s\nx = split('a')\ny = 'a b'.split()\n"
        self.assertEqual(os_bytes.shlex_findings("pkg/a.py", src), [])

    def test_tests_are_checked_too(self):
        src = b"import shlex\nx = shlex.split(s)\n"
        self.assertEqual(len(os_bytes.shlex_findings("tests/test_a.py", src)), 1)

    def test_syntax_error_skipped(self):
        self.assertEqual(os_bytes.shlex_findings("tests/fixtures/broken.py", b"def (:\n"), [])

    def test_non_python_skipped(self):
        self.assertEqual(os_bytes.shlex_findings("README.md", b"import shlex\nshlex.split(s)\n"), [])


class AdvisoryTests(unittest.TestCase):
    def test_counts_text_opens_without_encoding(self):
        src = (
            b"from pathlib import Path\n"
            b"a = open(p)\n"
            b"b = open(p, 'rb')\n"
            b"c = open(p, encoding='utf-8')\n"
            b"d = Path(p).read_text()\n"
            b"e = Path(p).write_text(s, encoding='utf-8')\n"
            b"f = os.open(p, flags)\n"
        )
        got = os_bytes.scan_python_advisory("src/a.py", src)
        self.assertEqual([line for _, line in got], [2, 5])


class RepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("README.md", b"base\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args: str) -> str:
        env = dict(os.environ)
        env.update(_GIT_ENV)
        proc = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True, text=True, env=env, check=True,
        )
        return proc.stdout

    def write(self, rel: str, data: bytes) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def commit(self, message: str = "change") -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.repo), *args],
            capture_output=True, text=True,
        )

    def test_range_reports_crlf_and_strict_fails(self):
        self.write("docs/notes.md", b"one" + CRLF + b"two" + CRLF)
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("carriage-return line ending (CRLF) in git commit", proc.stdout)
        self.assertIn("docs/notes.md:1", proc.stdout)

    def test_range_reports_bare_cr(self):
        self.write("src/a.txt", b"one" + CR + b"two" + LF)
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("bare CR", proc.stdout)

    def test_range_reports_shlex_without_posix(self):
        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw)\n")
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("shlex.split without posix= in git commit", proc.stdout)
        self.assertIn("src/cli.py:2", proc.stdout)

    def test_range_allows_forward_fix_of_portability_findings(self):
        self.write("src/cli.py", b"import shlex" + CRLF + b"cmd = shlex.split(raw)" + CRLF)
        self.commit("introduce portability issues")
        before = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(before.returncode, 1, before.stdout + before.stderr)
        self.assertIn("shlex.split without posix=", before.stdout)
        self.assertIn("carriage-return line ending (CRLF)", before.stdout)

        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw)\n")
        self.commit("fix line endings only")
        partial = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(partial.returncode, 1, partial.stdout + partial.stderr)
        self.assertIn("shlex.split without posix=", partial.stdout)
        self.assertNotIn("carriage-return line ending", partial.stdout)

        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw, posix=1)\n")
        self.commit("fix command parsing")
        after = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)

    def test_forward_fix_keeps_historical_sensitive_findings(self):
        address = "historical data"
        self.write("src/cli.py", b"\xef\xbb\xbf" + ("import shlex\ncmd = shlex.split(raw)\n# " + address + "\n").encode())
        self.commit("introduce findings")
        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw, posix=1)\n")
        self.commit("fix findings")
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("byte-order mark in git commit", proc.stdout)
        self.assertIn("git commit", proc.stdout)
        self.assertNotIn("shlex.split without posix=", proc.stdout)

    def test_range_ignores_portability_findings_in_deleted_file(self):
        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw)\n")
        self.commit()
        (self.repo / "src/cli.py").unlink()
        self.commit("remove file")
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_clean_change_passes_strict(self):
        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw, posix=1)\n")
        self.write("docs/notes.md", b"one\ntwo\n")
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("no findings.", proc.stdout)

    def test_unchanged_crlf_file_not_in_range(self):
        self.write("models/head.json", b"{" + CRLF + b"}" + CRLF)
        self.commit("model")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("docs/new.md", b"new\n")
        self.commit()
        proc = self.run_cli("--base", base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_config_allow_list(self):
        self.write("ci/hygiene.toml", b'os_bytes_allow = ["models"]\n')
        self.write("models/head.json", b"{" + CRLF + b"}" + CRLF)
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_windows_script_crlf_passes(self):
        self.write("scripts/install.cmd", b"@echo off" + CRLF)
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_staged_reports_crlf(self):
        self.write("docs/notes.md", b"one" + CRLF)
        self.git("add", "-A")
        proc = self.run_cli("--staged", "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("carriage-return line ending (CRLF) in docs/notes.md:1", proc.stdout)

    def test_tree_reports_crlf_and_shlex(self):
        self.write("docs/notes.md", b"one" + CRLF)
        self.write("src/cli.py", b"import shlex\ncmd = shlex.split(raw)\n")
        self.git("add", "-A")
        proc = self.run_cli("--tree", "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("docs/notes.md:1", proc.stdout)
        self.assertIn("shlex.split without posix= in src/cli.py:2", proc.stdout)

    def test_tree_reads_line_endings_from_index_not_work_tree(self):
        # a Windows checkout or a text-mode write can put CRLF on disk only
        self.write("docs/disk.md", b"one" + LF)
        self.git("add", "-A")
        self.write("docs/disk.md", b"one" + CRLF)
        proc = self.run_cli("--tree", "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.write("docs/blob.md", b"one" + CRLF)
        self.git("add", "-A")
        self.write("docs/blob.md", b"one" + LF)
        proc = self.run_cli("--tree", "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("docs/blob.md:1", proc.stdout)

    def test_bom_still_reported_once(self):
        self.write("docs/bom.md", b"\xef\xbb\xbfhello\n")
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("byte-order mark"), 1, proc.stdout)

    def test_encoding_calls_are_not_blocking(self):
        self.write("src/io.py", b"from pathlib import path_type\nx = path_type(p).read_text()\ny = open(p).read()\n")
        self.commit()
        proc = self.run_cli("--base", self.base, "--strict")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()

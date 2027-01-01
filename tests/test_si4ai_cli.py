"""Tests for the si4ai CLI (card 1652): ship and validate from any directory.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
CLI = SRC / "si4ai_cli" / "cli.py"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RECEIPT_RE = re.compile(r"^tool=(ship|validate) version=(\S+) head_sha=([0-9a-f]{40}|none)$")

FAKE_TW = """#!{python}
import os, sys
args = sys.argv[1:]
if args and args[0] == "--":
    args = args[1:]
with open(os.environ["FAKE_TW_LOG"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
env = dict(os.environ, MILL_TW_WATCH="tw-fake")
os.execvpe(args[0], args, env)
"""

FAKE_HELPER = """#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_HELPER_LOG"
if [ -n "$FAKE_HELPER_FAIL" ]; then echo "helper failed" >&2; exit 3; fi
echo minted-token-for-test
"""

FAKE_GH = """#!{python}
import os, sys
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(("token-set" if os.environ.get("GH_TOKEN") else "token-missing") + "\\n")
sys.exit(0)
"""


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="si4ai-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.outside = self.tmp / "elsewhere"
        self.outside.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.tw_log = self.tmp / "tw.log"
        self.helper_log = self.tmp / "helper.log"
        self.gh_log = self.tmp / "gh.log"
        self._script("tw", FAKE_TW)
        self.helper = self._script("gh-app-token.sh", FAKE_HELPER)
        self._script("gh", FAKE_GH)

    def _script(self, name: str, body: str) -> Path:
        path = self.bin / name
        path.write_text(body.format(python=sys.executable), encoding="utf-8")
        path.chmod(0o755)
        return path

    def env(self, **extra: str | None) -> dict[str, str]:
        env = dict(os.environ)
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_APP_TOKEN_SCRIPT", "MILL_TW_WATCH",
                    "SI4AI_GH_APP_ROLE", "SI4AI_RECEIPT"):
            env.pop(key, None)
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["PYTHONPATH"] = str(SRC)
        env["FAKE_TW_LOG"] = str(self.tw_log)
        env["FAKE_HELPER_LOG"] = str(self.helper_log)
        env["FAKE_GH_LOG"] = str(self.gh_log)
        env["GH_APP_TOKEN_SCRIPT"] = str(self.helper)
        env["SI4AI_GH_APP_ROLE"] = "builder"
        env["AED_TELEMETRY_PATH"] = "off"
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def run_cli(self, *args: str, cwd: Path | None = None, **extra: str | None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "si4ai_cli", *args],
            cwd=str(cwd or self.outside),
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def receipts(self, proc: subprocess.CompletedProcess[str]) -> list[str]:
        return [ln for ln in proc.stderr.splitlines() if ln.startswith("tool=")]

    def tw_calls(self) -> list[str]:
        if not self.tw_log.exists():
            return []
        return self.tw_log.read_text(encoding="utf-8").splitlines()


class TestHelpFromAnywhere(CliCase):
    def test_ship_help_from_unrelated_directory(self) -> None:
        proc = self.run_cli("ship", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("release_ship.py", proc.stdout)
        self.assertIn("bump-pr", proc.stdout)
        self.assertNotIn("ModuleNotFoundError", proc.stderr)

    def test_validate_help_from_unrelated_directory(self) -> None:
        proc = self.run_cli("validate", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("preflight", proc.stdout)
        self.assertIn("post", proc.stdout)
        for sub, marker in (("preflight", "validator_preflight.py"), ("post", "validator_post.py")):
            sub_proc = self.run_cli("validate", sub, "--help")
            self.assertEqual(sub_proc.returncode, 0, sub_proc.stderr)
            self.assertIn(marker, sub_proc.stdout)
            self.assertNotIn("ModuleNotFoundError", sub_proc.stderr)

    def test_help_needs_no_token_and_no_tw(self) -> None:
        proc = self.run_cli("ship", "--help", GH_APP_TOKEN_SCRIPT=None, SI4AI_GH_APP_ROLE=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.tw_calls(), [])
        self.assertFalse(self.helper_log.exists())

    def test_top_level_help_lists_exactly_two_verbs(self) -> None:
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ship", proc.stdout)
        self.assertIn("validate", proc.stdout)
        self.assertNotIn("preflight", proc.stdout.split("validate", 1)[0])


class TestReceipt(CliCase):
    def test_receipt_has_tool_version_head_sha_only(self) -> None:
        for args, tool in ((("ship", "--help"), "ship"), (("validate", "post", "--help"), "validate")):
            proc = self.run_cli(*args)
            lines = self.receipts(proc)
            self.assertEqual(len(lines), 1, proc.stderr)
            match = RECEIPT_RE.match(lines[0])
            self.assertIsNotNone(match, lines[0])
            assert match is not None
            self.assertEqual(match.group(1), tool)
            self.assertEqual(len(lines[0].split()), 3)
            self.assertNotIn(str(self.tmp), lines[0])
            self.assertNotIn("/", lines[0])

    def test_receipt_head_sha_is_cwd_head(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        git = ["git", "-c", "user.name=desk", "-c", "user.email=desk@example.com"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "f.txt").write_text("x\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "f.txt"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        proc = self.run_cli("ship", "--help", cwd=repo)
        line = self.receipts(proc)[0]
        self.assertTrue(line.endswith("head_sha=" + head), line)
        self.assertTrue(SHA_RE.match(head))

@unittest.skipIf(os.name == "nt", "fake tw and shell helpers are POSIX")
class TestTwWrapping(CliCase):
    def test_wraps_in_tw_when_outside_tw(self) -> None:
        proc = self.run_cli("ship")
        self.assertEqual(proc.returncode, 2, proc.stderr)  # release_ship with no phase
        calls = self.tw_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("release_ship.py", calls[0])

    def test_does_not_wrap_again_inside_tw(self) -> None:
        proc = self.run_cli("ship", MILL_TW_WATCH="tw-outer")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.tw_calls(), [])

    def test_validate_post_runs_validator_post(self) -> None:
        proc = self.run_cli("validate", "post", MILL_TW_WATCH="tw-outer")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("--state", proc.stderr)

    def test_missing_tw_outside_tw_fails_loudly(self) -> None:
        (self.bin / "tw").unlink()
        env_path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                                   if p and not (Path(p) / "tw").exists())
        proc = self.run_cli("ship", PATH=str(self.bin) + os.pathsep + env_path)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("tw", proc.stderr)
        self.assertIn("MILL_TW_WATCH", proc.stderr)


@unittest.skipIf(os.name == "nt", "shell token helper scripts are POSIX")
class TestToken(CliCase):
    def test_existing_token_is_kept_and_helper_not_run(self) -> None:
        proc = self.run_cli("ship", GH_TOKEN="already-set")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(self.helper_log.exists())

    def test_mints_token_with_detected_role(self) -> None:
        proc = self.run_cli("ship")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.helper_log.read_text(encoding="utf-8").split(), ["builder"])
        self.assertNotIn("minted-token-for-test", proc.stdout + proc.stderr)

    def test_role_from_git_identity(self) -> None:
        repo = self.tmp / "ident"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "si4ai-release[bot]"], check=True)
        proc = self.run_cli("ship", cwd=repo, SI4AI_GH_APP_ROLE=None,
                            GIT_CONFIG_GLOBAL=str(self.tmp / "no-global"), HOME=str(self.tmp))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.helper_log.read_text(encoding="utf-8").split(), ["release"])

    def test_helper_failure_is_loud_and_actionable(self) -> None:
        proc = self.run_cli("ship", FAKE_HELPER_FAIL="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("GH_TOKEN", proc.stderr)
        self.assertIn("GH_APP_TOKEN_SCRIPT", proc.stderr)
        self.assertEqual(self.tw_calls(), [])

    def test_missing_helper_is_loud_and_actionable(self) -> None:
        proc = self.run_cli("ship", GH_APP_TOKEN_SCRIPT=str(self.tmp / "missing-helper.sh"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("GH_TOKEN", proc.stderr)
        self.assertIn("GH_APP_TOKEN_SCRIPT", proc.stderr)

    def test_unknown_role_is_loud_and_actionable(self) -> None:
        proc = self.run_cli("ship", SI4AI_GH_APP_ROLE=None,
                            GIT_CONFIG_GLOBAL=str(self.tmp / "no-global"), HOME=str(self.tmp))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("SI4AI_GH_APP_ROLE", proc.stderr)


class TestErrors(CliCase):
    def test_no_verb_is_loud(self) -> None:
        proc = self.run_cli()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ship", proc.stderr + proc.stdout)
        self.assertIn("validate", proc.stderr + proc.stdout)

    def test_unknown_verb_is_loud(self) -> None:
        for verb in ("preflight", "test", "bogus"):
            proc = self.run_cli(verb)
            self.assertEqual(proc.returncode, 2)
            self.assertIn(verb, proc.stderr)
            self.assertIn("ship", proc.stderr)

    def test_validate_without_step_is_loud(self) -> None:
        proc = self.run_cli("validate")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("preflight", proc.stderr)
        self.assertIn("post", proc.stderr)


class TestSize(unittest.TestCase):
    def test_cli_module_under_200_lines(self) -> None:
        lines = CLI.read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 200, f"cli.py has {len(lines)} lines")

    def test_cli_sources_are_ascii(self) -> None:
        for path in (ROOT / "src").rglob("*.py"):
            path.read_text(encoding="utf-8").encode("ascii")


if __name__ == "__main__":
    unittest.main()

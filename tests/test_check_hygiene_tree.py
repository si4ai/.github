"""check_hygiene tree scan, exclude, marks_allowed, deny-list and --selftest.

These options exist so a caller like md2xarticle can use the shared
scanner: a whole-tree scan, typographic marks allowed under a prefix,
a planted-fixture self-test, and an optional deny-list file. The
default range report used by this repo is unchanged.

Planted forms are assembled at runtime so this file does not itself
hold a complete email, home path, or credential shape.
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

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "builder",
    "GIT_AUTHOR_EMAIL": "builder@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "builder",
    "GIT_COMMITTER_EMAIL": "builder@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}

# Split so a range scan of this test file does not see a complete shape.
_AT = "@"
_BEGIN = "-----BEGIN "
_PRIV = "PRIVATE KEY-----"
_GHP = "ghp_"
_AKIA = "AKIA"
_PYPI = "pypi-AgE"
_SK = "sk-"
_SKPROJ = "sk-proj-"


def plant_text() -> str:
    email = "planted.finding" + _AT + "must-fail.biz"
    pem = _BEGIN + _PRIV + "\nPLANTED FIXTURE NOT A KEY\n-----END " + _PRIV
    return "\n".join(
        [
            "PLANTED HYGIENE FIXTURE. Not real credentials. Excluded from the normal scan.",
            "Each labelled form must be reported by --selftest. Labels starting with",
            '"clean " are near misses that must stay clean.',
            "",
            f"email: {email}",
            "",
            r"windows home: C:\Users" + r"\planted-user\secret.md",
            "",
            "posix home: /home/" + "planted-user/article.md",
            "",
            "macos home: /Users/" + "planted-user/article.md",
            "",
            r"wsl share: \\wsl$" + r"\Ubuntu\home\planted-user\article.md",
            "",
            r"wsl share forward slashes: //wsl$/" + "Ubuntu/home/planted-user/article.md",
            "",
            r"wsl localhost share: \\wsl.localhost" + r"\Ubuntu\home\planted-user\article.md",
            "",
            r"wsl localhost share forward slashes: //wsl.localhost/" + "Ubuntu/home/planted-user/article.md",
            "",
            "wsl mnt windows home: /mnt/c/Users/" + "planted-user/article.md",
            "",
            f"pem:\n{pem}",
            "",
            f"github token shape: {_GHP}PlantedFindingTokenNotReal000001",
            "",
            f"aws key shape: {_AKIA}0PLANTED0FIND001",
            "",
            f"pypi token shape: {_PYPI}IcHlwaS5vcmcPLANTED0FIXTURE0NOT0A0REAL0TOKEN0000000000000000",
            "",
            f"sk key shape: {_SK}PLANTED0FIXTURE0NOT0A0REAL0TOKEN0000000000000000",
            "",
            f"sk project key shape: {_SKPROJ}PLANTED0FIXTURE0NOT0A0REAL0TOKEN0000000000000000",
            "",
            "clean mnt placeholder: /mnt/c/Users/" + "<user>/article.md",
            "",
            "clean mnt other folder: /mnt/c/Program Files/app",
            "",
            "clean short sk: sk-abc123",
            "",
        ]
    )


def git(repo: Path, *args: str) -> str:
    env = dict(os.environ, **_GIT_ENV)
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def run_tool(root: Path, *argv: str, config: Path | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(ROOT / "tools" / "check_hygiene.py"), "--root", str(root), *argv]
    if config is not None:
        cmd.extend(["--config", str(config)])
    return subprocess.run(cmd, capture_output=True, text=True)


def write_cfg(repo: Path, text: str) -> Path:
    path = repo / "ci" / "hygiene.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_plant(root: Path) -> Path:
    dest = root / "tools" / "testdata" / "hygiene_plant.txt"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(plant_text(), encoding="utf-8")
    return dest


class Config(unittest.TestCase):
    def test_new_keys_load_and_a_bad_type_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cfg(
                root,
                'exclude = ["tools/testdata/hygiene_plant.txt"]\n'
                'marks_allowed = ["tests/snapshots/"]\n'
                'deny_list = "deny.txt"\n'
                'selftest_fixture = "tools/testdata/hygiene_plant.txt"\n',
            )
            cfg = h.load_hygiene_config(root)
            self.assertEqual(cfg.exclude, ("tools/testdata/hygiene_plant.txt",))
            self.assertEqual(cfg.marks_allowed, ("tests/snapshots/",))
            self.assertEqual(cfg.deny_list, "deny.txt")
            self.assertEqual(cfg.selftest_fixture, "tools/testdata/hygiene_plant.txt")
            write_cfg(root, "exclude = 1\n")
            with self.assertRaises(OSError):
                h.load_hygiene_config(root)


class Selftest(unittest.TestCase):
    def test_planted_forms_are_reported_and_near_misses_stay_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_plant(root)
            res = run_tool(root, "--selftest")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("15 planted forms reported", res.stdout)
            self.assertIn("3 near misses clean", res.stdout)

    def test_a_missing_fixture_exits_two(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = run_tool(Path(tmp), "--selftest")
            self.assertEqual(res.returncode, 2)
            self.assertIn("planted fixture missing", res.stderr)


class Tree(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "docs").mkdir()
        (self.root / "tests" / "snapshots").mkdir(parents=True)
        (self.root / "docs" / "note.md").write_text("plain text\n", encoding="utf-8")
        dash = "range 1" + chr(0x2013) + "2\n"
        (self.root / "docs" / "marks.md").write_text(dash, encoding="utf-8")
        (self.root / "tests" / "snapshots" / "out.html").write_text(dash, encoding="utf-8")
        write_plant(self.root)
        write_cfg(
            self.root,
            'exclude = ["tools/testdata/hygiene_plant.txt"]\n'
            'marks_allowed = ["tests/snapshots/"]\n',
        )

    def test_tree_scan_honours_exclude_and_marks_allowed(self) -> None:
        res = run_tool(self.root, "--tree", "--json", "--strict")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("typographic mark U+2013", res.stdout)
        self.assertIn("docs/marks.md", res.stdout)
        self.assertNotIn("out.html", res.stdout)
        self.assertNotIn("must-fail.biz", res.stdout)
        self.assertNotIn("hygiene_plant.txt", res.stdout)

    def test_deny_list_flags_a_word_and_a_missing_file_exits_two(self) -> None:
        (self.root / "docs" / "note.md").write_text("a forbiddenwidget here\n", encoding="utf-8")
        deny = self.root / "deny.txt"
        deny.write_text("# c\nforbiddenwidget\n", encoding="utf-8")
        res = run_tool(self.root, "--tree", "--deny-list", str(deny), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("deny-list", res.stdout)
        res = run_tool(self.root, "--tree", "--deny-list", str(self.root / "missing.txt"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("deny-list not found", res.stderr)

    def test_addresses_in_config_are_allowed(self) -> None:
        addr = "0.18." + "0.1"
        (self.root / "docs" / "note.md").write_text(
            "pin quickjs-ng==" + addr + " here\n", encoding="utf-8"
        )
        res = run_tool(self.root, "--tree", "--json", "--strict")
        self.assertIn("non-documentation address", res.stdout)
        write_cfg(
            self.root,
            'exclude = ["tools/testdata/hygiene_plant.txt"]\n'
            'marks_allowed = ["tests/snapshots/"]\n'
            'addresses = ["' + addr + '"]\n',
        )
        res = run_tool(self.root, "--tree", "--json")
        self.assertNotIn("non-documentation address", res.stdout, res.stdout)

    def test_tree_plus_base_also_scans_commit_messages(self) -> None:
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base\n\nRole: builder\n")
        base = git(self.root, "rev-parse", "HEAD")
        git(self.root, "commit", "--allow-empty", "-qm", "follow up\n\nSee The" + "Owner later\n")
        res = run_tool(self.root, "--tree", "--base", base, "--json", "--strict")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("personal name token", res.stdout)
        self.assertIn("git commit", res.stdout)


class Usage(unittest.TestCase):
    def test_base_is_required_unless_a_mode_flag_is_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = run_tool(Path(tmp))
            self.assertEqual(res.returncode, 2)
            self.assertIn("--base is required", res.stderr)


if __name__ == "__main__":
    unittest.main()

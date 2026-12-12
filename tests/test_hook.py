"""tools/hook.py and templates/githooks/hook: the shared pre-commit story.

hook.py picks the scanner from the caller's ci/hygiene.toml and checks the
repo named by --root. The shim fetches this repo at the sha the caller's
workflows pin, caches it under .git, and runs hook.py. The shim tests use a
local repo as the fetch source (SI4AI_SHARED_SOURCE), never the network.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TOOLS = REPO / "tools"
SHIM = REPO / "templates" / "githooks" / "hook"

# Built at runtime so this file stays clean under the scans.
EMAIL = "zorbin" + "@" + "corp-mail.co"
HOME_PATH = "/ho" + "me/zorbin/notes.txt"
sys.path.insert(0, str(TOOLS))

PIN_LINE = "    uses: si4ai/.github/.github/workflows/hygiene.yml@{sha}\n"


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "desk@users.noreply.github.com")
    git(path, "config", "user.name", "desk")
    return path


def commit_all(path: Path, msg: str = "seed") -> str:
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", msg)
    return git(path, "rev-parse", "HEAD").stdout.strip()


def run_hook(root: Path, hook: str, *extra: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    full.update(env or {})
    return subprocess.run(
        [sys.executable, str(TOOLS / "hook.py"), hook, *extra, "--root", str(root)],
        capture_output=True, text=True, env=full,
    )


@unittest.skipUnless(shutil.which("git"), "git not on PATH")
class HookDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = init_repo(Path(self.tmp.name) / "r")
        (self.repo / "base.md").write_text("Plain words about a desk.\n", encoding="utf-8")
        commit_all(self.repo)

    def config(self, text: str) -> None:
        (self.repo / "ci").mkdir(exist_ok=True)
        (self.repo / "ci" / "hygiene.toml").write_text(text, encoding="utf-8")

    def stage(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text, encoding="utf-8")
        git(self.repo, "add", name)

    def test_default_scanner_fails_a_staged_email_and_passes_a_clean_file(self) -> None:
        self.stage("a.txt", "mail " + EMAIL + "\n")
        bad = run_hook(self.repo, "pre-commit")
        self.assertEqual(bad.returncode, 1, bad.stderr)
        git(self.repo, "reset", "-q")
        self.stage("b.txt", "all clear here\n")
        self.assertEqual(run_hook(self.repo, "pre-commit").returncode, 0)

    def test_default_scanner_has_no_commit_message_scan(self) -> None:
        msg = self.repo / "msg.txt"
        msg.write_text("fix a thing " + EMAIL + "\n", encoding="utf-8")
        self.assertEqual(run_hook(self.repo, "commit-msg", str(msg)).returncode, 0)

    def test_pack_scanner_checks_staged_files_and_the_message(self) -> None:
        self.config('hook_scanner = "pack"\n')
        self.stage("a.txt", "see " + HOME_PATH + "\n")
        bad = run_hook(self.repo, "pre-commit")
        self.assertEqual(bad.returncode, 1, bad.stderr)
        self.assertIn("a.txt:1: home path with a login name", bad.stderr)
        git(self.repo, "reset", "-q")
        self.stage("b.txt", "all clear here\n")
        self.assertEqual(run_hook(self.repo, "pre-commit").returncode, 0)
        msg = self.repo / "msg.txt"
        msg.write_text("fix a thing " + EMAIL + "\n", encoding="utf-8")
        self.assertEqual(run_hook(self.repo, "commit-msg", str(msg)).returncode, 1)
        msg.write_text("fix a thing\n", encoding="utf-8")
        self.assertEqual(run_hook(self.repo, "commit-msg", str(msg)).returncode, 0)

    def test_unknown_scanner_and_bad_toml_fail_closed(self) -> None:
        self.config('hook_scanner = "other"\n')
        self.assertEqual(run_hook(self.repo, "pre-commit").returncode, 1)
        self.config("hook_scanner = [\n")
        self.assertEqual(run_hook(self.repo, "pre-commit").returncode, 1)

    def test_usage_errors(self) -> None:
        for argv in ([], ["pre-commit"], ["pre-commit", "--root"]):
            res = subprocess.run([sys.executable, str(TOOLS / "hook.py"), *argv], capture_output=True, text=True)
            self.assertEqual(res.returncode, 2, argv)
        self.assertEqual(run_hook(self.repo, "post-merge").returncode, 2)

    def test_the_root_names_the_repo_not_the_tools_folder(self) -> None:
        import check_pack  # noqa: PLC0415

        with unittest.mock.patch.dict(os.environ, {"SI4AI_CHECK_ROOT": str(self.repo)}):
            self.assertEqual(check_pack.mill_root(), self.repo.resolve())
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SI4AI_CHECK_ROOT", None)
            self.assertEqual(check_pack.mill_root(), REPO.resolve())


@unittest.skipUnless(shutil.which("git") and shutil.which("sh"), "git and sh needed")
class Shim(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.shared = init_repo(base / "shared")
        (self.shared / "tools").mkdir()
        (self.shared / "tools" / "hook.py").write_text(
            "import os, sys\nprint('ARGS', ' '.join(sys.argv[1:]))\nsys.exit(int(os.environ.get('STUB_EXIT', '0')))\n",
            encoding="utf-8",
        )
        self.sha = commit_all(self.shared)
        self.repo = init_repo(base / "caller")
        (self.repo / ".githooks").mkdir()
        for name in ("pre-commit", "commit-msg"):
            shutil.copy(SHIM, self.repo / ".githooks" / name)
        self.write_pin(PIN_LINE.format(sha=self.sha))
        commit_all(self.repo)

    def write_pin(self, text: str) -> None:
        wf = self.repo / ".github" / "workflows"
        wf.mkdir(parents=True, exist_ok=True)
        (wf / "ci.yml").write_text("jobs:\n  hygiene:\n" + text, encoding="utf-8")

    def run_shim(self, name: str = "pre-commit", *extra: str, source: Path | None = None, env: dict | None = None):
        full = dict(os.environ, SI4AI_SHARED_SOURCE=str(source or self.shared))
        full.update(env or {})
        return subprocess.run(
            ["sh", str(self.repo / ".githooks" / name), *extra],
            cwd=self.repo, capture_output=True, text=True, env=full,
        )

    def test_it_fetches_the_pinned_sha_once_and_runs_hook_py_with_the_hook_name(self) -> None:
        res = self.run_shim("pre-commit")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.split()[:2], ["ARGS", "pre-commit"])
        self.assertIn("--root", res.stdout)
        self.assertTrue((self.repo / ".git" / "si4ai-shared" / self.sha / "tools" / "hook.py").is_file())
        res = self.run_shim("commit-msg", "MSGFILE")
        self.assertEqual(res.stdout.split()[:3], ["ARGS", "commit-msg", "MSGFILE"])

    def test_the_cache_serves_an_offline_run(self) -> None:
        self.assertEqual(self.run_shim().returncode, 0)
        gone = Path(self.tmp.name) / "no-such-source"
        self.assertEqual(self.run_shim(source=gone).returncode, 0)

    def test_the_scanner_exit_code_is_the_hook_exit_code(self) -> None:
        self.assertEqual(self.run_shim(env={"STUB_EXIT": "1"}).returncode, 1)

    def test_no_cache_and_no_source_fails_closed(self) -> None:
        res = self.run_shim(source=Path(self.tmp.name) / "no-such-source")
        self.assertEqual(res.returncode, 1)
        self.assertIn("failing closed", res.stderr)
        self.assertFalse((self.repo / ".git" / "si4ai-shared" / self.sha).exists())

    def test_no_pin_or_two_pins_fail_closed(self) -> None:
        self.write_pin("    uses: actions/checkout@" + "a" * 40 + "\n")
        self.assertEqual(self.run_shim().returncode, 1)
        self.write_pin(PIN_LINE.format(sha=self.sha) + PIN_LINE.format(sha="b" * 40))
        res = self.run_shim()
        self.assertEqual(res.returncode, 1)
        self.assertIn("more than one", res.stderr)

    def test_the_real_tools_scan_a_staged_file_through_the_shim(self) -> None:
        shutil.copytree(TOOLS, self.shared / "tools", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.sha = commit_all(self.shared, "real tools")
        self.write_pin(PIN_LINE.format(sha=self.sha))
        (self.repo / "bad.txt").write_text("mail " + EMAIL + "\n", encoding="utf-8")
        git(self.repo, "add", "bad.txt")
        env = {"PYTHONDONTWRITEBYTECODE": "1"}
        self.assertEqual(self.run_shim(env=env).returncode, 1)
        git(self.repo, "reset", "-q")
        (self.repo / "ok.txt").write_text("all clear here\n", encoding="utf-8")
        git(self.repo, "add", "ok.txt")
        self.assertEqual(self.run_shim(env=env).returncode, 0)

    def test_a_real_commit_on_a_cold_cache_fills_the_cache_and_commits(self) -> None:
        # git commit exports a relative GIT_INDEX_FILE (.git/index); the shim's
        # checkout must not resolve it against its own temporary work tree.
        shutil.copytree(TOOLS, self.shared / "tools", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.sha = commit_all(self.shared, "real tools")
        self.write_pin(PIN_LINE.format(sha=self.sha))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "pin", "--no-verify")
        git(self.repo, "config", "core.hooksPath", ".githooks")
        cache = self.repo / ".git" / "si4ai-shared"
        shutil.rmtree(cache, ignore_errors=True)
        (self.repo / "ok.txt").write_text("all clear here\n", encoding="utf-8")
        git(self.repo, "add", "ok.txt")
        env = dict(os.environ, SI4AI_SHARED_SOURCE=str(self.shared), PYTHONDONTWRITEBYTECODE="1")
        res = subprocess.run(["git", "commit", "-q", "-m", "cold cache"], cwd=self.repo,
                             capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("failing closed", res.stderr)
        self.assertTrue((cache / self.sha / "tools" / "hook.py").is_file())
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s").stdout.strip(), "cold cache")


if __name__ == "__main__":
    unittest.main()

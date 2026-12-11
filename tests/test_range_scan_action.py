"""actions/range-scan: the composite action's script runs a shared tool over the event's range.

The action.yml run block is read from the file and run with bash in a temp
git repo with the event variables set, so the shipped text is what is tested.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ACTION = REPO / "actions" / "range-scan" / "action.yml"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "builder",
    "GIT_AUTHOR_EMAIL": "builder@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "builder",
    "GIT_COMMITTER_EMAIL": "builder@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def run_block() -> str:
    """The text under the step's `run: |`, dedented."""
    lines = ACTION.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "run: |") + 1
    body = []
    for ln in lines[start:]:
        if ln.strip() and not ln.startswith(" " * 8):
            break
        body.append(ln[8:] if ln.strip() else "")
    return "\n".join(body) + "\n"


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, **_GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


class ShippedText(unittest.TestCase):
    def test_no_expression_reaches_the_shell(self) -> None:
        self.assertNotIn("${{", run_block())

    def test_every_event_value_comes_in_through_env(self) -> None:
        text = ACTION.read_text(encoding="utf-8")
        for name in ("SCRIPT", "ARGS", "ACTION_PATH", "EVENT_NAME", "PR_BASE", "PR_HEAD", "MQ_BASE", "MQ_HEAD", "PUSH_BEFORE", "PUSH_SHA"):
            self.assertIn(f"        {name}: ${{{{", text, name)


def find_bash() -> str | None:
    """The bash GitHub runs `shell: bash` with.

    On Windows that is Git Bash. A plain `bash` on PATH can be
    the System32 bash.exe, the WSL launcher, which fails when no distro
    is installed, so look next to git (under Git/cmd or Git/mingw64/bin)
    and in the default Git install folders, and
    never pick a bash under System32 or SysWOW64.
    """
    if os.name != "nt":
        return shutil.which("bash")
    candidates: list[Path] = []
    git_exe = shutil.which("git")
    if git_exe:
        root = Path(git_exe).resolve().parent.parent
        candidates += [root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"]
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            candidates += [Path(base) / "Git" / "bin" / "bash.exe", Path(base) / "Programs" / "Git" / "bin" / "bash.exe"]
    for c in candidates:
        if c.is_file():
            return str(c)
    found = shutil.which("bash")
    if found and {"system32", "syswow64"} & {part.lower() for part in Path(found).parts}:
        return None
    return found


BASH = find_bash()


@unittest.skipUnless(shutil.which("git") and BASH, "git and bash needed")
class Run(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        # action_path/../../tools/<script>: a fake shared repo with a probe script.
        self.shared = base / "shared"
        (self.shared / "actions" / "range-scan").mkdir(parents=True)
        (self.shared / "tools").mkdir()
        (self.shared / "tools" / "probe.py").write_text(
            "import sys\nprint('PROBE', ' '.join(sys.argv[1:]))\nsys.exit(3 if 'FAIL' in sys.argv else 0)\n",
            encoding="utf-8",
        )
        self.repo = base / "caller"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "one")
        self.first = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "two")
        self.second = git(self.repo, "rev-parse", "HEAD")

    def run_action(self, script: str = "probe.py", args: str = "", **event: str):
        env = dict(os.environ, **_GIT_ENV)
        env.update(
            SCRIPT=script, ARGS=args, ACTION_PATH=str(self.shared / "actions" / "range-scan"),
            EVENT_NAME="", PR_BASE="", PR_HEAD="", MQ_BASE="", MQ_HEAD="", PUSH_BEFORE="", PUSH_SHA=self.second,
        )
        env.update(event)
        return subprocess.run([BASH, "-c", run_block()], cwd=self.repo, capture_output=True, text=True, env=env)

    def test_pull_request_scans_merge_base_to_head(self) -> None:
        res = self.run_action(EVENT_NAME="pull_request", PR_BASE=self.first, PR_HEAD=self.second)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"PROBE --base {self.first} --head {self.second}", res.stdout)

    def test_push_scans_before_to_sha(self) -> None:
        res = self.run_action(EVENT_NAME="push", PUSH_BEFORE=self.first)
        self.assertIn(f"--base {self.first} --head {self.second}", res.stdout)

    def test_merge_group_scans_its_base_to_head(self) -> None:
        res = self.run_action(EVENT_NAME="merge_group", MQ_BASE=self.first, MQ_HEAD=self.second)
        self.assertIn(f"--base {self.first} --head {self.second}", res.stdout)

    def test_an_unusable_base_scans_the_last_commit_against_its_parent(self) -> None:
        res = self.run_action(EVENT_NAME="push", PUSH_BEFORE="0" * 40)
        self.assertIn(f"--base {self.first} --head {self.second}", res.stdout)

    def test_a_root_commit_has_nothing_to_compare(self) -> None:
        res = self.run_action(EVENT_NAME="push", PUSH_BEFORE="0" * 40, PUSH_SHA=self.first)
        self.assertEqual(res.returncode, 0)
        self.assertIn("nothing to compare", res.stdout)
        self.assertNotIn("PROBE", res.stdout)

    def test_args_are_passed_and_the_script_exit_code_is_the_step_exit_code(self) -> None:
        res = self.run_action(args="--strict FAIL", EVENT_NAME="push", PUSH_BEFORE=self.first)
        self.assertEqual(res.returncode, 3)
        self.assertIn("--strict FAIL", res.stdout)

    def test_a_bad_or_missing_script_is_a_usage_error(self) -> None:
        for script in ("", "../x.py", "a b.py", "missing.py"):
            with self.subTest(script):
                res = self.run_action(script=script, EVENT_NAME="push", PUSH_BEFORE=self.first)
                self.assertEqual(res.returncode, 2)


if __name__ == "__main__":
    unittest.main()

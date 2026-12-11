"""Fixture checks for tools/release_pass_gate.py, the PyPI publish gate.

Run: python3 -m unittest discover -s tests -v

Real git repositories in a temp folder, a fake status API, no network. A tag
is covered by a Validator Pass at its own sha, or at an ancestor when every
changed file is a changelog file or differs only by the old release version
replaced with the new one (line by line, no line added or removed).
"""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import release_pass_gate as gate  # noqa: E402
import reuse_pass as rp  # noqa: E402

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "builder",
    "GIT_AUTHOR_EMAIL": "builder@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "builder",
    "GIT_COMMITTER_EMAIL": "builder@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
REPO = "si4ai/example"
APP = {"login": "si4ai-validator[bot]", "type": "Bot"}
PERSON = {"login": "someone", "type": "User"}

PYPROJECT = '[project]\nname = "demo"\nversion = "{v}"\ndescription = "demo"\n\n[tool.other]\nversion = "9.9.9"\n'
DYNAMIC = (
    '[project]\nname = "demo"\ndynamic = ["version"]\n\n'
    '[tool.setuptools.dynamic]\nversion = { attr = "demo.__version__" }\n'
)
INIT = '"""demo."""\n\n__version__ = "{v}"\n\n\ndef run():\n    return 1\n'
GUIDE = "# guide\n\ninstall with pip install demo=={v}\n\nrun demo to start\n"


def st(sid, state="success", creator=APP, context="validator"):
    return {"id": sid, "context": context, "state": state, "creator": creator, "created_at": "2026-12-10T10:00:%02dZ" % sid}


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        env = dict(os.environ, **_GIT_ENV)
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, files: dict[str, str | None], msg: str = "c") -> str:
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def run_git(self, *args: str) -> bytes:
        return gate.run_git(str(self.root), *args)


class Fixture(unittest.TestCase):
    dynamic = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Repo(Path(self._tmp.name))
        base = {"docs/guide.md": GUIDE.format(v="0.8.21"), "CHANGELOG.md": "# changelog\n", "src/demo.py": "x = 1\n"}
        if self.dynamic:
            base["pyproject.toml"] = DYNAMIC
            base["src/demo/__init__.py"] = INIT.format(v="0.8.21")
        else:
            base["pyproject.toml"] = PYPROJECT.format(v="0.8.21")
        self.passed = self.repo.commit(base, "base")
        self.statuses: dict[str, list] = {self.passed: [st(1)]}

    def fetch(self, path: str):
        if "/statuses" in path:
            return self.statuses.get(path.split("/commits/")[1].split("/")[0], [])
        raise AssertionError(path)

    def check(self, tag: str, name: str = "", files: str = "auto", limit: int = 50) -> tuple[str, list[str]]:
        lines: list[str] = []
        got = gate.evaluate(self.repo.run_git, self.fetch, REPO, tag, name, files, limit, lines.append)
        self.log = "\n".join(lines)
        return got

    def refused(self, tag: str, **kw) -> str:
        with self.assertRaises(gate.GateError) as cm:
            self.check(tag, **kw)
        return str(cm.exception)

    def bump(self, v: str, extra: dict | None = None) -> str:
        files: dict[str, str | None] = {"CHANGELOG.md": "# changelog\n\n%s\n" % v, "docs/guide.md": GUIDE.format(v=v)}
        files["src/demo/__init__.py" if self.dynamic else "pyproject.toml"] = (INIT if self.dynamic else PYPROJECT).format(v=v)
        files.update(extra or {})
        return self.repo.commit(files, "bump")


class CarryCases(Fixture):
    def test_the_exact_sha_with_a_pass_passes(self):
        tag = self.repo.commit({"src/demo.py": "x = 2\n"})
        self.statuses[tag] = [st(2)]
        self.assertEqual(self.check(tag), (tag, []))
        self.assertIn("same commit", self.log)

    def test_a_docs_pin_and_the_changelog_carry_with_the_version_line(self):
        tag = self.bump("0.8.22")
        passed, files = self.check(tag, "v0.8.22")
        self.assertEqual(passed, self.passed)
        self.assertEqual(sorted(files), ["CHANGELOG.md", "docs/guide.md", "pyproject.toml"])
        self.assertIn("version swap only (0.8.21 to 0.8.22)", self.log)
        self.assertIn(self.passed, self.log)

    def test_only_the_version_line_of_pyproject(self):
        tag = self.repo.commit({"pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.assertEqual(self.check(tag), (self.passed, ["pyproject.toml"]))

    def test_only_the_changelog(self):
        tag = self.repo.commit({"CHANGELOG.md": "# changelog\n\nmore\n", "changelog.d/1.md": "a note\n"})
        self.assertEqual(sorted(self.check(tag)[1]), ["CHANGELOG.md", "changelog.d/1.md"])

    def test_a_doc_pin_only_change_passes(self):
        tag = self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.22"), "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.assertEqual(self.check(tag)[0], self.passed)

    def test_an_rc_to_final_swap_carries(self):
        rc = self.bump("0.8.23rc1")
        self.statuses[rc] = [st(2)]
        final = self.bump("0.8.23")
        self.assertEqual(self.check(final, "v0.8.23")[0], rc)

    def test_the_nearest_pass_is_used(self):
        mid = self.repo.commit({"CHANGELOG.md": "# changelog\n\nmid\n"})
        self.statuses[mid] = [st(2)]
        tag = self.repo.commit({"CHANGELOG.md": "# changelog\n\ntag\n"})
        self.assertEqual(self.check(tag)[0], mid)

    def test_an_rc_tag_on_a_release_branch(self):
        self.repo.git("checkout", "-q", "-b", "release/0.8.23")
        tag = self.bump("0.8.23rc1")
        passed, _ = self.check(tag, "v0.8.23rc1")
        self.assertEqual(passed, self.passed)
        self.assertIn("pre-release (release branch)", self.log)

    def test_a_final_tag_names_main(self):
        self.check(self.bump("0.8.22"), "v0.8.22")
        self.assertIn("release (main)", self.log)


class NotCovered(Fixture):
    def test_no_pass_at_all_fails(self):
        self.statuses.clear()
        self.assertIn("no Validator Pass covers", self.refused(self.bump("0.8.22")))

    def test_a_code_change_fails(self):
        tag = self.bump("0.8.22", {"src/demo.py": "x = 2\n"})
        self.assertIn("no Validator Pass covers", self.refused(tag))
        self.assertIn("src/demo.py: line 1 changes more than the version", self.logged(tag))

    def logged(self, tag: str) -> str:
        lines: list[str] = []
        try:
            gate.evaluate(self.repo.run_git, self.fetch, REPO, tag, "", "auto", 50, lines.append)
        except gate.GateError:
            pass
        return "\n".join(lines)

    def test_a_long_refusal_list_is_capped_in_the_log_with_its_count(self):
        tag = self.repo.commit({"src/f%02d.py" % i: "x = 1\n" for i in range(30)})
        log = self.logged(tag)
        self.assertEqual(log.count("file added or removed"), gate.LOG_REFUSED)
        self.assertIn("... and 5 more file(s) not allowed", log)

    def test_a_pyproject_change_beyond_the_version_fails(self):
        tag = self.repo.commit({"pyproject.toml": PYPROJECT.format(v="0.8.22").replace('description = "demo"', 'description = "other"')})
        self.assertIn("pyproject.toml: line 4 changes more than the version", self.logged(tag))
        self.refused(tag)

    def test_a_version_line_outside_the_version_swap_fails(self):
        tag = self.repo.commit({"pyproject.toml": PYPROJECT.format(v="0.8.22").replace('version = "9.9.9"', 'version = "9.9.10"')})
        self.refused(tag)

    def test_a_doc_wording_change_fails(self):
        tag = self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.21").replace("run demo", "launch demo"), "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.assertIn("docs/guide.md: line 5 changes more than the version", self.logged(tag))
        self.refused(tag)

    def test_a_doc_wording_change_with_a_pin_on_the_same_line_fails(self):
        tag = self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.22").replace("install with", "setup with"), "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.refused(tag)

    def test_a_doc_wording_change_alone_fails_even_without_a_bump(self):
        self.refused(self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.21") + "more\n"}))

    def test_an_added_line_fails(self):
        self.refused(self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.22") + "\n", "pyproject.toml": PYPROJECT.format(v="0.8.22")}))

    def test_a_pin_to_some_other_version_fails(self):
        tag = self.repo.commit({"docs/guide.md": GUIDE.format(v="0.7.0"), "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.refused(tag)

    def test_a_longer_version_is_not_a_swap(self):
        tag = self.repo.commit({"docs/guide.md": "# guide\n\ninstall with pip install demo==0.8.210\n\nrun demo to start\n", "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.refused(tag)

    def test_an_added_or_removed_file_fails(self):
        self.refused(self.repo.commit({"docs/new.md": "new\n"}))
        self.refused(self.repo.commit({"docs/guide.md": None}))

    def test_a_new_skill_file_fails_even_with_the_new_version_in_it(self):
        tag = self.repo.commit({"skills/a.md": "use demo 0.8.22 well\n", "pyproject.toml": PYPROJECT.format(v="0.8.22")})
        self.refused(tag)

    def test_an_unreadable_or_unchanged_version_allows_the_changelog_only(self):
        tag = self.repo.commit({"docs/guide.md": GUIDE.format(v="0.8.22")})
        self.assertIn("no version swap", self.logged(tag))
        self.refused(tag)

    def test_a_symlink_never_counts(self):
        try:
            os.symlink("CHANGELOG.md", self.repo.root / "link.md")
        except (OSError, NotImplementedError):
            self.skipTest("no symlinks here")
        self.refused(self.repo.commit({}))

    def test_a_changelog_look_alike_is_code(self):
        self.refused(self.repo.commit({"tools/CHANGELOG.md": "x\n"}))
        self.refused(self.repo.commit({"CHANGELOG.py": "x = 1\n"}))

    def test_a_newer_failure_on_the_passed_sha_means_no_pass(self):
        self.statuses[self.passed] = [st(1), st(2, "failure")]
        self.assertIn("newest Validator verdict is failure", self.logged(self.bump("0.8.22")))
        self.refused(self.bump("0.8.23"))

    def test_a_status_from_a_person_is_not_a_pass(self):
        self.statuses[self.passed] = [st(1, creator=PERSON)]
        self.refused(self.bump("0.8.22"))

    def test_the_walk_stops_at_the_limit(self):
        for i in range(3):
            self.repo.commit({"CHANGELOG.md": "# changelog\n%d\n" % i})
        tag = self.bump("0.8.22")
        self.refused(tag, limit=2)
        self.assertEqual(self.check(tag, limit=10)[0], self.passed)

    def test_a_bad_tag_name_or_sha_fails(self):
        tag = self.bump("0.8.22")
        self.refused(tag, name="v0.8.22-dev")
        self.refused(tag, name="main")
        with self.assertRaises(gate.GateError):
            self.check("abc")
        with self.assertRaises(gate.GateError):
            self.check("1" * 40)


class InitVersion(Fixture):
    dynamic = True

    def test_an_init_with_another_change_fails(self):
        tag = self.repo.commit({"src/demo/__init__.py": INIT.format(v="0.8.22").replace("return 1", "return 2")})
        self.assertIn("src/demo/__init__.py: line 7 changes more than the version", self.logged(tag))
        self.refused(tag)

    def test_an_init_version_line_only_carries(self):
        tag = self.repo.commit({"src/demo/__init__.py": INIT.format(v="0.8.22")})
        self.assertEqual(self.check(tag), (self.passed, ["src/demo/__init__.py"]))

    def test_an_init_version_line_only_carries_with_the_bump(self):
        tag = self.bump("0.8.22")
        self.assertEqual(self.check(tag)[0], self.passed)

    def test_an_init_that_changes_the_version_and_adds_a_line_fails(self):
        self.refused(self.repo.commit({"src/demo/__init__.py": INIT.format(v="0.8.22") + "extra = 1\n"}))

    def test_a_pyproject_change_in_a_dynamic_repo_fails(self):
        self.refused(self.repo.commit({"pyproject.toml": DYNAMIC.replace('name = "demo"', 'name = "demo2"'), "src/demo/__init__.py": INIT.format(v="0.8.22")}))

    def logged(self, tag: str) -> str:
        return NotCovered.logged(self, tag)


class Cli(Fixture):
    def run_main(self, tag: str, fetch=None, extra: dict | None = None) -> tuple[int, str, str]:
        out_file = Path(self._tmp.name) / "out.txt"
        env = {"GITHUB_REPOSITORY": REPO, "TAG_SHA": tag, "TAG_NAME": "v0.8.22", "GH_TOKEN": "x",
               "REPO_DIR": str(self.repo.root), "GITHUB_OUTPUT": str(out_file)}
        env.update(extra or {})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = gate.main(env, fetch or self.fetch)
        return code, buf.getvalue(), out_file.read_text() if out_file.exists() else ""

    def test_the_log_and_outputs_name_the_passed_sha(self):
        code, log, outputs = self.run_main(self.bump("0.8.22"))
        self.assertEqual(code, 0)
        self.assertIn("Validator Pass at %s covers" % self.passed, log)
        self.assertIn("passed=true", outputs)
        self.assertIn("passed_sha=%s" % self.passed, outputs)
        self.assertIn("exact=false", outputs)

    def test_a_failure_exits_one(self):
        code, log, outputs = self.run_main(self.bump("0.8.22", {"src/demo.py": "y = 1\n"}))
        self.assertEqual(code, 1)
        self.assertIn("FAIL", log)
        self.assertIn("passed=false", outputs)

    def test_a_rate_limit_fails_red_with_its_reset_time(self):
        def limited(path):
            raise rp.RateLimited("GitHub API rate limit, resets at 10:00:00 UTC (in 60s), 02:00:00 PT (status 403)")

        code, log, _ = self.run_main(self.bump("0.8.22"), fetch=limited)
        self.assertEqual(code, 1)
        self.assertIn("resets at 10:00:00 UTC", log)

    def test_an_api_error_fails_closed(self):
        def broken(path):
            raise rp.ApiError("GitHub API error: status 500")

        self.assertEqual(self.run_main(self.bump("0.8.22"), fetch=broken)[0], 1)

    def test_a_tag_sha_outside_the_checkout_fails_closed(self):
        self.assertEqual(self.run_main("2" * 40)[0], 1)

    def test_missing_inputs_exit_two(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main({}, self.fetch), 2)

    def test_version_files_override_and_none(self):
        tag = self.bump("0.8.22")
        self.assertEqual(self.run_main(tag, extra={"VERSION_FILES": "pyproject.toml"})[0], 0)
        self.assertEqual(self.run_main(tag, extra={"VERSION_FILES": "none"})[0], 1)
        self.assertEqual(self.run_main(tag, extra={"VERSION_FILES": "../x.py"})[0], 1)


class VersionSource(Fixture):
    def test_literal_project_version(self):
        self.assertEqual(gate.detect_version_files(self.repo.run_git, "HEAD"), ("pyproject.toml",))

    def test_dynamic_attr_names_the_package_init(self):
        self.dynamic = True
        self.setUp()
        self.assertEqual(gate.detect_version_files(self.repo.run_git, "HEAD"), ("src/demo/__init__.py",))

    def test_no_pyproject_means_no_version_file(self):
        self.repo.commit({"pyproject.toml": None})
        self.assertEqual(gate.detect_version_files(self.repo.run_git, "HEAD"), ())

    def test_a_version_pin_with_a_v_prefix_swaps(self):
        self.assertEqual(gate.swap_version("tag v0.8.21 here", "0.8.21", "0.8.22"), "tag v0.8.22 here")
        self.assertEqual(gate.swap_version("a0.8.21 10.8.21 0.8.210", "0.8.21", "0.8.22"), "a0.8.21 10.8.21 0.8.210")


if __name__ == "__main__":
    unittest.main()

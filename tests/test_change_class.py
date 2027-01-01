"""Pin-only classification, pin consistency, docs/spin narrowing, template checks."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import change_class as cc  # noqa: E402
import check_pins  # noqa: E402
import gate_plan as gp  # noqa: E402

A = "a" * 40
B = "b" * 40


def git(d: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=ci@example.com", "-c", "user.name=ci", *args],
        cwd=d, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(d: Path, msg: str) -> str:
    git(d, "add", "-A")
    git(d, "commit", "-q", "-m", msg)
    return git(d, "rev-parse", "HEAD")


def workflow(pin: str, extra: str = "") -> str:
    return (
        "jobs:\n"
        "  pack:\n"
        f"    uses: si4ai/.github/.github/workflows/pack.yml@{pin}\n"
        "  select:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "        with:\n"
        "          repository: si4ai/.github\n"
        f"          ref: {pin}\n"
        + extra
    )


class PinRepo(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        git(self.d, "init", "-q")
        (self.d / ".github" / "workflows").mkdir(parents=True)
        (self.d / "src").mkdir()
        (self.d / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.td.cleanup()

    def wf(self, name: str, text: str) -> None:
        (self.d / ".github" / "workflows" / name).write_text(text, encoding="utf-8")


class TestPinConsistency(PinRepo):
    def test_matching_pins_pass(self) -> None:
        self.wf("ci.yml", workflow(A))
        self.wf("release.yml", f"    uses: si4ai/.github/actions/publish-pypi@{A}\n")
        problems, pin = check_pins.check(self.d)
        self.assertEqual(problems, [])
        self.assertEqual(pin, A)
        self.assertEqual(check_pins.main(["--root", str(self.d)]), 0)

    def test_mismatched_pins_fail(self) -> None:
        self.wf("ci.yml", workflow(A))
        self.wf("release.yml", f"    uses: si4ai/.github/.github/workflows/release_build.yml@{B}\n")
        problems, _ = check_pins.check(self.d)
        self.assertTrue(any("disagree" in p for p in problems), problems)
        self.assertEqual(check_pins.main(["--root", str(self.d)]), 1)

    def test_floating_main_fails(self) -> None:
        self.wf("ci.yml", workflow(A).replace(f"pack.yml@{A}", "pack.yml@main"))
        problems, _ = check_pins.check(self.d)
        self.assertTrue(any("'main'" in p for p in problems), problems)

    def test_checkout_without_ref_is_floating(self) -> None:
        self.wf("ci.yml", "      - uses: actions/checkout@x\n        with:\n          repository: si4ai/.github\n          path: .si4ai-github\n")
        problems, _ = check_pins.check(self.d)
        self.assertTrue(any("default branch" in p for p in problems), problems)

    def test_pin_file_must_agree(self) -> None:
        self.wf("ci.yml", workflow(A))
        (self.d / ".github" / "si4ai-pin").write_text(B + "\n", encoding="utf-8")
        problems, _ = check_pins.check(self.d)
        self.assertTrue(any("disagree" in p for p in problems), problems)

    def test_comments_and_other_actions_are_ignored(self) -> None:
        self.wf("ci.yml", workflow(A, "# uses: si4ai/.github/x@main in prose\n"))
        self.assertEqual(check_pins.check(self.d)[0], [])


class TestPinOnlyClassification(PinRepo):
    def shared(self, files_first: dict[str, str], files_second: dict[str, str]) -> tuple[str, str]:
        s = self.d / ".si4ai-github"
        s.mkdir()
        git(s, "init", "-q")
        for rel, text in files_first.items():
            (s / rel).parent.mkdir(parents=True, exist_ok=True)
            (s / rel).write_text(text, encoding="utf-8")
        old = commit(s, "old")
        for rel, text in files_second.items():
            (s / rel).parent.mkdir(parents=True, exist_ok=True)
            (s / rel).write_text(text, encoding="utf-8")
        new = commit(s, "new")
        return old, new

    def bump(self, first: dict[str, str], second: dict[str, str], extra_change: bool = False) -> dict:
        old, new = self.shared(first, second)
        self.wf("ci.yml", workflow(old))
        base = commit(self.d, "base")
        self.wf("ci.yml", workflow(new))
        if extra_change:
            (self.d / "src" / "a.py").write_text("X = 2\n", encoding="utf-8")
        head = commit(self.d, "bump")
        changed = git(self.d, "diff", "--name-only", base, head).splitlines()
        res = gp.select_for_changes(changed, self.d)
        env = {"EVENT_NAME": "pull_request", "PR_BASE": base, "PR_HEAD": head}
        return cc.apply_narrowing(res, changed, self.d, env, {})

    def test_publish_only_pin_bump_needs_only_workflow_lint(self) -> None:
        out = self.bump(
            {"actions/publish-pypi/action.yml": "a\n", "tools/gate_plan.py": "x\n"},
            {"actions/publish-pypi/action.yml": "b\n"},
        )
        self.assertEqual(out["change_class"], "pin-publish")
        self.assertEqual(out["pytest_mode"], "none")
        self.assertEqual(out["flags"].get("pytest"), "false")
        self.assertEqual(out["flags"].get("pack"), "false")
        self.assertEqual(out["flags"].get("codeql_actions"), "false")
        self.assertEqual(out["flags"]["actionlint"], "true")

    def test_runner_only_pin_bump_runs_pytest_smoke(self) -> None:
        out = self.bump({"tools/run_os_pytest.py": "a\n"}, {"tools/run_os_pytest.py": "b\n"})
        self.assertEqual(out["change_class"], "pin-runner")
        self.assertEqual(out["pytest_mode"], "smoke")
        self.assertEqual(out["flags"]["pytest"], "true")
        self.assertEqual(out["flags"].get("codeql_python"), "false")

    def test_unknown_shared_change_keeps_broader_plan(self) -> None:
        out = self.bump({"tools/gate_plan.py": "a\n"}, {"tools/gate_plan.py": "b\n"})
        self.assertEqual(out["change_class"], "pin-broad")

    def test_unavailable_shared_commits_fall_back_broad(self) -> None:
        cls, _, reason = cc.classify_shared(None, A, B)
        self.assertEqual(cls, "broad")
        self.assertIn("no local", reason)

    def test_workflow_edit_beyond_pins_is_not_pin_only(self) -> None:
        self.wf("ci.yml", workflow(A))
        base = commit(self.d, "base")
        self.wf("ci.yml", workflow(B, "  extra:\n    runs-on: ubuntu-24.04\n"))
        head = commit(self.d, "edit")
        self.assertIsNone(cc.pin_only_change(self.d, base, head, [".github/workflows/ci.yml"]))

    def test_pin_bump_with_code_change_is_not_pin_only(self) -> None:
        out = self.bump(
            {"tools/gate_plan.py": "a\n"},
            {"actions/publish-pypi/action.yml": "b\n"},
            extra_change=True,
        )
        self.assertEqual(out["change_class"], "paths")

    def test_pin_file_bump_is_detected(self) -> None:
        old, new = self.shared({"actions/publish-pypi/a.yml": "a\n"}, {"actions/publish-pypi/a.yml": "b\n"})
        (self.d / ".github" / "si4ai-pin").write_text(old + "\n", encoding="utf-8")
        base = commit(self.d, "base")
        (self.d / ".github" / "si4ai-pin").write_text(new + "\n", encoding="utf-8")
        head = commit(self.d, "bump")
        self.assertEqual(cc.pin_only_change(self.d, base, head, [".github/si4ai-pin"]), (old, new))


class TestDocsAndSpinNarrowing(unittest.TestCase):
    def narrow(self, files: list[str], cfg: str = "") -> dict:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ci").mkdir()
            (d / "src" / "pkg").mkdir(parents=True)
            if cfg:
                (d / "ci" / "test-select.toml").write_text(cfg, encoding="utf-8")
            res = gp.select_for_changes(files, d)
            return cc.apply_narrowing(res, files, d, {}, gp.load_select_config(d))

    def test_docs_only_runs_doc_and_hygiene_checks_only(self) -> None:
        out = self.narrow(["docs/guide.md", "notes.md"])
        self.assertEqual(out["change_class"], "docs")
        self.assertEqual(out["pytest_mode"], "none")
        for job in ("pytest", "codeql_python", "codeql_actions", "pack"):
            self.assertNotEqual(out["flags"].get(job), "true", job)

    def test_readme_keeps_its_declared_checks(self) -> None:
        out = self.narrow(["README.md"], '[path_map]\n"README.md" = ["tests/test_readme.py"]\n')
        self.assertNotEqual(out["change_class"], "docs")
        self.assertEqual(out["pytest_mode"], "mapped")

    def test_docs_plus_code_is_not_narrowed(self) -> None:
        out = self.narrow(["docs/guide.md", "src/pkg/a.py"])
        self.assertEqual(out["change_class"], "paths")
        self.assertEqual(out["pytest_mode"], "full")

    def test_spin_only_runs_spin_and_related_tests(self) -> None:
        cfg = (
            '[[rule]]\npaths = ["verify/spin/**"]\njobs = ["protocol_conformance", "codeql_python", "pack"]\n'
            '[path_map]\n"verify/spin/**" = ["tests/test_protocol.py"]\n'
        )
        out = self.narrow(["verify/spin/model.pml"], cfg)
        self.assertEqual(out["change_class"], "spin")
        self.assertEqual(out["flags"]["protocol_conformance"], "true")
        self.assertEqual(out["flags"].get("codeql_python"), "false")
        self.assertEqual(out["flags"].get("pack"), "false")
        self.assertEqual(out["pytest_mode"], "mapped")
        self.assertEqual(out["selected_tests"], ["tests/test_protocol.py"])

    def test_spin_plus_source_is_not_narrowed(self) -> None:
        out = self.narrow(["verify/spin/model.pml", "src/pkg/a.py"])
        self.assertEqual(out["change_class"], "paths")


class TestOsPlanAndTemplate(unittest.TestCase):
    def test_zero_windows_tests_drops_windows_job(self) -> None:
        jobs = ["pytest", "pytest_windows", "hygiene"]
        self.assertEqual(cc.drop_empty_os_jobs(jobs, {"OS_RUN_WINDOWS": "false"}), ["pytest", "hygiene"])
        self.assertEqual(cc.drop_empty_os_jobs(jobs, {}), jobs)
        self.assertEqual(cc.drop_empty_os_jobs(jobs, {"OS_RUN_WINDOWS": "true"}), jobs)
        manual = {"OS_RUN_WINDOWS": "false", "EVENT_NAME": "workflow_dispatch", "DISPATCH_SUITE": "pytest_windows"}
        self.assertEqual(cc.drop_empty_os_jobs(jobs, manual), jobs)

    def test_template_has_no_duplicate_package_job(self) -> None:
        tmpl = (ROOT / "workflow-templates" / "ci.yml").read_text(encoding="utf-8")
        core = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        self.assertNotIn("\n  package:\n", tmpl)
        self.assertIn("ci-core.yml@<PINNED_SHA>", tmpl)
        self.assertNotIn("\n  package:\n", core)
        self.assertIn("\n  pack:\n", core)
        self.assertIn("tools/check_pins.py", core)
        self.assertIn("run_os_pytest.py --select", core)

    def test_pytest_os_skips_its_select_when_preselected(self) -> None:
        text = (ROOT / ".github" / "workflows" / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn("if: " + "$" + "{{ !inputs.preselected }}", text)
        self.assertIn("inputs.pre_run_windows", text)


class TestPythonOnlyTestTargets(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        self.python = [
            "ci/test_select.py",
            "tests/helpers/test_nested.py",
            "tests/test_docs.py",
            "tests/test_a.py",
        ]
        self.fixtures = [
            "tests/fixtures/data.json",
            "tests/fixtures/config.toml",
            "tests/fixtures/notes.txt",
            "tests/fixtures/test_lib.c",
            "tests/fixtures/test_a.py.bak",
            "tests/fixtures/README",
        ]
        for rel in self.python + self.fixtures:
            p = self.d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            content = "def test_ok():\n    assert True\n" if rel.endswith(".py") else "fixture\n"
            p.write_text(content, encoding="utf-8")
        self.mixed = [self.fixtures[0], *self.python, *self.fixtures[1:]]

    def tearDown(self) -> None:
        self.td.cleanup()

    def select(self, report: dict) -> list[str]:
        env = {"EVENT_NAME": "pull_request", "PR_BASE": A, "PR_HEAD": B}
        proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(report), stderr="")
        with patch("shutil.which", return_value="rco"):
            selector = cc.rco_selector(self.d, env)
        self.assertIsNotNone(selector)
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "rco":
                return proc
            return real_run(cmd, *args, **kwargs)

        with patch.object(cc.subprocess, "run", side_effect=fake_run):
            return selector(["src/pkg/a.py"])

    def config(self, pattern: str, targets: list[str]) -> dict:
        (self.d / "ci" / "test-select.toml").write_text(
            '[code_buckets]\npaths = ["src/**"]\n'
            '[path_map]\n' + json.dumps(pattern) + " = " + json.dumps(targets) + "\n",
            encoding="utf-8",
        )
        return gp.load_select_config(self.d)

    def test_all_tests_modes_emit_only_python_files(self) -> None:
        for report in (
            {"select": "all", "all_tests": self.mixed},
            {"select": "all", "tests": self.mixed},
            {"select": "all", "all_tests": self.mixed, "tests": self.fixtures},
        ):
            with self.subTest(report=report):
                self.assertEqual(self.select(report), self.python)

    def test_all_tests_fallback_emits_only_python_files(self) -> None:
        expected = sorted(p for p in self.python if p.startswith("tests/"))
        for report in (
            {"select": "all"},
            {"select": "all", "all_tests": self.fixtures},
        ):
            with self.subTest(report=report):
                self.assertEqual(self.select(report), expected)

    def test_all_tests_without_python_files_falls_back_to_full(self) -> None:
        cfg = self.config("unused/**", [])
        for rel in self.python:
            (self.d / rel).unlink()
        picked = self.select({"select": "all"})
        self.assertEqual(picked, [])
        res = gp.select_for_changes(["src/pkg/a.py"], self.d, test_selector=lambda _: picked)
        out = cc.apply_narrowing(res, ["src/pkg/a.py"], self.d, {}, cfg)
        self.assertEqual(out["pytest_mode"], "full")
        self.assertEqual(out["selected_tests"], [])

    def test_narrow_selection_keeps_python_files_and_node_ids(self) -> None:
        node = "tests/test_a.py::test_ok[data.json]"
        report = {"select": "tests", "tests": [*self.mixed, node, "tests/fixtures/data.json::x"]}
        self.assertEqual(self.select(report), [*self.python, node])
        self.assertEqual(self.select({"select": "none", "tests": self.mixed}), [])

    def plan(self, selected: list[str], mapped: list[str] | None = None, mode: str = "selected") -> dict:
        return {
            "flags": {"pytest": "true", "codeql_python": "true"},
            "pytest_mode": mode,
            "selected_tests": list(selected),
            "mapped_tests": list(mapped or []),
        }

    def test_narrowing_paths_emit_only_python_files(self) -> None:
        cases = [
            ("docs mapped", ["docs/guide.md"], self.plan(self.mixed, self.mixed, "mapped")),
            ("spin mapped", ["verify/spin/model.pml"], self.plan(self.mixed, self.mixed, "mapped")),
            ("spin selected", ["verify/spin/model.pml"], self.plan(self.mixed)),
            ("ordinary paths", ["src/pkg/a.py"], self.plan(self.mixed, self.mixed)),
            ("pin pass-through", [], self.plan(self.mixed)),
        ]
        for name, files, res in cases:
            with self.subTest(name=name):
                before = json.loads(json.dumps(res))
                out = cc.apply_narrowing(res, files, self.d, {}, {})
                sorted_mapping = out["change_class"] in ("docs", "spin") and res["mapped_tests"]
                expected = sorted(self.python) if sorted_mapping else self.python
                self.assertEqual(out["selected_tests"], expected)
                self.assertEqual(out["mapped_tests"], self.python if res["mapped_tests"] else [])
                self.assertEqual(res, before)

        docs = cc.narrow_docs_only(self.plan([], self.mixed), ["docs/guide.md"])
        self.assertEqual(docs["selected_tests"], sorted(self.python))
        spin = cc.narrow_spin_only(self.plan([], self.mixed), ["verify/spin/model.pml"], {})
        self.assertEqual(spin["selected_tests"], sorted(self.python))
        spin = cc.narrow_spin_only(self.plan(self.mixed), ["verify/spin/model.pml"], {})
        self.assertEqual(spin["selected_tests"], self.python)
        broad = cc.narrow_pin_only(self.plan(self.mixed, self.mixed), "broad")
        self.assertEqual(broad["selected_tests"], self.python)
        self.assertEqual(broad["mapped_tests"], self.python)
        for cls in ("publish", "runner", "docs"):
            with self.subTest(cls=cls):
                out = cc.narrow_pin_only(self.plan(self.mixed, self.mixed), cls)
                self.assertEqual(out["selected_tests"], [])
                self.assertEqual(out["mapped_tests"], self.python)

    def test_filtering_every_target_runs_full_suite(self) -> None:
        for files, res in (
            (["docs/guide.md"], self.plan(self.fixtures, self.fixtures, "mapped")),
            (["verify/spin/model.pml"], self.plan(self.fixtures, self.fixtures, "mapped")),
            (["verify/spin/model.pml"], self.plan(self.fixtures)),
            (["src/pkg/a.py"], self.plan(self.fixtures)),
        ):
            with self.subTest(files=files, res=res):
                out = cc.apply_narrowing(res, files, self.d, {}, {})
                self.assertEqual(out["selected_tests"], [])
                self.assertEqual(out["pytest_mode"], "full")
                self.assertEqual(out["flags"]["pytest"], "true")

    def test_selected_mixed_tests_are_collected_by_pytest(self) -> None:
        cfg = self.config("src/**", self.mixed)
        files = ["src/pkg/a.py"]
        picked = self.select({"select": "all", "all_tests": self.mixed})
        res = gp.select_for_changes(files, self.d, test_selector=lambda _: picked)
        out = cc.apply_narrowing(res, files, self.d, {}, cfg)
        self.assertEqual(out["selected_tests"], sorted(self.python))
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed")
        before = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "no:cacheprovider", "tests/test_a.py", self.fixtures[0]],
            cwd=self.d, check=False, capture_output=True, text=True,
        )
        self.assertEqual(before.returncode, 4, before.stdout + before.stderr)
        after = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *out["selected_tests"]],
            cwd=self.d, check=False, capture_output=True, text=True,
        )
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertIn("4 passed", after.stdout)


if __name__ == "__main__":
    unittest.main()

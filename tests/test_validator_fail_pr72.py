"""Regression tests for the Validator FAIL on si4ai/.github PR #72."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import gate_plan as gp  # noqa: E402
import reuse_pass as rp  # noqa: E402
import run_os_pytest as rop  # noqa: E402

CFG = {
    "always": ["hygiene", "reuse"],
    "flagged": ["pytest", "codeql_python"],
    "event_jobs": {"pull_request": ["pr_text"]},
    "pr_edit_jobs": ["pr_text"],
}


class TestPrEditKeepsFullPlan(unittest.TestCase):
    def test_edited_code_pr_plans_full_code_jobs(self):
        flags = {"pytest": "true", "codeql_python": "true"}
        edited = {"EVENT_NAME": "pull_request", "EVENT_ACTION": "edited", "PR_BASE_REF": "release/0.5.0"}
        synced = {"EVENT_NAME": "pull_request", "EVENT_ACTION": "synchronize", "PR_BASE_REF": "release/0.5.0"}
        plan = gp.plan(flags, edited, CFG)
        self.assertEqual(plan, gp.plan(flags, synced, CFG))
        for job in ("pytest", "codeql_python", "pr_text", "hygiene", "reuse"):
            self.assertIn(job, plan)

    def test_edited_gate_is_red_when_code_job_did_not_pass(self):
        flags = {"pytest": "true", "codeql_python": "true"}
        edited = {"EVENT_NAME": "pull_request", "EVENT_ACTION": "edited", "PR_BASE_REF": "release/0.5.0"}
        plan = gp.plan(flags, edited, CFG)
        needs = {
            "select": {"result": "success"},
            "reuse": {"result": "success"},
            "hygiene": {"result": "success"},
            "pr_text": {"result": "success"},
            "codeql_python": {"result": "success"},
            "pytest": {"result": "failure"},
        }
        probs = gp.judge(needs, plan)
        self.assertTrue(any("pytest is failure" in p for p in probs), probs)

        # A code job skipped on the edit with no reuse evidence is red too.
        needs["pytest"] = {"result": "skipped"}
        probs = gp.judge(needs, plan)
        self.assertTrue(any("pytest is skipped" in p for p in probs), probs)

        # Only a real pass is green.
        needs["pytest"] = {"result": "success"}
        self.assertEqual(gp.judge(needs, plan), [])


class TestCodeChangeWithPathMap(unittest.TestCase):
    def _repo(self, td: str) -> Path:
        d = Path(td)
        (d / "ci").mkdir()
        (d / "src" / "pkg").mkdir(parents=True)
        (d / "ci" / "test-select.toml").write_text(
            '[path_map]\n"README.md" = ["tests/test_readme_ledger.py"]\n',
            encoding="utf-8",
        )
        return d

    def test_code_plus_mapped_readme_without_selector_is_full(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(["src/pkg/core.py", "README.md"], d)
            self.assertTrue(res["code_bucket_touched"])
            self.assertEqual(res["pytest_mode"], "full")
            self.assertEqual(res["selected_tests"], [])

    def test_code_only_without_selector_is_full(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(["src/pkg/core.py"], d)
            self.assertEqual(res["pytest_mode"], "full")

    def test_selector_returning_zero_with_mapped_file_runs_only_mapped(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(["src/pkg/core.py", "README.md"], d, test_selector=lambda _: [])
            self.assertEqual(res["pytest_mode"], "mapped")
            self.assertEqual(res["selected_tests"], ["tests/test_readme_ledger.py"])

    def test_selector_error_with_mapped_file_is_full(self):
        def boom(_):
            raise RuntimeError("selector failed")
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(["src/pkg/core.py", "README.md"], d, test_selector=boom)
            self.assertEqual(res["pytest_mode"], "full")

    def test_selector_picking_code_tests_stays_selected_and_keeps_mapped(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(
                ["src/pkg/core.py", "README.md"], d, test_selector=lambda _: ["tests/test_core.py"]
            )
            self.assertEqual(res["pytest_mode"], "selected")
            self.assertEqual(res["selected_tests"], ["tests/test_core.py", "tests/test_readme_ledger.py"])

    def test_mapped_readme_alone_stays_mapped(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._repo(td)
            res = gp.select_for_changes(["README.md"], d)
            self.assertEqual(res["pytest_mode"], "mapped")
            self.assertEqual(res["selected_tests"], ["tests/test_readme_ledger.py"])


class TestOsLegMasking(unittest.TestCase):
    def _legs(self, td: str, files: dict[str, str]) -> Path:
        d = Path(td)
        for name, body in files.items():
            (d / name).write_text(body, encoding="utf-8")
        return d

    def test_passing_leg_does_not_mask_failed_leg(self):
        needs = {
            "select": {"result": "success"},
            # matrix outputs show the last leg, which passed.
            "pytest_windows": {"result": "success", "outputs": {"started": "true", "test_outcome": "success"}},
            "pytest_macos": {"result": "skipped", "outputs": {}},
            "pytest_linux_arm64": {"result": "skipped", "outputs": {}},
        }
        with tempfile.TemporaryDirectory() as td:
            legs = rop.load_leg_records(self._legs(td, {
                "windows-3.10.started": "started=true\n",
                "windows-3.10.outcome": "outcome=failure\n",
                "windows-3.13.started": "started=true\n",
                "windows-3.13.outcome": "outcome=success\n",
            }))
            errs, _, _ = rop.judge_os_legs(needs, legs, ["3.10", "3.13"], defer_unavailable=True)
        self.assertEqual(len(errs), 1, errs)
        self.assertIn("windows-3.10", errs[0])

    def test_started_leg_without_outcome_is_red(self):
        needs = {
            "select": {"result": "success"},
            "pytest_windows": {"result": "success", "outputs": {}},
        }
        with tempfile.TemporaryDirectory() as td:
            legs = rop.load_leg_records(self._legs(td, {
                "windows-3.10.started": "started=true\n",
                "windows-3.13.started": "started=true\n",
                "windows-3.13.outcome": "outcome=success\n",
            }))
            errs, _, _ = rop.judge_os_legs(needs, legs, ["3.10", "3.13"], defer_unavailable=True)
        self.assertEqual(len(errs), 1, errs)

    def test_leg_that_never_started_is_deferred_only_when_allowed(self):
        needs = {
            "select": {"result": "success"},
            "pytest_windows": {"result": "success", "outputs": {}},
        }
        with tempfile.TemporaryDirectory() as td:
            legs = rop.load_leg_records(self._legs(td, {
                "windows-3.13.started": "started=true\n",
                "windows-3.13.outcome": "outcome=success\n",
            }))
            errs, notices, _ = rop.judge_os_legs(needs, legs, ["3.10", "3.13"], defer_unavailable=True)
            self.assertEqual(errs, [])
            self.assertEqual(len(notices), 1)
            errs, _, _ = rop.judge_os_legs(needs, legs, ["3.10", "3.13"], defer_unavailable=False)
            self.assertEqual(len(errs), 1)

    def test_workflow_records_each_leg_and_gate_reads_legs(self):
        text = (ROOT / ".github" / "workflows" / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count("os-leg-${{ matrix.os }}-${{ matrix.python-version }}-started"), 3)
        self.assertEqual(text.count("os-leg-${{ matrix.os }}-${{ matrix.python-version }}-outcome"), 3)
        self.assertIn("LEGS_DIR:", text)
        self.assertIn("github.event.after || github.sha", text)


class TestDefaultPytestInputs(unittest.TestCase):
    def test_tools_workflows_and_lock_changes_invalidate_pytest(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            (d / "src" / "pkg").mkdir(parents=True)
            (d / "src" / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            (d / "tools" / "ci-lock").mkdir(parents=True)
            (d / "tools" / "helper.py").write_text("A = 1\n", encoding="utf-8")
            (d / "tools" / "ci-lock" / "lock.txt").write_text("pytest==1\n", encoding="utf-8")
            (d / ".github" / "workflows").mkdir(parents=True)
            (d / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=d, check=True)
            base = rp.input_hash(d, "pytest")
            for rel, body in (
                ("tools/helper.py", "A = 2\n"),
                ("tools/ci-lock/lock.txt", "pytest==2\n"),
                (".github/workflows/ci.yml", "name: ci2\n"),
            ):
                p = d / rel
                old = p.read_text(encoding="utf-8")
                p.write_text(body, encoding="utf-8")
                subprocess.run(["git", "add", "-A"], cwd=d, check=True)
                self.assertNotEqual(rp.input_hash(d, "pytest"), base, rel)
                p.write_text(old, encoding="utf-8")
                subprocess.run(["git", "add", "-A"], cwd=d, check=True)
                self.assertEqual(rp.input_hash(d, "pytest"), base, rel)


class TestTemplateOsReuse(unittest.TestCase):
    def test_template_wires_os_jobs_into_reuse_skip(self):
        text = (ROOT / "workflow-templates" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("pytest_windows pytest_macos pytest_linux_arm64", text)
        for job in ("pytest_windows", "pytest_macos", "pytest_linux_arm64"):
            self.assertIn(f"fromJSON(needs.reuse.outputs.passed || '{{}}').{job} == ''", text)
        self.assertIn("github.event.after || github.sha", text)

    def test_os_leg_names_match_reusable_and_matrix_forms(self):
        self.assertTrue(rp.is_os_leg("pytest_windows / pytest_windows (windows, 3.10)", "pytest_windows"))
        self.assertTrue(rp.is_os_leg("pytest_windows (3.10)", "pytest_windows"))
        self.assertFalse(rp.is_os_leg("pytest_windows / os_gate", "pytest_windows"))
        self.assertEqual(rp.leg_python("pytest_windows / pytest_windows (windows, 3.13)"), "3.13")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for v2 per-job input hashing, scoped gate_plan, split CodeQL,
pytest_os runner deferral + v2 fingerprinting, workflow-templates/ci.yml.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import gate_plan as gp  # noqa: E402
import reuse_pass as rp  # noqa: E402
import run_os_pytest as rop  # noqa: E402


def _init_git_repo(d: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=d, check=True)
    subprocess.run(["git", "config", "user.name", "ci"], cwd=d, check=True)


def _git_add_commit(d: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=d, check=True)
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=d, check=True)


class TestReusePassV2InputHash(unittest.TestCase):
    def test_release_yml_and_doc_edits_do_not_change_pytest_or_codeql_python_hash(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _init_git_repo(d)
            (d / "src" / "pkg").mkdir(parents=True)
            (d / "tests").mkdir()
            (d / ".github" / "workflows").mkdir(parents=True)
            (d / "docs").mkdir()
            (d / "pyproject.toml").write_text('[project]\nname = "pkg"\n', encoding="utf-8")
            (d / "src" / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            (d / "tests" / "test_x.py").write_text("def test_x(): assert True\n", encoding="utf-8")
            (d / ".github" / "workflows" / "release.yml").write_text("name: release\n", encoding="utf-8")
            (d / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            _git_add_commit(d)

            h_pytest_1 = rp.input_hash(d, "pytest")
            h_py_ql_1 = rp.input_hash(d, "codeql_python")
            h_act_ql_1 = rp.input_hash(d, "codeql_actions")

            # edit docs -> pytest and codeql_python hashes stay identical
            (d / "docs" / "guide.md").write_text("# Guide updated\n", encoding="utf-8")
            self.assertEqual(rp.input_hash(d, "pytest"), h_pytest_1)
            self.assertEqual(rp.input_hash(d, "codeql_python"), h_py_ql_1)

            # edit release.yml -> default pytest inputs include workflows, so pytest changes too
            (d / ".github" / "workflows" / "release.yml").write_text("name: release v2\n", encoding="utf-8")
            self.assertNotEqual(rp.input_hash(d, "pytest"), h_pytest_1)
            self.assertEqual(rp.input_hash(d, "codeql_python"), h_py_ql_1)
            self.assertNotEqual(rp.input_hash(d, "codeql_actions"), h_act_ql_1)

            # Edit source -> pytest and codeql_python hashes change
            (d / "src" / "pkg" / "__init__.py").write_text("X = 2\n", encoding="utf-8")
            self.assertNotEqual(rp.input_hash(d, "pytest"), h_pytest_1)
            self.assertNotEqual(rp.input_hash(d, "codeql_python"), h_py_ql_1)

    def test_v2_key_isolates_scope_os_and_python(self):
        k_sel = rp.input_key_for("pytest", "abc123", os_name="Linux-X64", py_version="3.12.0", scope_mode="selected")
        k_full = rp.input_key_for("pytest", "abc123", os_name="Linux-X64", py_version="3.12.0", scope_mode="full")
        k_313 = rp.input_key_for("pytest", "abc123", os_name="Linux-X64", py_version="3.13.0", scope_mode="selected")
        k_win = rp.input_key_for("pytest", "abc123", os_name="Windows-X64", py_version="3.12.0", scope_mode="selected")
        self.assertTrue(rp.is_v2_key(k_sel))
        self.assertEqual(len({k_sel, k_full, k_313, k_win}), 4)
        self.assertEqual(rp.input_key_for("pytest", "abc123", os_name="Linux-X64", py_version="3.12.0", scope_mode="bogus"), "")

    def test_fold_into_main_allows_full_reuse_only(self):
        fold_env = {
            "EVENT_NAME": "pull_request",
            "PR_BASE_REF": "main",
            "PR_HEAD_REF": "release/0.5.0",
            "PR_HEAD_REPO": "si4ai/demo",
            "GITHUB_REPOSITORY": "si4ai/demo",
        }
        self.assertEqual(rp.refusal(fold_env, "main", scope_mode="full"), "")
        self.assertNotEqual(rp.refusal(fold_env, "main", scope_mode="selected"), "")
        self.assertNotEqual(rp.refusal(fold_env, "main"), "")
        # Non-fold PR onto main still refused even with scope_mode=full
        feat_env = dict(fold_env, PR_HEAD_REF="feat/x")
        self.assertNotEqual(rp.refusal(feat_env, "main", scope_mode="full"), "")

    def test_v2_verify_accepts_workflow_dispatch_and_schedule_runs(self):
        key = rp.input_key_for("pytest_windows", "deadbeef", os_name="Windows-X64", py_version="3.12.0", scope_mode="full")
        for ev in ("workflow_dispatch", "schedule", "pull_request", "merge_group", "push"):
            def fetch(path: str, _ev: str = ev):
                if "/actions/runs/10" in path:
                    return {
                        "repository": {"full_name": "si4ai/demo"},
                        "head_repository": {"full_name": "si4ai/demo"},
                        "event": _ev,
                        "path": ".github/workflows/pytest-os.yml",
                    }
                if "/actions/jobs/20" in path:
                    return {
                        "conclusion": "success",
                        "steps": [{"name": key, "conclusion": "success"}],
                    }
                raise AssertionError(path)
            run = {"details_url": "https://github.com/si4ai/demo/actions/runs/10/job/20"}
            self.assertEqual(rp.verify(fetch, "si4ai/demo", run, key, ".github/workflows/ci.yml", {}), "", ev)

        # pull_request_target is still rejected even for v2
        def fetch_prt(path: str):
            if "/actions/runs/10" in path:
                return {
                    "repository": {"full_name": "si4ai/demo"},
                    "head_repository": {"full_name": "si4ai/demo"},
                    "event": "pull_request_target",
                    "path": ".github/workflows/ci.yml",
                }
            return {}
        run = {"details_url": "https://github.com/si4ai/demo/actions/runs/10/job/20"}
        self.assertIn("pull_request_target", rp.verify(fetch_prt, "si4ai/demo", run, key, ".github/workflows/ci.yml", {}))


class TestGatePlanScopedSelection(unittest.TestCase):
    def test_path_map_runs_only_mapped_test_without_touching_code_bucket(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ci").mkdir()
            (d / "src").mkdir()
            (d / "ci" / "test-select.toml").write_text(
                '[path_map]\n'
                '".github/workflows/release.yml" = ["tests/test_release_workflow.py"]\n'
                '"README.md" = ["tests/test_readme_ledger.py"]\n',
                encoding="utf-8",
            )
            res = gp.select_for_changes([".github/workflows/release.yml"], d)
            self.assertEqual(res["pytest_mode"], "mapped")
            self.assertEqual(res["selected_tests"], ["tests/test_release_workflow.py"])
            self.assertFalse(res["code_bucket_touched"])
            self.assertEqual(res["codeql_languages"], ["actions"])
            self.assertEqual(res["flags"]["actionlint"], "true")
            self.assertEqual(res["flags"]["codeql_python"], "false")

            doc_res = gp.select_for_changes(["docs/notes.md"], d)
            self.assertEqual(doc_res["pytest_mode"], "none")
            self.assertEqual(doc_res["codeql_languages"], [])
            self.assertTrue(doc_res["docs_only"])

    def test_zero_test_safety_falls_back_to_full_pytest(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "src" / "pkg").mkdir(parents=True)
            res_empty = gp.select_for_changes(["src/pkg/core.py"], d, test_selector=lambda _: [])
            self.assertEqual(res_empty["pytest_mode"], "full")
            self.assertEqual(res_empty["flags"]["pytest"], "true")
            self.assertIn("0 tests", res_empty["pytest_fallback_reason"])

            def boom(_):
                raise RuntimeError("rco crashed")
            res_err = gp.select_for_changes(["src/pkg/core.py"], d, test_selector=boom)
            self.assertEqual(res_err["pytest_mode"], "full")
            self.assertIn("rco crashed", res_err["pytest_fallback_reason"])

    def test_pr_edit_plans_pr_text_only_and_into_release_and_manual_dispatch(self):
        cfg = {
            "always": ["hygiene", "reuse"],
            "flagged": ["pytest", "codeql_python"],
            "into_release": ["pytest_windows"],
            "into_main": ["pytest_windows", "validator"],
            "event_jobs": {"pull_request": ["pr_text"]},
        }
        # PR body edit -> the same plan as the synchronize run for that commit
        edited = {"EVENT_NAME": "pull_request", "EVENT_ACTION": "edited", "PR_BASE_REF": "release/0.5.0"}
        synced = {"EVENT_NAME": "pull_request", "EVENT_ACTION": "synchronize", "PR_BASE_REF": "release/0.5.0"}
        self.assertEqual(gp.plan({"pytest": "true"}, edited, cfg), gp.plan({"pytest": "true"}, synced, cfg))
        self.assertIn("pytest", gp.plan({"pytest": "true"}, edited, cfg))
        # PR onto release/* -> includes pytest_windows
        rel_plan = gp.plan({"pytest": "true"}, {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.5.0"}, cfg)
        self.assertIn("pytest_windows", rel_plan)
        self.assertNotIn("validator", rel_plan)
        # Manual workflow_dispatch for a single OS suite
        self.assertEqual(
            gp.plan({}, {"EVENT_NAME": "workflow_dispatch", "DISPATCH_SUITE": "pytest_macos"}, cfg),
            ["pytest_macos"],
        )


class TestOsPytestDeferralAndWorkflows(unittest.TestCase):
    def test_pytest_os_workflow_uses_rco_0_4_10_and_defer_and_reuse_key(self):
        text = (ROOT / ".github" / "workflows" / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn('default: "0.4.10"', text)
        self.assertIn("defer_unavailable:", text)
        self.assertIn("os_gate:", text)
        for job in ("pytest_windows", "pytest_macos", "pytest_linux_arm64"):
            self.assertIn(f"--key {job} --input-hash", text)

    def test_judge_os_jobs_defers_unavailable_runner_but_fails_real_test_failure(self):
        # Runner never started + defer_unavailable=True -> GREEN with notice
        needs_unavail = {
            "select": {"result": "success"},
            "pytest_windows": {"result": "cancelled", "outputs": {"started": "", "test_outcome": ""}},
            "pytest_macos": {"result": "skipped", "outputs": {}},
            "pytest_linux_arm64": {"result": "success", "outputs": {"started": "true", "test_outcome": "success"}},
        }
        errs, notices, _ = rop.judge_os_jobs(needs_unavail, defer_unavailable=True)
        self.assertEqual(errs, [])
        self.assertEqual(len(notices), 1)
        self.assertIn("deferred to off-peak", notices[0])

        # Same unavailable runner with defer_unavailable=False (off-peak strict) -> RED
        errs_strict, _, _ = rop.judge_os_jobs(needs_unavail, defer_unavailable=False)
        self.assertEqual(len(errs_strict), 1)

        # Runner DID start and tests failed -> ALWAYS RED even with defer_unavailable=True
        needs_real_fail = {
            "select": {"result": "success"},
            "pytest_windows": {"result": "success", "outputs": {"started": "true", "test_outcome": "failure"}},
            "pytest_macos": {"result": "skipped", "outputs": {}},
            "pytest_linux_arm64": {"result": "skipped", "outputs": {}},
        }
        errs_fail, _, _ = rop.judge_os_jobs(needs_real_fail, defer_unavailable=True)
        self.assertEqual(len(errs_fail), 1)
        self.assertIn("runner started and pytest failed", errs_fail[0])

    def test_ci_template_forwards_private_names_secret(self):
        ci_tmpl = (ROOT / "workflow-templates" / "ci.yml").read_text(encoding="utf-8")
        core = ci_tmpl.split("\n  core:\n", 1)[1]
        core = core.split("\n  # Optional repo-specific jobs", 1)[0].split("\n  ci_gate:\n", 1)[0]
        expected = "\n    secrets:\n      PRIVATE_NAMES: ${{ secrets.PRIVATE_NAMES }}\n"
        self.assertIn(expected, core)
        self.assertNotIn("secrets: inherit", core)
        ci_core = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("\n    secrets:\n      PRIVATE_NAMES:", ci_core)

    def test_codeql_and_ci_template_wiring(self):
        cq = (ROOT / ".github" / "workflows" / "codeql.yml").read_text(encoding="utf-8")
        self.assertIn("run_python:", cq)
        self.assertIn("run_actions:", cq)
        self.assertIn("inputs.languages != '[]'", cq)

        ci_tmpl = (ROOT / "workflow-templates" / "ci.yml").read_text(encoding="utf-8")
        ci_core = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("ci-core.yml@<PINNED_SHA>", ci_tmpl)
        self.assertIn("workflow_dispatch:", ci_tmpl)
        self.assertIn("codeql_python:", ci_core)
        self.assertIn("codeql_actions:", ci_core)
        self.assertIn("REUSE_INPUT_HASH: \"true\"", ci_core)

        props = json.loads((ROOT / "workflow-templates" / "ci.properties.json").read_text(encoding="utf-8"))
        self.assertEqual(props["name"], "si4ai change-scoped CI")


if __name__ == "__main__":
    unittest.main()

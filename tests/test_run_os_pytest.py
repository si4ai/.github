"""Unit tests for tools/run_os_pytest.py and .github/workflows/pytest_os.yml."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import run_os_pytest as rop  # noqa: E402


class RangeFromEnvTests(unittest.TestCase):
    def test_pull_request_range(self):
        env = {"EVENT_NAME": "pull_request", "PR_BASE": "a" * 40, "PR_HEAD": "b" * 40}
        self.assertEqual(rop.range_from_env(env), ("a" * 40, "b" * 40))

    def test_merge_group_range(self):
        env = {"EVENT_NAME": "merge_group", "MQ_BASE": "a" * 40, "MQ_HEAD": "b" * 40}
        self.assertEqual(rop.range_from_env(env), ("a" * 40, "b" * 40))

    def test_push_zero_sha_falls_back_to_head(self):
        env = {"EVENT_NAME": "push", "PUSH_BEFORE": "0" * 40, "PUSH_AFTER": "b" * 40}
        self.assertEqual(rop.range_from_env(env), (None, None))

    def test_workflow_dispatch_uses_head(self):
        env = {"EVENT_NAME": "workflow_dispatch", "PR_BASE": "a" * 40, "PR_HEAD": "b" * 40}
        self.assertEqual(rop.range_from_env(env), (None, None))

    def test_force_full_overrides_range(self):
        env = {
            "EVENT_NAME": "pull_request",
            "PR_BASE": "a" * 40,
            "PR_HEAD": "b" * 40,
            "FORCE_FULL": "true",
        }
        self.assertEqual(rop.range_from_env(env), (None, None))


class DecideOsTests(unittest.TestCase):
    def test_selects_python_nodes_and_filters_other_languages(self):
        report = {
            "select": "tests",
            "nodes": [
                "tests/test_win.py::test_sep",
                "tests/test_cli.py",
                "tests/FooTest.java",
            ],
        }
        mode, tests, _ = rop.decide_os(report, "windows")
        self.assertEqual(mode, "tests")
        self.assertEqual(tests, ["tests/test_win.py::test_sep", "tests/test_cli.py"])

    def test_empty_selection_returns_none(self):
        mode, tests, _ = rop.decide_os({"select": "none", "nodes": [], "tests": []}, "macos")
        self.assertEqual((mode, tests), ("none", []))

    def test_unknown_select_fails_closed_to_all(self):
        mode, tests, _ = rop.decide_os({"select": "weird"}, "windows")
        self.assertEqual((mode, tests), ("all", []))

    def test_select_all_returns_all(self):
        mode, tests, _ = rop.decide_os({"select": "all"}, "linux")
        self.assertEqual((mode, tests), ("all", []))


class SelectTargetsTests(unittest.TestCase):
    def test_skips_empty_os_and_passes_range(self):
        seen: list[tuple[str, str | None, str | None]] = []

        def fake_loader(os_name, repo, *, rco_python, base, head):
            seen.append((os_name, base, head))
            if os_name == "windows":
                return {"select": "tests", "nodes": ["tests/test_win.py"]}, ""
            return {"select": "none", "nodes": []}, ""

        env = {
            "EVENT_NAME": "pull_request",
            "PR_BASE": "1" * 40,
            "PR_HEAD": "2" * 40,
            "USE_RCO_OS": "true",
            "RUN_WINDOWS": "true",
            "RUN_MACOS": "true",
            "RUN_LINUX_ARM64": "false",
        }
        res = rop.select_targets(ROOT, env=env, loader=fake_loader)
        self.assertTrue(res["windows"]["run"])
        self.assertEqual(res["windows"]["mode"], "tests")
        self.assertEqual(res["windows"]["tests"], ["tests/test_win.py"])
        self.assertFalse(res["macos"]["run"])
        self.assertEqual(res["macos"]["mode"], "none")
        self.assertFalse(res["linux_arm64"]["run"])
        self.assertEqual(seen, [("windows", "1" * 40, "2" * 40), ("macos", "1" * 40, "2" * 40)])

    def test_rco_error_fails_closed(self):
        def failing_loader(os_name, repo, *, rco_python, base, head):
            return None, f"rco failed on {os_name}"

        env = {"USE_RCO_OS": "true", "RUN_WINDOWS": "true", "RUN_MACOS": "false", "RUN_LINUX_ARM64": "false"}
        res = rop.select_targets(ROOT, env=env, loader=failing_loader)
        self.assertTrue(res["windows"]["run"])
        self.assertEqual(res["windows"]["mode"], "all")

    def test_use_rco_false_runs_all(self):
        env = {"USE_RCO_OS": "false", "RUN_WINDOWS": "true", "RUN_MACOS": "false", "RUN_LINUX_ARM64": "false"}
        res = rop.select_targets(ROOT, env=env)
        self.assertTrue(res["windows"]["run"])
        self.assertEqual(res["windows"]["mode"], "all")

    def test_write_github_output_and_summary(self):
        res = {
            "windows": {"run": True, "mode": "tests", "tests": ["tests/test_a.py"], "reason": "ok", "scope": "HEAD"},
            "macos": {"run": False, "mode": "none", "tests": [], "reason": "empty", "scope": "HEAD"},
            "linux_arm64": {"run": False, "mode": "none", "tests": [], "reason": "disabled", "scope": "HEAD"},
        }
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out.txt"
            summary = Path(td) / "summary.md"
            rop.write_github_output(res, str(out))
            rop.write_select_summary(res, str(summary))
            out_text = out.read_text(encoding="utf-8")
            self.assertIn("run_windows=true", out_text)
            self.assertIn('tests_windows=["tests/test_a.py"]', out_text)
            self.assertIn("run_macos=false", out_text)
            self.assertIn("OS pytest selection", summary.read_text(encoding="utf-8"))


class RunPytestTests(unittest.TestCase):
    def test_none_mode_skips_pytest(self):
        called = False

        def fake_run(*args, **kwargs):
            nonlocal called
            called = True
            return subprocess.CompletedProcess(args[0], 0)

        rc = rop.run_pytest("windows", ROOT, mode="none", tests=[], pytest_args=[], runner=fake_run)
        self.assertEqual(rc, 0)
        self.assertFalse(called)

    def test_sets_pythonutf8_zero_only_in_child_env(self):
        captured: dict[str, object] = {}

        def fake_run(cmd, *, cwd, env, check):
            captured["cmd"] = cmd
            captured["env"] = env
            return subprocess.CompletedProcess(cmd, 0)

        old = os.environ.get("PYTHONUTF8")
        rc = rop.run_pytest(
            "windows",
            ROOT,
            mode="tests",
            tests=["tests/test_a.py::test_one"],
            pytest_args=["-q", "-m", "not sql"],
            pythonutf8_zero=True,
            runner=fake_run,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured["cmd"],
            [sys.executable, "-m", "pytest", "-q", "-m", "not sql", "tests/test_a.py::test_one"],
        )
        self.assertEqual(captured["env"]["PYTHONUTF8"], "0")
        self.assertEqual(os.environ.get("PYTHONUTF8"), old)


class WorkflowContractTests(unittest.TestCase):
    def test_pytest_os_workflow_uses_shared_script_and_pinned_actions(self):
        wf = (ROOT / ".github" / "workflows" / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_call:", wf)
        self.assertIn("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", wf)
        self.assertIn("actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0", wf)
        self.assertIn("repository: ${{ job.workflow_repository }}", wf)
        self.assertIn("ref: ${{ job.workflow_sha }}", wf)
        self.assertIn("rm -rf .si4ai-github", wf)
        self.assertIn("runs-on: windows-latest", wf)
        self.assertIn("runs-on: macos-latest", wf)
        self.assertIn("runs-on: ubuntu-24.04-arm", wf)
        self.assertIn("PYTHONUTF8_ZERO: ${{ inputs.windows_utf8_zero }}", wf)

    def test_workflow_template_is_valid_json_and_calls_pytest_os(self):
        props = json.loads(
            (ROOT / "workflow-templates" / "pytest-os.properties.json").read_text(encoding="utf-8")
        )
        self.assertIn("name", props)
        tmpl = (ROOT / "workflow-templates" / "pytest-os.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", tmpl)
        self.assertIn("si4ai/.github/.github/workflows/pytest_os.yml@", tmpl)




    def test_main_accepts_judge_and_select_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {
                **os.environ,
                "NEEDS_JSON": json.dumps({"run": {"result": "success"}}),
                "DEFER_UNAVAILABLE": "true",
                "LEGS_DIR": "",
                "GITHUB_STEP_SUMMARY": str(summary),
            }
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                rc = rop.main(["--judge", "--repo", tmp])
            self.assertEqual(rc, 0)
            self.assertTrue(summary.exists())

if __name__ == "__main__":
    unittest.main()

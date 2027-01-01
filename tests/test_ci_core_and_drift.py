"""layer 1 unit tests for ci-core.yml, policies #1/#2/#3, check_drift, and ci_canary."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import change_class as cc  # noqa: E402
import check_drift  # noqa: E402
import ci_canary  # noqa: E402
import gate_plan as gp  # noqa: E402
import release_ci_passed as rcp  # noqa: E402
import reuse_pass as rp  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40

THIN_CI = f"""name: ci
on:
  pull_request:
    types: [opened, synchronize, reopened]
  merge_group:
  push:
    branches: [main]
jobs:
  core:
    uses: si4ai/.github/.github/workflows/ci-core.yml@{SHA_A}
  ci_gate:
    needs: [core]
    if: always()
    runs-on: ubuntu-24.04
    steps:
      - run: echo ok
"""


def _write_repo(tmp: Path, ci_text: str = THIN_CI, gate_toml: str = 'always = ["hygiene", "pytest"]\n',
                extra_workflows: dict[str, str] | None = None) -> Path:
    (tmp / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (tmp / "ci").mkdir(parents=True, exist_ok=True)
    (tmp / ".github" / "workflows" / "ci.yml").write_text(ci_text, encoding="utf-8")
    (tmp / "ci" / "gate.toml").write_text(gate_toml, encoding="utf-8")
    for name in ("pr_text.yml", "pytest-os.yml"):
        body = (ROOT / "workflow-templates" / name).read_text(encoding="utf-8")
        (tmp / ".github" / "workflows" / name).write_text(body.replace("<PINNED_SHA>", SHA_A), encoding="utf-8")
    for name, body in (extra_workflows or {}).items():
        (tmp / ".github" / "workflows" / name).write_text(body, encoding="utf-8")
    return tmp


class TestPolicy1PythonMatrix(unittest.TestCase):
    CFG = {"always": ["hygiene"], "flagged": ["pytest"]}

    def test_ordinary_release_pr_runs_python_310_only(self) -> None:
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.5.0", "PR_HEAD_REF": "feat/x"}
        jobs = gp.plan({"pytest": "true", "python_matrix_full": "false"}, env, self.CFG, core_matrix=True)
        self.assertIn("pytest", jobs)
        self.assertNotIn("pytest_py311", jobs)
        self.assertNotIn("pytest_py313", jobs)

    def test_pyproject_or_lock_change_runs_full_matrix(self) -> None:
        self.assertTrue(cc.is_python_matrix_trigger(["pyproject.toml"]))
        self.assertTrue(cc.is_python_matrix_trigger(["tools/ci-lock/linux.txt"]))
        self.assertTrue(cc.is_python_matrix_trigger(["requirements-dev.txt"]))
        self.assertFalse(cc.is_python_matrix_trigger(["src/pkg/app.py", "README.md"]))
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.5.0", "PR_HEAD_REF": "feat/deps"}
        jobs = gp.plan({"pytest": "true", "python_matrix_full": "true"}, env, self.CFG, core_matrix=True)
        self.assertEqual(jobs, ["hygiene", "pytest", "pytest_py311", "pytest_py313"])

    def test_fold_main_push_and_schedule_run_full_matrix(self) -> None:
        cases = [
            {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/0.5.0"},
            {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"},
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"},
            {"EVENT_NAME": "schedule"},
            {"EVENT_NAME": "workflow_dispatch"},
        ]
        for env in cases:
            with self.subTest(env=env):
                jobs = gp.plan({"pytest": "true"}, env, self.CFG, core_matrix=True)
                self.assertIn("pytest_py311", jobs)
                self.assertIn("pytest_py313", jobs)

    def test_docs_only_never_adds_matrix_when_pytest_not_planned(self) -> None:
        env = {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}
        jobs = gp.plan({"pytest": "false"}, env, self.CFG, core_matrix=True)
        self.assertEqual(jobs, ["hygiene"])


class TestPolicy2PostMergePushReuse(unittest.TestCase):
    def test_push_and_merge_group_share_identical_scope_mode(self) -> None:
        # On release/*: neither forces full when pytest_mode is selected/mapped
        mg_rel = gp.compute_scope_mode(
            {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/release/0.5.0"}, "mapped"
        )
        push_rel = gp.compute_scope_mode(
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/0.5.0"}, "mapped"
        )
        self.assertEqual(mg_rel, "mapped")
        self.assertEqual(push_rel, "mapped")

        # On main: both merge_group and push compute full so push reuses merge_group
        mg_main = gp.compute_scope_mode(
            {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"}, "selected"
        )
        push_main = gp.compute_scope_mode(
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}, "selected"
        )
        self.assertEqual(mg_main, "full")
        self.assertEqual(push_main, "full")

        # smoke mode always stays selected
        self.assertEqual(
            gp.compute_scope_mode({"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}, "smoke"),
            "selected",
        )

    def test_release_ci_passed_accepts_reused_push_or_merge_group_gate(self) -> None:
        tree = "9" * 40
        sha_push = "1" * 40
        sha_mq = "2" * 40

        def fake_fetch(path: str):
            if path.endswith(f"/commits/{sha_mq}"):
                return {"commit": {"tree": {"sha": tree}}}
            if f"/commits/{sha_push}/check-runs" in path:
                return {"check_runs": [{
                    "id": 101,
                    "name": "ci_gate",
                    "status": "completed",
                    "conclusion": "success",
                    "completed_at": "2026-12-31T20:00:00Z",
                    "app": {"slug": "github-actions"},
                    "details_url": "https://github.com/si4ai/demo/actions/runs/500/job/600",
                    "html_url": "https://github.com/si4ai/demo/actions/runs/500/job/600",
                }]}
            if f"/commits/{sha_mq}/check-runs" in path:
                return {"check_runs": []}
            if "/actions/runs/500" in path:
                return {
                    "repository": {"full_name": "si4ai/demo"},
                    "head_repository": {"full_name": "si4ai/demo"},
                    "event": "push",
                    "path": ".github/workflows/ci.yml",
                }
            raise AssertionError(path)

        ok, why = rcp.judge(fake_fetch, "si4ai/demo", [sha_push, sha_mq], tree, "999")
        self.assertTrue(ok, why)
        self.assertIn("passed earlier", why)


class TestPolicy3SameRepoMainPrReuse(unittest.TestCase):
    def test_same_repo_pr_to_main_allowed_and_fork_refused(self) -> None:
        same_repo = {
            "EVENT_NAME": "pull_request",
            "PR_BASE_REF": "main",
            "PR_HEAD_REF": "fix/docs-or-pin",
            "PR_HEAD_REPO": "si4ai/demo",
            "GITHUB_REPOSITORY": "si4ai/demo",
        }
        self.assertEqual(rp.refusal(same_repo), "")
        fork = dict(same_repo, PR_HEAD_REPO="outsider/demo")
        self.assertIn("fork", rp.refusal(fork))
        unknown_base = dict(same_repo, PR_BASE_REF="")
        self.assertIn("unknown base", rp.refusal(unknown_base))
        # explicit never_base setting still honored
        self.assertIn("trunk", rp.refusal(dict(same_repo, PR_BASE_REF="trunk"), never_base="trunk"))


class TestCiCoreWiringAndJudge(unittest.TestCase):
    def test_ci_core_pre_ci_gate_and_rco_order(self) -> None:
        text = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        # rco must be installed BEFORE gate_plan.py select runs
        rco_pos = text.index("repo-context-optimizer==")
        sel_pos = text.index("gate_plan.py select")
        self.assertLess(rco_pos, sel_pos, "rco must be installed before gate_plan.py select")
        # Python 3.10 is the default PR version in pytest (configurable via inputs.python_version)
        self.assertIn('default: "3.10"', text)
        self.assertIn("python-version: $" + "{{ inputs.python_version }}", text)
        self.assertIn('python-version: "3.11"', text)
        self.assertIn('python-version: "3.13"', text)
        # heavy jobs depend on [select, reuse, hygiene, hidden_code]
        for job in ("pytest", "pytest_py311", "pytest_py313", "pytest_windows", "codeql_python", "codeql_actions", "pack"):
            idx = text.index(f"\n  {job}:\n")
            block = text[idx:idx + 600]
            self.assertIn("needs: [select, reuse, hygiene, hidden_code]", block, job)

    def test_judge_caller_and_core_only(self) -> None:
        # caller with zero custom jobs
        self.assertEqual(gp.judge_caller({"core": {"result": "success"}}, ["hygiene", "pytest"], "true"), [])
        # caller with planned custom job succeeding
        self.assertEqual(
            gp.judge_caller(
                {"core": {"result": "success"}, "sql_book": {"result": "success"}},
                ["hygiene", "pytest", "sql_book"],
                "true",
            ),
            [],
        )
        # missing planned custom job fails closed
        probs = gp.judge_caller(
            {"core": {"result": "success"}},
            ["hygiene", "sql_book"],
            "true",
        )
        self.assertTrue(any("sql_book" in p for p in probs), probs)
        # core_ok != true fails closed
        probs2 = gp.judge_caller({"core": {"result": "success"}}, ["hygiene"], "false")
        self.assertTrue(any("core_ok" in p for p in probs2), probs2)

    @unittest.skipUnless(shutil.which("actionlint"), "actionlint not installed")
    def test_actionlint_ci_core_has_no_real_errors(self) -> None:
        proc = subprocess.run(
            ["actionlint", str(ROOT / ".github" / "workflows" / "ci-core.yml")],
            capture_output=True, text=True, check=False,
        )
        real_errors = [
            line for line in (proc.stdout + proc.stderr).splitlines()
            if ".github/workflows/ci-core.yml:" in line
            and "workflow_repository" not in line
            and "workflow_sha" not in line
        ]
        self.assertEqual(real_errors, [], "\n".join(real_errors))


class TestCheckDrift(unittest.TestCase):
    def test_clean_thin_caller_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _write_repo(Path(td))
            rep = check_drift.check(repo)
            self.assertTrue(rep["ok"], rep["findings"])
            self.assertEqual(rep["pin"], SHA_A)
            self.assertEqual(rep["core_job"], "core")
            self.assertIn("GREEN", check_drift.format_markdown(rep))

    def test_clean_thin_caller_with_custom_job_passes(self) -> None:
        ci = THIN_CI.replace(
            "  ci_gate:\n    needs: [core]",
            "  protocol_conformance:\n    needs: core\n    runs-on: ubuntu-24.04\n  ci_gate:\n    needs: [core, protocol_conformance]",
        )
        with tempfile.TemporaryDirectory() as td:
            repo = _write_repo(Path(td), ci_text=ci, gate_toml='always = ["hygiene"]\nflagged = ["protocol_conformance"]\n')
            rep = check_drift.check(repo)
            self.assertTrue(rep["ok"], rep["findings"])
            self.assertEqual(rep["custom_jobs"], ["protocol_conformance"])

    def test_catches_duplicate_package_macos_pins_edited_and_ungated_custom(self) -> None:
        bad_ci = f"""name: ci
on:
  pull_request:
    types: [opened, synchronize, edited]
jobs:
  core:
    uses: si4ai/.github/.github/workflows/ci-core.yml@{SHA_A}
  package:
    runs-on: ubuntu-24.04
  pytest_macos:
    runs-on: macos-latest
  sql_book:
    runs-on: ubuntu-24.04
  ci_gate:
    needs: [core]
    runs-on: ubuntu-24.04
"""
        pr_text = f"jobs:\n  pr_text:\n    uses: si4ai/.github/.github/workflows/pr_text.yml@{SHA_B}\n"
        with tempfile.TemporaryDirectory() as td:
            repo = _write_repo(
                Path(td),
                ci_text=bad_ci,
                gate_toml='always = ["hygiene"]\n',
                extra_workflows={"pr_text.yml": pr_text},
            )
            rep = check_drift.check(repo)
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["findings"])
            self.assertIn("pins disagree", joined)
            self.assertIn("edited", joined)
            self.assertIn("package", joined)
            self.assertIn("macos", joined.lower())
            self.assertIn("sql_book", joined)


class TestCiCanary(unittest.TestCase):
    def test_canary_all_five_invariants_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _write_repo(Path(td))

            def fake_fetch(path: str):
                if "/actions/runs/10/jobs" in path:
                    return {"jobs": [
                        {"name": "core / hygiene", "conclusion": "failure"},
                        {"name": "core / pytest", "conclusion": "skipped"},
                        {"name": "core / pack", "conclusion": "skipped"},
                    ]}
                if "/actions/runs/20/jobs" in path:
                    return {"jobs": [
                        {"name": "core / pytest", "conclusion": "skipped"},
                        {"name": "ci_gate", "conclusion": "success"},
                    ]}
                if "/pulls/35" in path:
                    return {"head": {"sha": SHA_A}}
                if f"/actions/runs?head_sha={SHA_A}&per_page=50" in path:
                    return {"workflow_runs": [
                        {"id": 31, "path": ".github/workflows/pr_text.yml", "conclusion": "success"},
                        {"id": 32, "path": ".github/workflows/ci.yml", "conclusion": "success"},
                    ]}
                if f"/actions/runs?head_sha={SHA_B}&event=merge_group" in path:
                    return {"workflow_runs": [{"id": 39, "path": ".github/workflows/ci.yml"}]}
                if f"/actions/runs?head_sha={SHA_B}&event=push" in path:
                    return {"workflow_runs": [{"id": 40, "path": ".github/workflows/ci.yml"}]}
                if "/actions/runs/40/jobs" in path:
                    return {"jobs": [
                        {"name": "core / pytest", "conclusion": "skipped"},
                        {"name": "ci_gate", "conclusion": "success"},
                    ]}
                raise AssertionError(path)

            rep = ci_canary.run_canary(
                repo="si4ai/agent-efficiency-dashboard",
                root=repo,
                pre_ci_run="10",
                docs_run="20",
                edit_pr="35",
                merge_sha=SHA_B,
                fetch=fake_fetch,
            )
            self.assertTrue(rep["ok"], rep)
            self.assertEqual([c["status"] for c in rep["checks"]], ["PASS"] * 5)
            self.assertIn("GREEN", ci_canary.format_markdown(rep))

    def test_si4ai_cli_check_drift_and_canary_help(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), MILL_TW_WATCH="test", GH_TOKEN="test", AED_TELEMETRY_PATH="off")
        for sub in ("check-drift", "canary"):
            p = subprocess.run(
                [sys.executable, "-m", "si4ai_cli", "ci", sub, "--help"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("--json", p.stdout)


class TestTomlCompatFallback(unittest.TestCase):
    def test_fallback_matches_stdlib_tomllib_on_repo_configs(self) -> None:
        import tomllib
        import _toml_compat as tc

        for rel in ("ci/gate.toml", "ci/core-fixture-gate.toml", "ci/test-select.toml", "pyproject.toml"):
            p = ROOT / rel
            if not p.is_file():
                continue
            raw = p.read_text(encoding="utf-8")
            self.assertEqual(tc._fallback_loads(raw), tomllib.loads(raw), rel)


if __name__ == "__main__":
    unittest.main()

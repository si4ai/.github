"""layer 1 regression tests for the three bugs the aed ci-core canary caught.

1. ci-core.yml pack passed --dist/--name flags that check_pack.py rejects.
2. policy #1 left pytest_py311/pytest_py313 on when a caller gate.toml listed
   them as flagged jobs turned on by a path rule.
3. workflow-templates carried title-cased labels that fail strict hygiene in
   product repos that have no repo-local allow list.
"""
from __future__ import annotations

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

import gate_plan as gp  # noqa: E402

CORE = ROOT / ".github" / "workflows" / "ci-core.yml"
PACK = ROOT / ".github" / "workflows" / "pack.yml"
SELF_CI = ROOT / ".github" / "workflows" / "ci.yml"


def _job_block(text: str, job: str) -> str:
    lines = text.splitlines()
    start = lines.index(f"  {job}:")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            end = i
            break
    return "\n".join(lines[start:end])


class TestPackInvocationMatchesPackYml(unittest.TestCase):
    def test_ci_core_pack_uses_positional_dist_and_pack_env(self) -> None:
        pack = _job_block(CORE.read_text(encoding="utf-8"), "pack")
        self.assertIn("tools/check_pack.py\" dist", pack)
        self.assertNotIn("--dist", pack)
        self.assertNotIn("--name", pack)
        self.assertNotIn("--cli", pack)
        self.assertNotIn("--packages", pack)
        for var in ("SI4AI_PACK_DIST", "SI4AI_PACK_PACKAGES", "SI4AI_PACK_SRC", "SI4AI_PACK_SDIST_EXTRA"):
            self.assertIn(var + ":", pack, var)
            self.assertIn(var + ":", PACK.read_text(encoding="utf-8"), var)
        self.assertIn("fetch-depth: 0", pack)
        self.assertIn("python -m build", pack)

    def test_check_pack_rejects_the_old_flag_invocation(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(TOOLS / "check_pack.py"), "--dist", "dist", "--name", "x"],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_live_fixture_runs_pack_strict(self) -> None:
        ci = SELF_CI.read_text(encoding="utf-8")
        fixture = _job_block(ci, "core_fixture")
        self.assertIn("uses: ./.github/workflows/ci-core.yml", fixture)
        self.assertIn("pack_fixture: true", fixture)
        self.assertIn("pack_strict: true", fixture)
        self.assertIn("dist_name: si4ai-pack-fixture", fixture)
        gate = (ROOT / "ci" / "core-fixture-gate.toml").read_text(encoding="utf-8")
        self.assertIn('"pack"', gate)
        core = CORE.read_text(encoding="utf-8")
        self.assertIn("pack_fixture:", core)

    def test_pack_fixture_package_passes_check_pack(self) -> None:
        # The fixtures jobs run bare python without the build package; the live
        # core_fixture / pack job installs build and runs this same check.
        if subprocess.run(
            [sys.executable, "-c", "import build"], capture_output=True
        ).returncode != 0:
            self.skipTest("build module not installed")
        src = ROOT / "tests" / "fixtures" / "pack_repo"
        self.assertTrue((src / "pyproject.toml").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "fixture"
            shutil.copytree(src, work)
            env = dict(os.environ)
            env.update({
                "SI4AI_CHECK_ROOT": str(work),
                "SI4AI_PACK_DIST": "si4ai-pack-fixture",
                "SI4AI_PACK_PACKAGES": "si4ai_pack_fixture",
                "SI4AI_PACK_SRC": "src",
                "MILL_PRIVATE_NAMES_REQUIRED": "0",
            })
            ident = ["-c", "user.name=builder", "-c", "user.email=builder@users.noreply.github.com"]
            subprocess.run(["git", "init", "-q"], cwd=work, check=True)
            subprocess.run(["git", "add", "-A"], cwd=work, check=True)
            subprocess.run(["git", *ident, "commit", "-q", "-m", "pack fixture"], cwd=work, check=True)
            build = subprocess.run(
                [sys.executable, "-m", "build", "--outdir", "dist", "."],
                cwd=work, capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            proc = subprocess.run(
                [sys.executable, str(TOOLS / "check_pack.py"), "dist"],
                cwd=work, env=env, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("OK: wheel, sdist, and git tip passed", proc.stdout)


class TestPolicy1DropsFlaggedMatrixJobs(unittest.TestCase):
    CFG = {
        "always": ["reuse", "hygiene", "hidden_code"],
        "flagged": ["pytest", "pytest_py311", "pytest_py313", "pack", "actionlint"],
    }
    ON = {
        "pytest": "true",
        "pytest_py311": "true",
        "pytest_py313": "true",
        "pack": "true",
        "actionlint": "true",
    }
    ORDINARY = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "ci/adopt-ci-core"}

    def test_flagged_matrix_jobs_drop_when_matrix_not_full(self) -> None:
        flags = dict(self.ON, python_matrix_full="false")
        jobs = gp.plan(flags, self.ORDINARY, self.CFG, core_matrix=True)
        self.assertIn("pytest", jobs)
        self.assertIn("pack", jobs)
        self.assertNotIn("pytest_py311", jobs)
        self.assertNotIn("pytest_py313", jobs)

    def test_flagged_matrix_jobs_stay_when_matrix_full(self) -> None:
        flags = dict(self.ON, python_matrix_full="true")
        jobs = gp.plan(flags, self.ORDINARY, self.CFG, core_matrix=True)
        self.assertIn("pytest_py311", jobs)
        self.assertIn("pytest_py313", jobs)

    def test_flagged_matrix_jobs_stay_on_fold_push_and_schedule(self) -> None:
        flags = dict(self.ON, python_matrix_full="false")
        cases = [
            {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/0.5.0"},
            {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"},
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"},
            {"EVENT_NAME": "schedule"},
        ]
        for env in cases:
            with self.subTest(env=env):
                jobs = gp.plan(flags, env, self.CFG, core_matrix=True)
                self.assertIn("pytest_py311", jobs)
                self.assertIn("pytest_py313", jobs)

    def test_release_branch_pr_drops_flagged_matrix_jobs(self) -> None:
        flags = dict(self.ON, python_matrix_full="false")
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.5.0", "PR_HEAD_REF": "feat/x"}
        jobs = gp.plan(flags, env, self.CFG, core_matrix=True)
        self.assertNotIn("pytest_py311", jobs)
        self.assertNotIn("pytest_py313", jobs)


class TestWorkflowTemplatesPassStrictHygiene(unittest.TestCase):
    def test_templates_pass_strict_hygiene_with_only_common_allow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "workflow-templates", root / "workflow-templates")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            proc = subprocess.run(
                [sys.executable, str(TOOLS / "check_hygiene.py"), "--root", str(root), "--staged", "--strict"],
                cwd=root, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("no findings", proc.stdout)


if __name__ == "__main__":
    unittest.main()

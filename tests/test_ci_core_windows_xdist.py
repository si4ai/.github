"""ci-core.yml pytest_windows runs the full Windows suite in parallel under a 30 minute cap."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / ".github" / "workflows" / "ci-core.yml"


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


def _step_script(block: str, step: str) -> str:
    lines = block.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


class TestWindowsPytestParallel(unittest.TestCase):
    def setUp(self) -> None:
        self.block = _job_block(CORE.read_text(encoding="utf-8"), "pytest_windows")

    def test_windows_job_timeout_is_30_minutes(self) -> None:
        self.assertIn("\n    timeout-minutes: 30\n", "\n" + self.block)
        self.assertNotIn("timeout-minutes: 20", self.block)

    def test_windows_step_installs_xdist_and_runs_full_suite_in_parallel(self) -> None:
        script = _step_script(self.block, "Install and run Windows pytest")
        self.assertIn("import xdist", script)
        self.assertIn("pip install --quiet pytest-xdist", script)
        self.assertIn("python -m pytest -q -n auto\n", script)

    def _run(self, **env: str) -> list[str]:
        script = _step_script(self.block, "Install and run Windows pytest")
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python"
            log = Path(tmp) / "calls.log"
            stub.write_text(
                '#!/usr/bin/env bash\n'
                'if [ "$1" = "-c" ]; then exit 0; fi\n'
                'if [ "$1" = "-" ]; then cat >/dev/null; exit 0; fi\n'
                'printf "%s\\n" "$*" >> "$STUB_LOG"\n',
                encoding="utf-8",
            )
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            full_env = dict(os.environ)
            full_env.update(
                PATH=tmp + os.pathsep + os.environ.get("PATH", ""),
                STUB_LOG=str(log),
                INSTALL_EXTRA="",
                PYTEST_ARGS="",
                OS_MODE="",
                OS_TESTS="[]",
                OS_SCOPE="",
                SCOPE_MODE="",
            )
            full_env.update(env)
            proc = subprocess.run(["bash", "-c", script], env=full_env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
            return [c for c in calls if not c.startswith("-m pip ")]

    def test_full_scope_runs_with_n_auto(self) -> None:
        self.assertEqual(self._run(SCOPE_MODE="full"), ["-m pytest -q -n auto"])

    def test_pytest_args_without_n_gets_n_auto(self) -> None:
        self.assertEqual(
            self._run(PYTEST_ARGS="tests/test_ci_core_fixture.py"),
            ["-m pytest -q -n auto tests/test_ci_core_fixture.py"],
        )

    def test_pytest_args_with_explicit_n_is_respected(self) -> None:
        self.assertEqual(self._run(PYTEST_ARGS="-n 0 tests/x.py"), ["-m pytest -q -n 0 tests/x.py"])
        self.assertEqual(
            self._run(PYTEST_ARGS="--numprocesses=2 tests/x.py"),
            ["-m pytest -q --numprocesses=2 tests/x.py"],
        )

    def test_selected_windows_tests_stay_serial(self) -> None:
        self.assertEqual(self._run(OS_MODE="selected", OS_TESTS='["tests/test_a.py"]'), [])


if __name__ == "__main__":
    unittest.main()

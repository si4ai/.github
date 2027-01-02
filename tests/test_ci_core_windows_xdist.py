"""ci-core.yml pytest_windows runs the full Windows suite in parallel under a 30 minute cap."""
from __future__ import annotations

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

    def test_pytest_args_add_n_auto_unless_caller_passes_n(self) -> None:
        script = _step_script(self.block, "Install and run Windows pytest")
        args_branch = script.split('if [ -n "$PYTEST_ARGS" ]; then', 1)[1].split("exit $?", 1)[0]
        self.assertIn('XDIST_ARGS="-n auto"', args_branch)
        self.assertIn('-n|-n?*|--numprocesses|--numprocesses=*) XDIST_ARGS="" ;;', args_branch)
        self.assertIn("python -m pytest -q $XDIST_ARGS $PYTEST_ARGS", args_branch)

    def test_selected_windows_tests_stay_serial(self) -> None:
        script = _step_script(self.block, "Install and run Windows pytest")
        selected = script.split("exit $?", 2)[2]
        self.assertIn('"pytest", "-q"', selected)
        self.assertNotIn("-n auto", selected)


if __name__ == "__main__":
    unittest.main()

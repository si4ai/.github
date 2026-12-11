"""Windows fixtures run only on merges into main."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import gate_plan as gp  # noqa: E402

CI = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, str]:
    text = CI.read_text(encoding="utf-8")
    jobs: dict[str, list[str]] = {}
    name = None
    for line in text.splitlines():
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            name = line.strip().rstrip(":")
            jobs[name] = [line]
            continue
        if name is not None:
            if line.startswith("  ") or not line.strip():
                jobs[name].append(line)
            else:
                name = None
    return {k: "\n".join(v) for k, v in jobs.items()}


class WindowsOnMain(unittest.TestCase):
    def test_fixtures_windows_runs_only_when_base_is_main(self):
        job = _jobs()["fixtures_windows"]
        self.assertIn("runs-on: windows-latest", job)
        # The job runs exactly when the gate plans it, including the push to main.
        self.assertIn("needs: select", job)
        self.assertIn("if: contains(fromJSON(needs.select.outputs.plan || '[]'), 'fixtures_windows')", job)
        self.assertIn("fixtures_windows", gp.load_config(CI.parent.parent.parent).get("into_main", []))
        self.assertIn("python -m unittest discover -s tests -v", job)
        self.assertNotIn("continue-on-error", job)

    def test_linux_fixtures_are_not_limited_to_main(self):
        job = _jobs()["fixtures"]
        self.assertIn("ubuntu-24.04", job)
        self.assertNotIn("windows-latest", job)
        self.assertNotIn("github.base_ref == 'main'", job)

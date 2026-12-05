"""Windows fixtures run only on merges into main."""
from __future__ import annotations

import unittest
from pathlib import Path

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
        self.assertIn("github.base_ref == 'main'", job)
        self.assertIn("github.event.merge_group.base_ref == 'refs/heads/main'", job)
        self.assertIn("python -m unittest discover -s tests -v", job)
        self.assertNotIn("continue-on-error", job)

    def test_linux_fixtures_still_run_on_every_event(self):
        job = _jobs()["fixtures"]
        self.assertIn("ubuntu-24.04", job)
        self.assertNotIn("windows-latest", job)
        self.assertNotIn("github.base_ref == 'main'", job)

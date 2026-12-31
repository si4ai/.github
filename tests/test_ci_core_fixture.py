"""lightweight smoke test executed by the live ci-core.yml runner fixture."""
from __future__ import annotations

import platform
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestCiCoreLiveFixture(unittest.TestCase):
    def test_ci_core_workflow_exists_and_python_is_supported(self) -> None:
        self.assertTrue((ROOT / ".github" / "workflows" / "ci-core.yml").is_file())
        self.assertGreaterEqual(sys.version_info[:2], (3, 10))
        self.assertIn(platform.system().lower(), ("linux", "windows", "darwin"))


if __name__ == "__main__":
    unittest.main()

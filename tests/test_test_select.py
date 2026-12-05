"""Behavior of ci/test_select.py against the real path map.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ci.test_select import KNOWN_JOBS, load_map, select_jobs  # noqa: E402

MAP = ROOT / "ci" / "test-select.toml"


class PathMap(unittest.TestCase):
    def setUp(self):
        self.rules, self.jobs = load_map(MAP)

    def test_known_jobs_match_the_map(self):
        self.assertEqual(set(self.jobs), set(KNOWN_JOBS))

    def test_docs_readme_and_license_select_nothing(self):
        paths = ["README.md", "docs/release-flow.md", "docs/ci-setup.md", "LICENSE"]
        self.assertEqual(select_jobs(paths, self.rules), set())

    def test_scripts_tests_workflows_and_templates_select_fixtures(self):
        for path in (
            "tools/check_pr_text.py",
            "tests/test_fixtures.py",
            "tests/fixtures/pr_clean.json",
            "ci/test-select.toml",
            ".github/workflows/ci.yml",
            ".github/pull_request_template.md",
            "templates/dependabot.yml",
        ):
            self.assertEqual(select_jobs([path], self.rules), {"fixtures"}, path)

    def test_every_file_a_test_reads_is_selected(self):
        # these are read by path in tests/, so a change to one must run them
        for rel in (
            ".github/pull_request_template.md",
            "templates/dependabot.yml",
            "ci/hygiene.toml",
        ):
            self.assertTrue((ROOT / rel).is_file(), rel)
            self.assertEqual(select_jobs([rel], self.rules), {"fixtures"}, rel)


WORKFLOWS = ROOT / ".github" / "workflows"


class JobLevelSkips(unittest.TestCase):
    def test_fixtures_skips_at_the_job_and_fails_closed(self):
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("needs.select.outputs.fixtures == 'true'", text)
        self.assertIn("needs.select.result != 'success'", text)

    def test_validator_runs_only_on_merges_into_main(self):
        text = (WORKFLOWS / "validator_self.yml").read_text(encoding="utf-8")
        self.assertIn("github.base_ref == 'main'", text)
        self.assertIn("github.event.merge_group.base_ref == 'refs/heads/main'", text)


if __name__ == "__main__":
    unittest.main()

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
        # Card 1485: the validator job is in ci.yml and runs only when
        # planned. si4ai/.github PRs into main merge on green CI with no
        # Validator Pass, so this repo's plan never names it, not even for
        # a merge into main or its queue entry.
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("contains(fromJSON(needs.select.outputs.plan || '[]'), 'validator')", text)
        sys.path.insert(0, str(ROOT / "tools"))
        import gate_plan
        cfg = gate_plan.load_config(ROOT)
        card = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.2.3", "PR_HEAD_REF": "card/x"}
        self.assertNotIn("validator", gate_plan.plan({}, card, cfg))
        self.assertNotIn("validator", gate_plan.plan({}, dict(card, PR_BASE_REF="main"), cfg))
        self.assertNotIn("validator", gate_plan.plan({}, {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"}, cfg))
        self.assertNotIn("validator", gate_plan.plan({}, {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/release/0.2.3"}, cfg))


if __name__ == "__main__":
    unittest.main()

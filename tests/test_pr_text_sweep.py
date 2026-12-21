"""Unit tests for check_pr_text.py sweep filtering (--state, --since-hours)."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import check_pr_text as cpt  # noqa: E402


class SweepFiltering(unittest.TestCase):
    def test_sweep_texts_applies_state_and_since(self) -> None:
        calls: list[str] = []

        def fake_all(url: str, _token: str) -> list:
            calls.append(url)
            if "/issues?" in url:
                return [{"number": 12, "title": "Clean PR", "body": "ok", "pull_request": {}, "user": {"login": "dev"}}]
            if "/pulls/12/reviews" in url:
                return [
                    {"id": 1, "body": "old review", "submitted_at": "2026-12-01T00:00:00Z"},
                    {"id": 2, "body": "fresh review", "submitted_at": "2026-12-20T00:00:00Z"},
                ]
            return []

        with mock.patch.object(cpt, "_all", side_effect=fake_all):
            texts = cpt.sweep_texts("si4ai/example", "tok", state="open", since="2026-12-19T00:00:00Z")

        self.assertTrue(any("/issues?state=open&per_page=100&since=2026-12-19T00:00:00Z" in u for u in calls))
        self.assertTrue(any("/issues/comments?per_page=100&since=2026-12-19T00:00:00Z" in u for u in calls))
        self.assertTrue(any("/pulls/comments?per_page=100&since=2026-12-19T00:00:00Z" in u for u in calls))
        wheres = [t[0] for t in texts]
        self.assertNotIn("PR #12 review 1", wheres)
        self.assertIn("PR #12 review 2", wheres)

    def test_main_sweep_parses_state_and_since_hours(self) -> None:
        got: dict[str, str] = {}

        def fake_sweep(repo: str, token: str, *, state: str = "all", since: str = "") -> list:
            got.update(repo=repo, state=state, since=since)
            return []

        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "si4ai/example", "GITHUB_TOKEN": "t"}, clear=False),                 mock.patch.object(cpt, "sweep_texts", side_effect=fake_sweep),                 contextlib.redirect_stdout(io.StringIO()):
            rc = cpt.main(["sweep", "--state", "open", "--since-hours", "48"])

        self.assertEqual(rc, 0)
        self.assertEqual(got["state"], "open")
        self.assertTrue(got["since"].endswith("Z"))

    def test_main_sweep_default_keeps_all_state(self) -> None:
        got: dict[str, str] = {}

        def fake_sweep(repo: str, token: str, *, state: str = "all", since: str = "") -> list:
            got.update(repo=repo, state=state, since=since)
            return []

        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "si4ai/example", "GITHUB_TOKEN": "t"}, clear=False),                 mock.patch.object(cpt, "sweep_texts", side_effect=fake_sweep),                 contextlib.redirect_stdout(io.StringIO()):
            rc = cpt.main(["sweep"])

        self.assertEqual(rc, 0)
        self.assertEqual(got["state"], "all")
        self.assertEqual(got["since"], "")


if __name__ == "__main__":
    unittest.main()

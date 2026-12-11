"""Fixture checks for tools/ci_gate_jobs.py: one verdict per job across its attempts.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import ci_gate_jobs as gj  # noqa: E402


def attempt(n, conclusion, done, name="pytest_windows", status="completed"):
    return {"name": name, "conclusion": conclusion, "status": status, "workflow": "",
            "attempt": n, "completed_at": done, "id": n}


def verdict(*jobs):
    return {j["name"]: j["conclusion"] for j in gj.collapse(list(jobs))}


class Collapse(unittest.TestCase):
    def test_a_later_cancelled_attempt_does_not_hide_a_pass(self):
        self.assertEqual(verdict(attempt(1, "success", "a"), attempt(2, "cancelled", "b")), {"pytest_windows": "success"})

    def test_a_later_skipped_attempt_does_not_hide_a_pass(self):
        self.assertEqual(verdict(attempt(1, "success", "a"), attempt(2, "skipped", "b")), {"pytest_windows": "success"})

    def test_a_later_failure_overrides_an_earlier_pass(self):
        self.assertEqual(verdict(attempt(1, "success", "a"), attempt(2, "failure", "b")), {"pytest_windows": "failure"})

    def test_a_later_timed_out_attempt_overrides_an_earlier_pass(self):
        self.assertEqual(verdict(attempt(1, "success", "a"), attempt(2, "timed_out", "b")), {"pytest_windows": "timed_out"})

    def test_a_later_success_replaces_an_earlier_failure(self):
        self.assertEqual(verdict(attempt(1, "failure", "a"), attempt(2, "success", "b")), {"pytest_windows": "success"})

    def test_cancelled_with_nothing_conclusive_stays_cancelled(self):
        self.assertEqual(verdict(attempt(1, "cancelled", "a")), {"pytest_windows": "cancelled"})

    def test_skipped_alone_stays_skipped(self):
        self.assertEqual(verdict(attempt(1, "skipped", "a")), {"pytest_windows": "skipped"})

    def test_a_running_rerun_stays_so_the_gate_waits(self):
        jobs = gj.collapse([attempt(1, "success", "a"), attempt(2, "", "", status="in_progress")])
        self.assertEqual(jobs[0]["status"], "in_progress")

    def test_jobs_are_collapsed_separately_in_first_seen_order(self):
        jobs = gj.collapse([attempt(1, "success", "a", "x"), attempt(1, "failure", "a", "y"), attempt(2, "cancelled", "b", "x")])
        self.assertEqual([(j["name"], j["conclusion"]) for j in jobs], [("x", "success"), ("y", "failure")])

    def test_api_rows_become_job_dicts(self):
        rows = [{"name": "w", "run_attempt": 2, "conclusion": None, "status": "queued", "id": 5}]
        self.assertEqual(gj.jobs_from_api(rows)[0]["attempt"], 2)
        self.assertEqual(gj.jobs_from_api(rows)[0]["conclusion"], "")


if __name__ == "__main__":
    unittest.main()

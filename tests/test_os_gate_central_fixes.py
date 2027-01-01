"""Shared os_gate and CI fixes: stale rerun artifacts, template permissions,
empty leg records fail closed, select_for_changes docstring, job-name matching,
and the opt-in rco_reports input on ci-core.yml."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import gate_plan as gp  # noqa: E402
import reuse_pass as rp  # noqa: E402
import run_os_pytest as rop  # noqa: E402

WF = ROOT / ".github" / "workflows"


def _job_block(text: str, job: str) -> str:
    start = text.index("\n  " + job + ":\n")
    rest = text[start + 1:]
    lines = rest.splitlines(keepends=True)
    out = [lines[0]]
    for line in lines[1:]:
        if line.startswith("  ") and not line.startswith("   ") and line.strip().endswith(":"):
            break
        out.append(line)
    return "".join(out)


class TestStaleRerunArtifacts(unittest.TestCase):
    def test_every_leg_artifact_and_file_is_scoped_to_run_attempt(self) -> None:
        text = (WF / "pytest_os.yml").read_text(encoding="utf-8")
        for kind in ("started", "outcome"):
            self.assertEqual(
                text.count("os-leg-" + "$" + "{{ matrix.os }}-" + "$" + "{{ matrix.python-version }}-" + kind
                           + "-a" + "$" + "{{ github.run_attempt }}"),
                3,
            )
            self.assertEqual(text.count(".a" + "$" + "{{ github.run_attempt }}." + kind), 3)
            self.assertEqual(text.count(".a" + "$" + "GITHUB_RUN_ATTEMPT." + kind), 3)
        self.assertNotIn("-started\n", text)
        self.assertIn("pattern: os-leg-*", text)

    def test_windows_timeout_has_headroom(self) -> None:
        text = (WF / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn("timeout-minutes: 35", _job_block(text, "pytest_windows"))
        self.assertIn("timeout-minutes: 25", _job_block(text, "pytest_macos"))
        self.assertIn("timeout-minutes: 25", _job_block(text, "pytest_linux_arm64"))

    def _needs(self) -> dict:
        return {
            "select": {"result": "success"},
            "pytest_windows": {"result": "success", "outputs": {"started": "true"}},
            "pytest_macos": {"result": "skipped"},
            "pytest_linux_arm64": {"result": "success"},
        }

    def test_rerun_success_beats_stale_attempt_one_cancelled(self) -> None:
        # rco fold run: attempt 1 windows 3.13 timed out (outcome=cancelled);
        # attempt 2 (rerun failed jobs) passed it; 3.12 and arm64 passed on attempt 1.
        files = {
            "windows-3.13.a1.started": "started=true\n",
            "windows-3.13.a1.outcome": "outcome=cancelled\n",
            "windows-3.13.a2.started": "started=true\n",
            "windows-3.13.a2.outcome": "outcome=success\n",
            "windows-3.12.a1.started": "started=true\n",
            "windows-3.12.a1.outcome": "outcome=success\n",
            "linux_arm64-3.13.a1.started": "started=true\n",
            "linux_arm64-3.13.a1.outcome": "outcome=success\n",
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in files.items():
                (Path(td) / name).write_text(body, encoding="utf-8")
            legs = rop.load_leg_records(td)
        self.assertEqual(legs["windows-3.13"]["outcome"], "success")
        errs, _, _ = rop.judge_os_legs(self._needs(), legs, ["3.12", "3.13"], defer_unavailable=True,
                                       download_outcome="success")
        self.assertEqual(errs, [])

    def test_rerun_failure_is_not_hidden_by_older_success(self) -> None:
        files = {
            "windows-3.13.a1.started": "started=true\n",
            "windows-3.13.a1.outcome": "outcome=success\n",
            "windows-3.13.a2.started": "started=true\n",
            "windows-3.13.a2.outcome": "outcome=failure\n",
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in files.items():
                (Path(td) / name).write_text(body, encoding="utf-8")
            legs = rop.load_leg_records(td)
        self.assertEqual(legs["windows-3.13"]["outcome"], "failure")

    def test_rerun_started_without_outcome_does_not_borrow_old_outcome(self) -> None:
        files = {
            "windows-3.13.a1.started": "started=true\n",
            "windows-3.13.a1.outcome": "outcome=success\n",
            "windows-3.13.a2.started": "started=true\n",
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in files.items():
                (Path(td) / name).write_text(body, encoding="utf-8")
            legs = rop.load_leg_records(td)
        self.assertEqual(legs["windows-3.13"], {"started": "true", "outcome": ""})

    def test_legacy_names_without_attempt_still_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "windows-3.10.started").write_text("started=true\n", encoding="utf-8")
            (Path(td) / "windows-3.10.outcome").write_text("outcome=failure\n", encoding="utf-8")
            legs = rop.load_leg_records(td)
        self.assertEqual(legs, {"windows-3.10": {"started": "true", "outcome": "failure"}})


class TestTemplatePermissions(unittest.TestCase):
    def test_daily_os_template_grants_what_pytest_os_jobs_request(self) -> None:
        tmpl = (ROOT / "workflow-templates" / "pytest-os.yml").read_text(encoding="utf-8")
        shared = (WF / "pytest_os.yml").read_text(encoding="utf-8")
        for perm in ("actions: read", "checks: read", "pull-requests: read"):
            self.assertIn(perm, shared)
            top = tmpl.split("\npermissions:\n", 1)[1].split("\njobs:\n", 1)[0]
            self.assertIn(perm, top)
            call = tmpl.split("    permissions:\n", 1)[1].split("    uses:", 1)[0]
            self.assertIn(perm, call)


class TestEmptyRecordsFailClosed(unittest.TestCase):
    def test_failed_windows_job_without_records_is_red_when_download_succeeds(self) -> None:
        needs = {"select": {"result": "success"}, "pytest_windows": {"result": "failure"}}
        errs, notices, _ = rop.judge_os_legs(needs, {}, ["3.10", "3.13"], defer_unavailable=True,
                                             download_outcome="success")
        self.assertTrue(errs)
        self.assertEqual(notices, [])

    def test_started_job_without_records_is_red_even_if_result_masked(self) -> None:
        # continue-on-error can report result=success after a failure.
        needs = {"select": {"result": "success"},
                 "pytest_windows": {"result": "success", "outputs": {"started": "true"}}}
        errs, notices, _ = rop.judge_os_legs(needs, {}, ["3.10"], defer_unavailable=True,
                                             download_outcome="success")
        self.assertTrue(errs)
        self.assertEqual(notices, [])

    def test_one_missing_leg_on_failed_job_is_red(self) -> None:
        needs = {"select": {"result": "success"}, "pytest_windows": {"result": "failure"}}
        legs = {"windows-3.13": {"started": "true", "outcome": "success"}}
        errs, _, _ = rop.judge_os_legs(needs, legs, ["3.10", "3.13"], defer_unavailable=True,
                                       download_outcome="success")
        self.assertTrue(errs)
        self.assertIn("windows-3.10", " ".join(errs))

    def test_never_started_cancelled_job_still_defers(self) -> None:
        needs = {"select": {"result": "success"}, "pytest_windows": {"result": "cancelled"}}
        errs, notices, _ = rop.judge_os_legs(needs, {}, ["3.10"], defer_unavailable=True,
                                             download_outcome="success")
        self.assertEqual(errs, [])
        self.assertTrue(notices)


class TestSelectForChangesDocstring(unittest.TestCase):
    def test_docstring_matches_zero_test_fallback_to_full(self) -> None:
        doc = gp.select_for_changes.__doc__ or ""
        self.assertIn("returns 0 tests", doc)
        self.assertNotIn("explicit empty selection", doc)
        self.assertIn('falls back to ' + chr(39) + 'full', ' '.join(doc.split()))


class TestJobNameMatching(unittest.TestCase):
    def test_known_core_prefixes_and_legacy_names_match(self) -> None:
        self.assertTrue(rp.job_name_matches("pytest", "pytest"))
        self.assertTrue(rp.job_name_matches("core / pytest", "pytest"))
        self.assertTrue(rp.job_name_matches("core_fixture / pytest", "pytest"))
        self.assertTrue(rp.job_name_matches("core / pack", "pack"))
        self.assertTrue(rp.job_name_matches("pack / build_pack", "pack"))

    def test_unrelated_prefix_does_not_match(self) -> None:
        self.assertFalse(rp.job_name_matches("lint / pytest", "pytest"))
        self.assertFalse(rp.job_name_matches("docs / pack", "pack"))
        self.assertFalse(rp.job_name_matches("other / core / pytest", "pytest"))
        self.assertFalse(rp.job_name_matches("core / pytest_py311", "pytest"))


class TestCoreRcoReportsInput(unittest.TestCase):
    def test_rco_reports_is_opt_in_default_false_on_ci_core(self) -> None:
        text = (WF / "ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("\n      rco_reports:\n", text)
        inputs = text.split("\n      rco_reports:\n", 1)[1].split("\n    outputs:", 1)[0]
        self.assertIn("type: boolean", inputs)
        self.assertIn("default: false", inputs)
        hyg = _job_block(text, "hygiene")
        self.assertIn("python -m rco.notice_report", hyg)
        self.assertIn("--format markdown", hyg)
        for line in hyg.splitlines():
            if "rco" in line and line.strip().startswith("if:"):
                self.assertIn("inputs.rco_reports", line)
        self.assertIn("if: inputs.rco_reports\n", hyg)
        self.assertIn("pull-requests: read", hyg)

    def test_reports_steps_match_shared_hygiene_workflow(self) -> None:
        core = (WF / "ci-core.yml").read_text(encoding="utf-8")
        hyg = (WF / "hygiene.yml").read_text(encoding="utf-8")
        for marker in ("python -m rco.notice_report", "run diff.md diff", "run affected.md tests"):
            self.assertIn(marker, hyg)
            self.assertIn(marker, core)


if __name__ == "__main__":
    unittest.main()

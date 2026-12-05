"""tools/gate_plan.py: select plans the jobs, ci_gate judges them.

The job lists come from a caller's ci/gate.toml; the fixture is the one
repo-context-optimizer keeps. The expectations are that repo's own gate
tests, so moving its copy here changes no plan.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

import gate_plan as gp  # noqa: E402

FIXTURE = HERE / "fixtures" / "gate" / "caller_gate.toml"
CFG = gp.tomllib.loads(FIXTURE.read_text(encoding="utf-8"))
PR = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.2.3", "PR_HEAD_REF": "card/x"}
JOBS = ["select", "pytest", "package", "pr_text", "update_store", "hygiene", "hygiene_report", "role_trailer_report"]


def needs(planned, override=None):
    out = {j: {"result": "success" if j == "select" or j in planned else "skipped"} for j in JOBS}
    out.update(override or {})
    return out


class Plan(unittest.TestCase):
    def test_docs_only_pull_request_plans_only_always_on_jobs(self) -> None:
        self.assertEqual(gp.plan({}, PR, CFG), ["hygiene", "hygiene_report", "pr_text", "role_trailer_report"])

    def test_flags_and_event_rules(self) -> None:
        flags = {"pytest": "true", "notice_report": "true", "diff_affected_report": "true", "config_tamper": "true"}
        queue = gp.plan(flags, {"EVENT_NAME": "merge_group"}, CFG)
        self.assertIn("pytest", queue)
        self.assertIn("validator_checks", queue)
        for off in ("notice_report", "diff_affected_report", "pr_text"):
            self.assertNotIn(off, queue)
        pull = gp.plan(flags, PR, CFG)
        self.assertIn("notice_report", pull)
        self.assertIn("diff_affected_report", pull)
        self.assertIn("update_store", gp.plan({}, {"EVENT_NAME": "push"}, CFG))

    def test_a_fold_into_main_plans_the_fold_job_and_a_card_pr_does_not(self) -> None:
        fold = dict(PR, PR_BASE_REF="main", PR_HEAD_REF="release/0.2.3")
        self.assertIn("validator_checks", gp.plan({}, fold, CFG))
        self.assertIn("validator_checks", gp.plan({}, dict(fold, PR_BASE_REF="refs/heads/main", PR_HEAD_REF="refs/heads/release/9"), CFG))
        self.assertNotIn("validator_checks", gp.plan({}, dict(fold, PR_HEAD_REF="card/x"), CFG))
        self.assertNotIn("validator_checks", gp.plan({}, PR, CFG))

    def test_into_main_jobs_follow_the_base_of_a_pull_request_or_queue_entry(self) -> None:
        cfg = {"into_main": ["fixtures_windows"]}
        self.assertEqual(gp.plan({}, dict(PR, PR_BASE_REF="main"), cfg), ["fixtures_windows"])
        self.assertEqual(gp.plan({}, {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"}, cfg), ["fixtures_windows"])
        self.assertEqual(gp.plan({}, PR, cfg), [])
        self.assertEqual(gp.plan({}, {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/release/9"}, cfg), [])
        self.assertEqual(gp.plan({}, {"EVENT_NAME": "push", "PR_BASE_REF": "main"}, cfg), [])

    def test_an_unset_flag_plans_no_flagged_job(self) -> None:
        self.assertNotIn("pytest", gp.plan({"pytest": "false"}, PR, CFG))

    def test_an_empty_config_plans_nothing(self) -> None:
        self.assertEqual(gp.plan({"pytest": "true"}, PR, {}), [])

    def test_load_config_reads_the_callers_file_and_a_missing_one_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(gp.load_config(root), {})
            (root / "ci").mkdir()
            (root / "ci" / "gate.toml").write_text('always = ["a"]\n', encoding="utf-8")
            self.assertEqual(gp.load_config(root), {"always": ["a"]})
            (root / "ci" / "gate.toml").write_text("always = [\n", encoding="utf-8")
            with self.assertRaises(gp.tomllib.TOMLDecodeError):
                gp.load_config(root)


class Judge(unittest.TestCase):
    def test_green_only_when_results_match_the_plan(self) -> None:
        planned = gp.plan({"pytest": "true"}, PR, CFG)
        self.assertEqual(gp.judge(needs(planned), planned), [])
        self.assertTrue(gp.judge(needs(planned, {"pytest": {"result": "failure"}}), planned))
        self.assertTrue(gp.judge(needs(planned, {"pytest": {"result": "cancelled"}}), planned))
        self.assertTrue(gp.judge(needs(planned, {"package": {"result": "success"}}), planned))

    def test_crashed_select_is_red_not_green_with_skips(self) -> None:
        crashed = {j: {"result": "skipped"} for j in JOBS}
        crashed["select"] = {"result": "failure"}
        self.assertTrue(gp.judge(crashed, None))

    def test_a_planned_job_the_gate_does_not_need_is_red(self) -> None:
        self.assertTrue(gp.judge({"select": {"result": "success"}}, ["pytest"]))


class Cli(unittest.TestCase):
    def run_cli(self, argv, env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            code = gp.main(["gate_plan.py", *argv])
        return code, out.getvalue()

    def test_plan_prints_and_writes_the_output_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ci").mkdir()
            (root / "ci" / "gate.toml").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
            dest = root / "out.txt"
            env = dict(PR, SELECTED=json.dumps({"pytest": "true"}), GITHUB_OUTPUT=str(dest))
            code, text = self.run_cli(["--root", str(root), "plan"], env)
            self.assertEqual(code, 0)
            line = text.strip()
            self.assertTrue(line.startswith("plan="))
            self.assertIn("pytest", json.loads(line[len("plan="):]))
            self.assertEqual(dest.read_text(encoding="utf-8").strip(), line)

    def test_judge_exit_code_follows_the_verdict(self) -> None:
        planned = ["pytest"]
        ok = {"NEEDS": json.dumps(needs(planned)), "PLAN": json.dumps(planned)}
        self.assertEqual(self.run_cli(["judge"], ok)[0], 0)
        bad = {"NEEDS": json.dumps(needs(planned, {"pytest": {"result": "failure"}})), "PLAN": json.dumps(planned)}
        code, text = self.run_cli(["judge"], bad)
        self.assertEqual(code, 1)
        self.assertIn("ci_gate: RED", text)
        self.assertEqual(self.run_cli(["judge"], {"NEEDS": "{}"})[0], 1)

    def test_a_missing_command_is_a_usage_error(self) -> None:
        self.assertEqual(self.run_cli([], {})[0], 2)
        self.assertEqual(self.run_cli(["--root"], {})[0], 2)


if __name__ == "__main__":
    unittest.main()

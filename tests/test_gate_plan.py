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

sys.path.insert(0, str(HERE))
import test_reuse_pass as trp  # noqa: E402  (the fake GitHub API of the reuse lookup)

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


MAIN_CFG = {"always": ["a"], "into_main": ["win"], "event_jobs": {"push": ["p"]}}


class IntoMain(unittest.TestCase):
    """into_main: planned only on a pull request, merge group or push whose target is main."""

    def plan(self, **env):
        return gp.plan({}, env, MAIN_CFG)

    def test_pull_request_onto_main_plans_it_and_onto_a_release_branch_does_not(self) -> None:
        self.assertEqual(self.plan(EVENT_NAME="pull_request", PR_BASE_REF="main"), ["a", "win"])
        self.assertEqual(self.plan(EVENT_NAME="pull_request", PR_BASE_REF="refs/heads/main"), ["a", "win"])
        self.assertEqual(self.plan(EVENT_NAME="pull_request", PR_BASE_REF="release/0.3"), ["a"])
        self.assertEqual(self.plan(EVENT_NAME="pull_request", GITHUB_BASE_REF="main"), ["a", "win"])
        self.assertEqual(self.plan(EVENT_NAME="pull_request", PR_BASE_REF="release/0.3", GITHUB_BASE_REF="main"), ["a"])

    def test_merge_group_follows_its_base(self) -> None:
        self.assertEqual(self.plan(EVENT_NAME="merge_group", MQ_BASE_REF="refs/heads/main"), ["a", "win"])
        self.assertEqual(self.plan(EVENT_NAME="merge_group", MQ_BASE_REF="refs/heads/release/0.3"), ["a"])
        queue = "refs/heads/gh-readonly-queue/main/pr-12-" + "f" * 40
        self.assertEqual(self.plan(EVENT_NAME="merge_group", GITHUB_REF=queue), ["a", "win"])
        queue = "refs/heads/gh-readonly-queue/release/0.3/pr-12-" + "f" * 40
        self.assertEqual(self.plan(EVENT_NAME="merge_group", GITHUB_REF=queue), ["a"])
        self.assertEqual(self.plan(EVENT_NAME="merge_group"), ["a"])

    def test_push_to_main_plans_it_and_other_pushes_do_not(self) -> None:
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/heads/main"), ["a", "p", "win"])
        self.assertEqual(self.plan(EVENT_NAME="push", PUSH_REF="refs/heads/main"), ["a", "p", "win"])
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/heads/release/0.3"), ["a", "p"])
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/tags/main"), ["a", "p"])

    def test_other_events_never_plan_it(self) -> None:
        for event in ("workflow_dispatch", "schedule", "pull_request_target", ""):
            with self.subTest(event=event):
                self.assertEqual(self.plan(EVENT_NAME=event, PR_BASE_REF="main", GITHUB_REF="refs/heads/main"), ["a"])

    def test_a_config_without_the_key_plans_as_before(self) -> None:
        for env in (dict(PR, PR_BASE_REF="main"), {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"},
                    {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}):
            with self.subTest(env=env):
                legacy = {k: v for k, v in CFG.items() if k != "into_main"}
                self.assertNotIn("into_main", CFG)
                self.assertEqual(gp.plan({"pytest": "true"}, env, legacy), gp.plan({"pytest": "true"}, env, CFG))
        self.assertEqual(gp.plan({}, dict(PR, PR_BASE_REF="main"), {"always": ["a"]}), ["a"])

    def test_the_md2xarticle_draft_config_plans_the_same(self) -> None:
        """The draft gate.toml this key was ported from, with its own expectations."""
        cfg = gp.tomllib.loads(
            'always = ["hygiene", "pytest"]\n'
            'into_main = ["pytest_windows", "package_windows"]\n'
            'event_jobs.pull_request = ["pr_text"]\n'
            '[fold]\njob = "pytest_full"\nbase = "main"\nhead_prefix = "release/"\n'
        )
        base = {"hygiene", "pytest"}
        win = {"pytest_windows", "package_windows"}
        p = lambda **e: set(gp.plan({}, e, cfg))  # noqa: E731
        self.assertEqual(p(EVENT_NAME="pull_request", PR_BASE_REF="release/0.3", PR_HEAD_REF="card/x"), base | {"pr_text"})
        self.assertEqual(p(EVENT_NAME="pull_request", PR_BASE_REF="main", PR_HEAD_REF="card/x"), base | {"pr_text"} | win)
        self.assertIn("pytest_full", p(EVENT_NAME="pull_request", PR_BASE_REF="main", PR_HEAD_REF="release/0.3"))
        self.assertEqual(p(EVENT_NAME="merge_group", MQ_BASE_REF="refs/heads/release/0.3"), base)
        self.assertEqual(p(EVENT_NAME="merge_group", MQ_BASE_REF="refs/heads/main"), base | win)


# ---- the judge and a job reuse-pass skipped ----------------------------------

JOB = trp.JOB
LINK = f"https://github.com/{trp.REPO}/actions/runs/500/job/1"
REUSE_ENV = dict(trp.ENV, REUSED=json.dumps({JOB: LINK}), REUSE_KEYS=json.dumps({JOB: trp.KEY}))
OLDER, NEWER = "2026-12-10T10:00:00Z", "2026-12-10T11:00:00Z"


def reuse_needs(job_result="skipped", reuse_result="success"):
    return {"select": {"result": "success"}, "reuse": {"result": reuse_result}, JOB: {"result": job_result}}


class ReuseJudge(unittest.TestCase):
    PLANNED = ["reuse", JOB]

    def verdict(self, api, env=None, needs=None):
        logs: list[str] = []
        needs = needs or reuse_needs()
        ok, probs = gp.verify_reuse(needs, self.PLANNED, env or REUSE_ENV, fetch=api, log=logs.append)
        return gp.judge(needs, self.PLANNED, ok) + probs, ok

    def test_a_reuse_skip_with_valid_evidence_passes(self) -> None:
        probs, ok = self.verdict(trp.Api([trp.cr(1, "success", OLDER)]))
        self.assertEqual(probs, [])
        self.assertEqual(ok, {JOB})

    def test_a_skip_without_evidence_fails(self) -> None:
        def no_api(path):
            raise AssertionError("no evidence must not call the API: " + path)

        for env in ({k: v for k, v in REUSE_ENV.items() if k != "REUSED"},
                    dict(REUSE_ENV, REUSED=json.dumps({JOB: ""})),
                    dict(REUSE_ENV, REUSED=json.dumps({"other_job": LINK}))):
            with self.subTest(env=env.get("REUSED")):
                probs, ok = self.verdict(no_api, env)
                self.assertEqual(ok, set())
                self.assertIn(f"{JOB} is skipped, expected success", probs)

    def test_evidence_with_no_job_link_or_no_key_fails(self) -> None:
        api = trp.Api([trp.cr(1, "success", OLDER)])
        for env, why in ((dict(REUSE_ENV, REUSED=json.dumps({JOB: "passed earlier"})), "names no workflow job"),
                         (dict(REUSE_ENV, REUSE_KEYS="{}"), "no fingerprint key"),
                         (dict(REUSE_ENV, REUSED="[not json"), "not a JSON object")):
            with self.subTest(why=why):
                probs, ok = self.verdict(api, env)
                self.assertEqual(ok, set())
                self.assertTrue(any(why in p for p in probs), probs)

    def test_evidence_pointing_at_a_failed_run_fails(self) -> None:
        probs, ok = self.verdict(trp.Api([trp.cr(1, "failure", OLDER)]))
        self.assertEqual(ok, set())
        self.assertTrue(probs)
        probs, ok = self.verdict(trp.Api([trp.cr(1, "success", OLDER)], job_conclusion="failure"))
        self.assertEqual(ok, set())

    def test_evidence_pointing_at_another_fingerprint_fails(self) -> None:
        other = trp.rp.key_for(JOB, dict(trp.COMPS, tree="z" * 40))
        probs, ok = self.verdict(trp.Api([trp.cr(1, "success", OLDER)], key=other))
        self.assertEqual(ok, set())
        self.assertIn(f"{JOB} is skipped, expected success", probs)

    def test_a_newer_failure_beats_an_older_pass(self) -> None:
        api = trp.Api([trp.cr(1, "success", OLDER), trp.cr(2, "failure", NEWER)])
        probs, ok = self.verdict(api)
        self.assertEqual(ok, set())
        self.assertTrue(any("no passing run" in p for p in probs), probs)

    def test_a_link_that_is_not_the_newest_pass_fails(self) -> None:
        api = trp.Api([trp.cr(1, "success", OLDER), trp.cr(2, "success", NEWER)])
        probs, ok = self.verdict(api)
        self.assertEqual(ok, set())
        self.assertTrue(any("not the newest passing run" in p for p in probs), probs)

    def test_a_lookup_error_fails_closed(self) -> None:
        for exc in (trp.rp.RateLimited("GitHub API rate limit, resets at 12:00:00 UTC"),
                    trp.rp.ApiError("GitHub API error: status 500"), KeyError("check_runs")):
            def boom(path, exc=exc):
                raise exc

            with self.subTest(exc=type(exc).__name__):
                probs, ok = self.verdict(boom)
                self.assertEqual(ok, set())
                self.assertTrue(any("reuse check failed" in p for p in probs), probs)

    def test_a_failed_reuse_job_or_a_never_skip_event_refuses_every_claim(self) -> None:
        def no_api(path):
            raise AssertionError(path)

        probs, ok = self.verdict(no_api, needs=reuse_needs(reuse_result="failure"))
        self.assertEqual(ok, set())
        for over in ({"EVENT_NAME": "workflow_dispatch"}, {"EVENT_NAME": "pull_request_target"},
                     {"PR_BASE_REF": "main"}, {"PR_HEAD_REPO": "someone/example"}):
            with self.subTest(over=over):
                probs, ok = self.verdict(no_api, dict(REUSE_ENV, **over))
                self.assertEqual(ok, set())
                self.assertTrue(any("no reuse skip counts" in p for p in probs), probs)

    def test_proof_only_excuses_a_skip(self) -> None:
        api = trp.Api([trp.cr(1, "success", OLDER)])
        for result in ("failure", "cancelled"):
            with self.subTest(result=result):
                probs, ok = self.verdict(api, needs=reuse_needs(job_result=result))
                self.assertEqual(ok, set())
                self.assertIn(f"{JOB} is {result}, expected success", probs)
        unplanned = {"select": {"result": "success"}, "reuse": {"result": "success"}, JOB: {"result": "skipped"}}
        self.assertEqual(gp.judge(unplanned, ["reuse"], {JOB}), [])
        self.assertTrue(gp.judge(dict(unplanned, **{JOB: {"result": "success"}}), ["reuse"], {JOB}))


    def test_push_and_tag_reuse_earlier_merge_group_pass_without_pr_number(self) -> None:
        mq_sha = "d" * 40
        tree_key = trp.rp.key_for(JOB, dict(trp.COMPS, base="none"))
        mq_link = f"https://github.com/{trp.REPO}/actions/runs/500/job/7"
        wf_runs = [{
            "head_sha": mq_sha,
            "event": "merge_group",
            "repository": {"full_name": trp.REPO},
            "head_repository": {"full_name": trp.REPO},
            "head_commit": {"tree_id": trp.COMPS["tree"]},
        }]
        api = trp.Api(
            [trp.cr(7, "success", OLDER, sha=mq_sha)],
            key=tree_key,
            run_over={"event": "merge_group", "path": trp.WF + "@refs/heads/gh-readonly-queue/main/pr-9"},
            workflow_runs=wf_runs,
        )
        for push_ref in ("refs/heads/main", "refs/tags/v0.3.4"):
            with self.subTest(push_ref=push_ref):
                env = {
                    "EVENT_NAME": "push",
                    "PUSH_REF": push_ref,
                    "GITHUB_REPOSITORY": trp.REPO,
                    "HEAD_SHA": trp.HEAD,
                    "GH_TOKEN": "x",
                    "REUSED": json.dumps({JOB: mq_link}),
                    "REUSE_KEYS": json.dumps({JOB: tree_key}),
                }
                probs, ok = self.verdict(api, env=env)
                self.assertEqual(probs, [])
                self.assertEqual(ok, {JOB})

    def test_push_with_different_tree_or_newer_failure_fails_closed(self) -> None:
        mq_sha = "d" * 40
        tree_key = trp.rp.key_for(JOB, dict(trp.COMPS, base="none"))
        mq_link = f"https://github.com/{trp.REPO}/actions/runs/500/job/7"
        wf_runs = [{
            "head_sha": mq_sha,
            "event": "merge_group",
            "repository": {"full_name": trp.REPO},
            "head_repository": {"full_name": trp.REPO},
            "head_commit": {"tree_id": trp.COMPS["tree"]},
        }]
        api = trp.Api(
            [trp.cr(7, "success", OLDER, sha=mq_sha), trp.cr(8, "failure", NEWER, sha=trp.HEAD)],
            key=tree_key,
            run_over={"event": "merge_group"},
            workflow_runs=wf_runs,
        )
        env = {
            "EVENT_NAME": "push",
            "PUSH_REF": "refs/tags/v0.3.4",
            "GITHUB_REPOSITORY": trp.REPO,
            "HEAD_SHA": trp.HEAD,
            "GH_TOKEN": "x",
            "REUSED": json.dumps({JOB: mq_link}),
            "REUSE_KEYS": json.dumps({JOB: tree_key}),
        }
        probs, ok = self.verdict(api, env=env)
        self.assertEqual(ok, set())
        self.assertTrue(any("no passing run" in p for p in probs), probs)

    def test_cli_judge_without_reuse_env_calls_no_api(self) -> None:
        planned = ["pytest"]
        env = {"NEEDS": json.dumps(needs(planned, {"pytest": {"result": "skipped"}})), "PLAN": json.dumps(planned)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(gp.rp, "http_fetch", side_effect=AssertionError("no API")):
            self.assertEqual(gp.main(["gate_plan.py", "judge"]), 1)
        self.assertIn("pytest is skipped, expected success", out.getvalue())


if __name__ == "__main__":
    unittest.main()


TAG_CFG = {"always": ["a"], "into_main": ["win"], "tag": ["full"]}


class ReleaseTag(unittest.TestCase):
    """tag: planned only on a push of a v* tag, so release.yml reruns the full suites."""

    def plan(self, **env):
        return gp.plan({}, env, TAG_CFG)

    def test_a_v_tag_push_plans_it(self) -> None:
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/tags/v0.8.22"), ["a", "full"])
        self.assertEqual(self.plan(EVENT_NAME="push", PUSH_REF="refs/tags/v1.0.0"), ["a", "full"])

    def test_branch_pushes_other_tags_and_other_events_do_not(self) -> None:
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/heads/main"), ["a", "win"])
        self.assertEqual(self.plan(EVENT_NAME="push", GITHUB_REF="refs/tags/nightly"), ["a"])
        self.assertEqual(self.plan(EVENT_NAME="pull_request", GITHUB_REF="refs/tags/v1.0.0"), ["a"])
        self.assertEqual(self.plan(EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/tags/v1.0.0"), ["a"])


class FoldJobsList(unittest.TestCase):
    """[fold] jobs: several jobs planned together on a fold into main."""

    CFG = {"always": ["a"], "fold": {"jobs": ["full_x", "full_y"], "base": "main", "head_prefix": "release/"}}

    def test_a_fold_plans_every_listed_job(self) -> None:
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/0.8.22"}
        self.assertEqual(gp.plan({}, env, self.CFG), ["a", "full_x", "full_y"])

    def test_a_card_pr_plans_none_of_them(self) -> None:
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.8.22", "PR_HEAD_REF": "card/x"}
        self.assertEqual(gp.plan({}, env, self.CFG), ["a"])

    def test_job_and_jobs_together(self) -> None:
        cfg = {"fold": {"job": "v", "jobs": ["w"]}}
        env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/1"}
        self.assertEqual(gp.plan({}, env, cfg), ["v", "w"])

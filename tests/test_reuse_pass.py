"""Fixture checks for tools/reuse_pass.py, the skip-a-passed-job lookup.

Run: python3 -m unittest discover -s tests -v

The API is a fake, so no network. A job is skipped only when an identical
run already passed: same fingerprint, a success, read back through the API
from this repository's own pull_request run.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import reuse_pass as rp  # noqa: E402

REPO = "si4ai/example"
HEAD = "a" * 40
OLD = "b" * 40
JOB = "pytest_sql_run"
WF = ".github/workflows/ci.yml"
COMPS = {"os": "Linux-X64", "image": "ubuntu24-20261201.1", "py": "3.12.9", "tree": "t" * 40,
         "wf": "w" * 40, "lock": "l" * 64, "base": "c" * 40}
KEY = rp.key_for(JOB, COMPS)
ENV = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/1.0", "PR_NUMBER": "9",
       "PR_HEAD_REPO": REPO, "GITHUB_REPOSITORY": REPO, "HEAD_SHA": HEAD, "GH_TOKEN": "x"}


def cr(cid, conclusion, done, sha=HEAD, run_id=500, name=JOB, status="completed"):
    url = f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}"
    return {"id": cid, "name": name, "status": status, "conclusion": conclusion, "completed_at": done,
            "head_sha": sha, "html_url": url, "details_url": url}


class Api:
    """A fake GitHub: pull request commits, check runs per sha, runs and jobs."""

    def __init__(self, runs, pr_commits=None, key=KEY, run_over=None, job_conclusion="success", step_ok="success",
                 workflow_runs=None):
        self.runs = runs
        self.pr_commits = pr_commits or [(HEAD, "T1")]
        self.key, self.job_conclusion, self.step_ok = key, job_conclusion, step_ok
        self.run_over = run_over or {}
        self.workflow_runs = workflow_runs or []
        self.calls: list[str] = []

    def __call__(self, path):
        self.calls.append(path)
        if "/pulls/9/commits" in path:
            return [{"sha": s, "commit": {"tree": {"sha": t}}} for s, t in self.pr_commits]
        if "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            rows = [r for r in self.runs if r["head_sha"] == sha]
            return {"total_count": len(rows), "check_runs": rows}
        if "/actions/runs?" in path or "/actions/workflows/" in path:
            return {"workflow_runs": list(self.workflow_runs)}
        if "/actions/runs/" in path:
            run = {"repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                   "event": "pull_request", "path": WF + "@refs/pull/9/merge"}
            run.update(self.run_over)
            return run
        if "/actions/jobs/" in path:
            return {"conclusion": self.job_conclusion,
                    "steps": [{"name": "setup", "conclusion": "success"},
                              {"name": self.key, "conclusion": self.step_ok}]}
        raise AssertionError(path)


def find(api, keys=None):
    logs: list[str] = []
    out = rp.find(api, REPO, "9", HEAD, [JOB], keys or {JOB: KEY}, WF, log=logs.append)
    return out[JOB], logs


def pair(newer):
    return Api([cr(1, "success", "2026-12-10T10:00:00Z"), newer])


class Decision(unittest.TestCase):
    def test_passed_on_the_same_fingerprint_is_reused_and_linked(self):
        run, logs = find(Api([cr(1, "success", "2026-12-10T10:00:00Z")]))
        self.assertEqual(run["id"], 1)
        self.assertTrue(any("passed earlier" in line and "/actions/runs/500/job/1" in line for line in logs))

    def test_a_different_fingerprint_is_not_reused(self):
        other = rp.key_for(JOB, dict(COMPS, tree="z" * 40))
        run, logs = find(Api([cr(1, "success", "2026-12-10T10:00:00Z")], key=other))
        self.assertIsNone(run)
        self.assertIn("different key", logs[0])

    def test_every_fingerprint_part_changes_the_key(self):
        for part in COMPS:
            with self.subTest(part=part):
                self.assertNotEqual(rp.key_for(JOB, dict(COMPS, **{part: "changed"})), KEY)
        self.assertNotEqual(rp.key_for("pytest_sql", COMPS), KEY)

    def test_an_empty_part_makes_no_key(self):
        self.assertEqual(rp.key_for(JOB, dict(COMPS, image="-")), "")
        run, logs = find(Api([cr(1, "success", "2026-12-10T10:00:00Z")]), keys={JOB: ""})
        self.assertIsNone(run)
        self.assertIn("no usable key", logs[0])

    def test_only_a_failure_earlier_means_run(self):
        run, logs = find(Api([cr(1, "failure", "2026-12-10T10:00:00Z")]))
        self.assertIsNone(run)
        self.assertIn("newest conclusive run is failure", logs[0])

    def test_no_prior_run_means_run(self):
        run, logs = find(Api([]))
        self.assertIsNone(run)
        self.assertIn("no earlier conclusive run", logs[0])


class Errors(unittest.TestCase):
    def run_main(self, fetch):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rp.main(["--jobs", JOB], env=dict(ENV, RUNNER_OS="Linux"), fetch=fetch, root=ROOT)
        return code, buf.getvalue()

    def test_a_rate_limit_fails_red_with_the_reset_time(self):
        def limited(path):
            raise rp.RateLimited("GitHub API rate limit, resets at 10:00:00 UTC (in 5s) (status 403)")

        code, out = self.run_main(limited)
        self.assertEqual(code, 1)
        self.assertIn("reuse failed: GitHub API rate limit, resets at", out)

    def test_http_403_rate_limit_is_told_apart_from_a_permission_error(self):
        def opener(code, headers, body):
            def urlopen(req, timeout=0):
                raise urllib.error.HTTPError(req.full_url, code, "x", headers, io.BytesIO(body))
            return urlopen

        original = rp.urllib.request.urlopen
        try:
            rp.urllib.request.urlopen = opener(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}, b"{}")
            with self.assertRaisesRegex(rp.RateLimited, "resets at 00:00:00 UTC"):
                rp.http_fetch("/x", "t")
            rp.urllib.request.urlopen = opener(403, {}, b'{"message":"Resource not accessible"}')
            with self.assertRaises(rp.ApiError) as ctx:
                rp.http_fetch("/x", "t")
            self.assertNotIsInstance(ctx.exception, rp.RateLimited)
        finally:
            rp.urllib.request.urlopen = original

    def test_an_api_error_fails_red(self):
        def broken(path):
            raise rp.ApiError("GitHub API error: status 500")

        code, out = self.run_main(broken)
        self.assertEqual(code, 1)
        self.assertIn("reuse failed", out)


class NewestConclusive(unittest.TestCase):
    def test_a_newer_failure_overrides_an_older_pass(self):
        run, logs = find(pair(cr(2, "failure", "2026-12-10T11:00:00Z")))
        self.assertIsNone(run)
        self.assertIn("newest conclusive run is failure", logs[0])

    def test_a_newer_cancelled_run_does_not_hide_an_older_pass(self):
        run, _ = find(pair(cr(2, "cancelled", "2026-12-10T11:00:00Z")))
        self.assertEqual(run["id"], 1)

    def test_a_newer_skipped_run_does_not_hide_an_older_pass(self):
        run, _ = find(pair(cr(2, "skipped", "2026-12-10T11:00:00Z")))
        self.assertEqual(run["id"], 1)

    def test_a_newer_success_is_the_one_linked(self):
        run, _ = find(pair(cr(2, "success", "2026-12-10T11:00:00Z", run_id=501)))
        self.assertEqual(run["id"], 2)

    def test_an_unfinished_rerun_is_ignored(self):
        run, _ = find(pair(cr(2, None, "", status="in_progress")))
        self.assertEqual(run["id"], 1)


class EarlierRunIsVerified(unittest.TestCase):
    def test_must_be_this_repos_own_pull_request_run(self):
        cases = [
            ({"event": "pull_request_target"}, "event is pull_request_target"),
            ({"event": "workflow_dispatch"}, "event is workflow_dispatch"),
            ({"head_repository": {"full_name": "someone/example"}}, "not from this repository"),
            ({"repository": {"full_name": "other/example"}}, "not from this repository"),
            ({"path": ".github/workflows/rco.yml@refs/heads/x"}, "another workflow"),
        ]
        for over, why in cases:
            with self.subTest(over=over):
                run, logs = find(Api([cr(1, "success", "2026-12-10T10:00:00Z")], run_over=over))
                self.assertIsNone(run)
                self.assertIn(why, logs[0])

    def test_the_job_must_have_succeeded_and_recorded_the_key_step(self):
        runs = [cr(1, "success", "2026-12-10T10:00:00Z")]
        self.assertIsNone(find(Api(runs, job_conclusion="failure"))[0])
        self.assertIsNone(find(Api(runs, step_ok="skipped"))[0])

    def test_a_check_run_with_no_workflow_link_is_not_trusted(self):
        row = cr(1, "success", "2026-12-10T10:00:00Z")
        row["details_url"] = "https://example.com/check/1"
        run, logs = find(Api([row]))
        self.assertIsNone(run)
        self.assertIn("no earlier conclusive run", logs[0])

    def test_nothing_a_job_wrote_is_read(self):
        api = Api([cr(1, "success", "2026-12-10T10:00:00Z")])
        find(api)
        self.assertFalse(any("artifact" in c or "cache" in c for c in api.calls))


class WhereToLook(unittest.TestCase):
    def test_a_same_tree_commit_of_the_pull_request_is_searched_too(self):
        api = Api([cr(1, "success", "2026-12-10T10:00:00Z", sha=OLD)], pr_commits=[(OLD, "T1"), (HEAD, "T1")])
        self.assertEqual(find(api)[0]["id"], 1)

    def test_a_commit_with_another_tree_is_not_searched(self):
        api = Api([cr(1, "success", "2026-12-10T10:00:00Z", sha=OLD)], pr_commits=[(OLD, "T0"), (HEAD, "T1")])
        self.assertIsNone(find(api)[0])
        self.assertFalse(any(OLD in c for c in api.calls))

    def test_the_repo_is_never_searched_for_a_matching_tree(self):
        api = Api([])
        find(api)
        self.assertTrue(all("/pulls/9/commits" in c or f"/commits/{HEAD}/check-runs" in c for c in api.calls))


class PolicyNeverSkips(unittest.TestCase):
    def test_these_never_skip_and_call_no_api(self):
        cases = [
            {"EVENT_NAME": "workflow_dispatch"},
            {"EVENT_NAME": "pull_request_target"},
            {"EVENT_NAME": "schedule"},
            {"PR_BASE_REF": "main"},
            {"PR_BASE_REF": ""},
            {"PR_HEAD_REPO": "someone/example"},
        ]

        def no_api(path):
            raise AssertionError("the policy must decide before any API call: " + path)

        for over in cases:
            with self.subTest(over=over), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                env = dict(ENV, GITHUB_OUTPUT=str(out), **over)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = rp.main(["--jobs", JOB], env=env, fetch=no_api, root=ROOT)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out.read_text().split("passed=")[1]), {JOB: ""})
                self.assertIn("every job runs", buf.getvalue())

    def test_the_never_base_is_a_setting(self):
        self.assertEqual(rp.refusal(dict(ENV, PR_BASE_REF="trunk"), never_base="trunk")[:22], "a pull request onto tr")
        self.assertEqual(rp.refusal(dict(ENV, PR_BASE_REF="main"), never_base="trunk"), "")

    def test_a_pull_request_onto_a_release_branch_may_skip(self):
        self.assertEqual(rp.refusal(ENV), "")


class KeysOutput(unittest.TestCase):
    """The lookup also writes keys=, so the shared gate can prove a skip again."""

    def out_lines(self, env, fetch):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                code = rp.main(["--jobs", JOB, "--lock-glob", "tools/common_allow.txt"],
                               env=dict(env, GITHUB_OUTPUT=str(out)), fetch=fetch, root=ROOT)
            return code, out.read_text().splitlines()

    def test_lookup_writes_keys_before_passed(self):
        env = dict(ENV, RUNNER_OS="Linux", RUNNER_ARCH="X64", ImageOS="ubuntu24", ImageVersion="1", PR_BASE_SHA="c" * 40)
        code, lines = self.out_lines(env, Api([]))
        self.assertEqual(code, 0)
        self.assertEqual([line.split("=", 1)[0] for line in lines], ["keys", "passed"])
        keys = json.loads(lines[0].split("=", 1)[1])
        self.assertEqual(list(keys), [JOB])
        self.assertTrue(keys[JOB].startswith(rp.KEY_PREFIX + "job=" + JOB))

    def test_a_never_skip_event_writes_empty_keys(self):
        code, lines = self.out_lines(dict(ENV, EVENT_NAME="workflow_dispatch"), None)
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], "keys={}")


class Fingerprint(unittest.TestCase):
    def repo(self, name, lock="a==1\n", wf="name: ci\n"):
        path = Path(self.tmp.name) / name
        (path / ".github/workflows").mkdir(parents=True)
        (path / "tools/ci-lock").mkdir(parents=True)
        (path / WF).write_text(wf)
        (path / "tools/ci-lock/ci.txt").write_text(lock)
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.com", "PATH": "/usr/bin:/bin"}
        for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
            subprocess.run(["git", *args], cwd=path, check=True, capture_output=True, env=env)
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_components_come_from_the_checkout_and_runner(self):
        env = {"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", "ImageOS": "ubuntu24", "ImageVersion": "1", "PR_BASE_SHA": "c" * 40}
        glob = "tools/ci-lock/*.txt"
        a = rp.components(env, self.repo("a"), WF, glob)
        b = rp.components(env, self.repo("b", lock="a==2\n"), WF, glob)
        c = rp.components(env, self.repo("c", wf="name: other\n"), WF, glob)
        self.assertNotEqual(a["lock"], b["lock"])
        self.assertNotEqual(a["tree"], b["tree"])
        self.assertEqual(a["wf"], b["wf"])
        self.assertNotEqual(a["wf"], c["wf"])
        self.assertEqual(a["lock"], c["lock"])
        self.assertEqual((a["os"], a["image"], a["base"]), ("Linux-X64", "ubuntu24-1", "c" * 40))




class TreeFingerprintReuse(unittest.TestCase):
    """merge_group, push to main, and v* tag pushes reuse passes by tree fingerprint without PR_NUMBER."""

    TREE_KEY = rp.key_for(JOB, dict(COMPS, base="none"))

    def test_merge_group_and_push_are_allowed_by_policy(self):
        self.assertEqual(rp.refusal({"EVENT_NAME": "merge_group"}), "")
        self.assertEqual(rp.refusal({"EVENT_NAME": "push"}), "")

    def test_push_reuses_earlier_merge_group_pass_on_same_tree_without_pr_number(self):
        mq_sha = "d" * 40
        wf_runs = [{
            "head_sha": mq_sha,
            "event": "merge_group",
            "repository": {"full_name": REPO},
            "head_repository": {"full_name": REPO},
            "head_commit": {"tree_id": COMPS["tree"]},
        }]
        api = Api(
            [cr(7, "success", "2026-12-20T10:00:00Z", sha=mq_sha)],
            key=self.TREE_KEY,
            run_over={"event": "merge_group", "path": WF + "@refs/heads/gh-readonly-queue/main/pr-9"},
            workflow_runs=wf_runs,
        )
        logs: list[str] = []
        out = rp.find(api, REPO, "", HEAD, [JOB], {JOB: self.TREE_KEY}, WF, log=logs.append)
        self.assertEqual(out[JOB]["id"], 7)

    def test_push_ignores_workflow_runs_with_other_tree_or_fork(self):
        other_sha = "e" * 40
        wf_runs = [
            {
                "head_sha": other_sha,
                "event": "merge_group",
                "repository": {"full_name": REPO},
                "head_repository": {"full_name": REPO},
                "head_commit": {"tree_id": "9" * 40},
            },
            {
                "head_sha": "f" * 40,
                "event": "pull_request",
                "repository": {"full_name": REPO},
                "head_repository": {"full_name": "someone/example"},
                "head_commit": {"tree_id": COMPS["tree"]},
            },
        ]
        api = Api(
            [cr(8, "success", "2026-12-20T10:00:00Z", sha=other_sha)],
            key=self.TREE_KEY,
            run_over={"event": "merge_group"},
            workflow_runs=wf_runs,
        )
        out = rp.find(api, REPO, "", HEAD, [JOB], {JOB: self.TREE_KEY}, WF, log=lambda _m: None)
        self.assertIsNone(out[JOB])
        self.assertFalse(any(other_sha in c for c in api.calls))

    def test_components_uses_none_base_for_tree_events(self):
        env_push = {"EVENT_NAME": "push", "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64",
                    "ImageOS": "ubuntu24", "ImageVersion": "1"}
        comps_push = rp.components(env_push, ROOT, WF, "tools/common_allow.txt")
        self.assertEqual(comps_push["base"], "none")
        self.assertTrue(rp.key_for(JOB, comps_push).startswith(rp.KEY_PREFIX))
        env_pr = dict(env_push, EVENT_NAME="pull_request")
        comps_pr = rp.components(env_pr, ROOT, WF, "tools/common_allow.txt")
        self.assertEqual(comps_pr["base"], "")
        self.assertEqual(rp.key_for(JOB, comps_pr), "")

if __name__ == "__main__":
    unittest.main()

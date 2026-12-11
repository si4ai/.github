"""Fixture checks for tools/validator_carry.py, the Validator Pass carry-forward.

Run: python3 -m unittest discover -s tests -v

The API is a fake, so no network. Only a success `validator` status created by
si4ai-validator[bot] on this pull request's own commits carries, keyed on the
tree (default) or the sha.
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import reuse_pass as rp  # noqa: E402
import validator_carry as vc  # noqa: E402

REPO = "si4ai/example"
OLD, MID, HEAD = "1" * 40, "2" * 40, "3" * 40
APP = {"login": "si4ai-validator[bot]", "type": "Bot"}
PERSON = {"login": "someone", "type": "User"}
LOOKALIKE = {"login": "si4ai-validator[bot]", "type": "User"}


def st(sid, state, creator=APP, at="2026-12-10T10:00:00Z", context="validator"):
    return {"id": sid, "context": context, "state": state, "creator": creator, "created_at": at}


class Api:
    def __init__(self, statuses, trees=None):
        self.statuses = statuses  # sha -> list of statuses
        self.trees = trees or {OLD: "T1", MID: "T0", HEAD: "T1"}
        self.calls: list[str] = []

    def __call__(self, path):
        self.calls.append(path)
        if "/pulls/7/commits" in path:
            return [{"sha": s, "commit": {"tree": {"sha": t}}} for s, t in self.trees.items()]
        if "/statuses" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return self.statuses.get(sha, [])
        raise AssertionError(path)


def run(api, key="tree", head=HEAD):
    return vc.carry(api, REPO, "7", head, key)


class Carry(unittest.TestCase):
    def test_a_pass_on_an_earlier_commit_with_the_same_tree_carries(self):
        self.assertEqual(run(Api({OLD: [st(1, "success")]})), (OLD, ""))

    def test_a_pass_on_the_head_carries(self):
        self.assertEqual(run(Api({HEAD: [st(1, "success")]})), (HEAD, ""))

    def test_the_source_sha_is_named(self):
        source, _ = run(Api({OLD: [st(1, "success")]}))
        self.assertEqual(source, OLD)

    def test_a_commit_with_another_tree_never_carries(self):
        self.assertEqual(run(Api({MID: [st(1, "success")]}))[0], "")

    def test_no_status_means_nothing_carries(self):
        source, why = run(Api({}))
        self.assertEqual(source, "")
        self.assertIn("no validator status", why)

    def test_a_failure_carries_nothing(self):
        source, why = run(Api({OLD: [st(1, "failure")]}))
        self.assertEqual(source, "")
        self.assertIn("is failure", why)

    def test_a_newer_failure_overrides_an_older_pass(self):
        api = Api({OLD: [st(1, "success", at="2026-12-10T10:00:00Z")], HEAD: [st(2, "failure", at="2026-12-10T11:00:00Z")]})
        self.assertEqual(run(api)[0], "")

    def test_a_newer_pass_overrides_an_older_failure(self):
        api = Api({OLD: [st(1, "failure", at="2026-12-10T10:00:00Z")], HEAD: [st(2, "success", at="2026-12-10T11:00:00Z")]})
        self.assertEqual(run(api), (HEAD, ""))


class OnlyTheApp(unittest.TestCase):
    def test_a_validator_status_from_a_person_never_counts(self):
        self.assertEqual(run(Api({OLD: [st(1, "success", PERSON)]}))[0], "")

    def test_the_app_login_with_a_user_type_never_counts(self):
        self.assertEqual(run(Api({OLD: [st(1, "success", LOOKALIKE)]}))[0], "")

    def test_a_status_with_another_context_never_counts(self):
        self.assertEqual(run(Api({OLD: [st(1, "success", context="validator_carry")]}))[0], "")

    def test_a_forged_status_does_not_hide_the_apps_verdict(self):
        api = Api({OLD: [st(2, "failure", PERSON, at="2026-12-10T12:00:00Z"), st(1, "success", at="2026-12-10T10:00:00Z")]})
        self.assertEqual(run(api), (OLD, ""))


class OwnPullRequestOnly(unittest.TestCase):
    def test_only_the_pull_requests_commits_are_asked(self):
        api = Api({OLD: [st(1, "success")]})
        run(api)
        self.assertTrue(all("/pulls/7/commits" in c or "/statuses" in c for c in api.calls))
        status_shas = {c.split("/commits/")[1].split("/")[0] for c in api.calls if "/statuses" in c}
        self.assertEqual(status_shas, {OLD, HEAD})

    def test_a_head_outside_the_pull_request_is_an_error(self):
        with self.assertRaises(rp.ApiError):
            run(Api({}), head="9" * 40)

    def test_a_pull_request_too_big_to_list_is_an_error_not_a_pass(self):
        def big(path):
            return [{"sha": "%040d" % i, "commit": {"tree": {"sha": "T"}}} for i in range(100)]

        with self.assertRaises(rp.ApiError):
            vc.pr_commits(big, REPO, "7")


class Switch(unittest.TestCase):
    def test_key_sha_ignores_an_earlier_same_tree_commit(self):
        self.assertEqual(run(Api({OLD: [st(1, "success")]}), key="sha")[0], "")

    def test_key_sha_accepts_the_head(self):
        self.assertEqual(run(Api({HEAD: [st(1, "success")]}), key="sha"), (HEAD, ""))

    def test_the_default_is_the_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": REPO, "PR_NUMBER": "7", "HEAD_SHA": HEAD,
                   "GITHUB_OUTPUT": str(Path(tmp) / "o")}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(vc.main(env, fetch=Api({OLD: [st(1, "success")]})), 0)
            self.assertIn("CARRIED validator success from " + OLD, buf.getvalue())
            self.assertIn("source_sha=" + OLD, (Path(tmp) / "o").read_text())

    def test_an_unknown_key_is_an_error(self):
        with self.assertRaises(rp.ApiError):
            run(Api({}), key="branch")


class Main(unittest.TestCase):
    def env(self, **over):
        return dict({"EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": REPO, "PR_NUMBER": "7", "HEAD_SHA": HEAD}, **over)

    def call(self, env, fetch):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            return vc.main(env, fetch=fetch), buf.getvalue()

    def test_none_reports_and_passes(self):
        code, out = self.call(self.env(), Api({}))
        self.assertEqual(code, 0)
        self.assertIn("NONE", out)

    def test_a_lookup_error_fails_never_succeeds(self):
        def limited(path):
            raise rp.RateLimited("GitHub API rate limit, resets at 10:00:00 UTC (in 5s) (status 403)")

        code, out = self.call(self.env(), limited)
        self.assertEqual(code, 1)
        self.assertIn("validator_carry failed: GitHub API rate limit", out)

    def test_an_api_error_fails(self):
        def broken(path):
            raise rp.ApiError("GitHub API error: status 500")

        self.assertEqual(self.call(self.env(), broken)[0], 1)

    def test_merge_group_does_nothing_and_asks_no_api(self):
        def no_api(path):
            raise AssertionError(path)

        code, out = self.call(self.env(EVENT_NAME="merge_group"), no_api)
        self.assertEqual(code, 0)
        self.assertIn("NONE", out)
        self.assertIn("posted by the Validator App", out)

    def test_the_check_has_its_own_context_name(self):
        text = (Path(__file__).resolve().parent.parent / ".github/workflows/validator_carry.yml").read_text()
        self.assertIn("\n  validator_carry:\n", text)
        self.assertNotIn("\n  validator:\n", text)
        self.assertNotIn("statuses: write", text)
        self.assertNotIn("secrets.", text)


if __name__ == "__main__":
    unittest.main()

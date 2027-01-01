"""Unit tests for card 1654: self-validation refusal, one verdict per head_sha,
and the public-safe pre-post sanitizer in si4ai validate.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import validate_guard as vg  # noqa: E402
import validator_post as vpost  # noqa: E402
import validator_preflight as vpre  # noqa: E402
import verdict_comment as vc  # noqa: E402
import workflow_common as wc  # noqa: E402

REPO = "si4ai/example"
SHA_A = "a" * 40
SHA_B = "b" * 40
VALIDATOR = {"login": "si4ai-validator[bot]", "type": "Bot"}


def fake_proc(argv: list[str], stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, "")


def commit(login: str = "", name: str = "", message: str = "change") -> dict[str, Any]:
    return {
        "sha": SHA_A,
        "author": {"login": login} if login else None,
        "commit": {"author": {"name": name}, "message": message},
    }


class FakeRunner:
    """Fake gh: PR data, head commit data, statuses, comments; records writes."""

    def __init__(
        self,
        *,
        pr_author: str = "si4ai-builder[bot]",
        body: str = "## Brief\nDo the thing.\n",
        head: dict[str, Any] | None = None,
        statuses: list[dict[str, Any]] | None = None,
        comments: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.pr_author = pr_author
        self.body = body
        self.head = head if head is not None else commit(login="si4ai-builder[bot]")
        self.statuses = statuses or []
        self.comments = comments or {}
        self.calls: list[list[str]] = []

    def runner(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if "-X POST" in joined or "-X PATCH" in joined:
            if "issues/50/comments" in joined:
                return fake_proc(argv, json.dumps({"id": 9001, "html_url": "https://example.invalid/c"}))
            return fake_proc(argv, json.dumps({"id": 77}))
        if f"repos/{REPO}/pulls/50" in joined:
            return fake_proc(argv, json.dumps({
                "head": {"sha": SHA_A, "ref": "card/x"},
                "base": {"ref": "main"},
                "user": {"login": self.pr_author},
                "body": self.body,
                "state": "open",
            }))
        if joined.endswith(f"repos/{REPO}/commits/{SHA_A}") or joined.endswith(f"repos/{REPO}/commits/{SHA_B}"):
            return fake_proc(argv, json.dumps(self.head))
        if "/statuses" in joined:
            return fake_proc(argv, json.dumps(self.statuses))
        if "issues/50/comments" in joined:
            sha = SHA_A
            return fake_proc(argv, json.dumps(self.comments.get(sha, [])))
        if "check-runs" in joined:
            return fake_proc(argv, json.dumps({"check_runs": []}))
        return fake_proc(argv, "")

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if "-X POST" in " ".join(c) or "-X PATCH" in " ".join(c)]


def as_role(role: str | None) -> Any:
    env = {k: v for k, v in os.environ.items() if k not in ("SI4AI_GH_APP_ROLE", "GITHUB_ACTOR")}
    if role:
        env["SI4AI_GH_APP_ROLE"] = role
    return mock.patch.dict(os.environ, env, clear=True)


def post_args(extra: list[str] | None = None, sha: str = SHA_A) -> Any:
    return vpost.build_parser().parse_args([
        "--repo", REPO, "--sha", sha, "--pr", "50", "--state", "success",
        "--description", "Pass", "--skip-mail", *(extra or []),
    ])


class TestNormalize(unittest.TestCase):
    def test_roles_from_logins_and_names(self) -> None:
        for value, want in (
            ("si4ai-builder[bot]", "builder"),
            ("app/si4ai-builder", "builder"),
            ("Builder", "builder"),
            ("si4ai-wall-ui[bot]", "wall-ui"),
            ("", ""),
        ):
            with self.subTest(value=value):
                self.assertEqual(vg.normalize_role(value), want)

    def test_brief_author_markers(self) -> None:
        self.assertEqual(vg.brief_authors("Brief-author: builder\n"), ["builder"])
        self.assertEqual(vg.brief_authors("- brief author: si4ai-gardener[bot]\n"), ["gardener"])
        self.assertEqual(vg.brief_authors("Briefed-by: @builder\n"), ["builder"])
        self.assertEqual(vg.brief_authors("Auth" + "or: builder\n"), ["builder"])
        self.assertEqual(vg.brief_authors("text\nRole: builder\n"), ["builder"])
        self.assertEqual(vg.brief_authors("Brief-author: gardener\nRole: builder\n"), ["gardener"])
        self.assertEqual(vg.brief_authors("## Brief\nno marker\n"), [])

    def test_acting_role_sources(self) -> None:
        self.assertEqual(vg.acting_role({"SI4AI_GH_APP_ROLE": "validator"}, git_user_name=lambda: ""), "validator")
        self.assertEqual(vg.acting_role({}, git_user_name=lambda: "si4ai-builder[bot]\n"), "builder")
        self.assertEqual(vg.acting_role({"GITHUB_ACTOR": "si4ai-validator[bot]"}, git_user_name=lambda: "someone"), "validator")
        self.assertEqual(vg.acting_role({}, git_user_name=lambda: ""), "")


class TestSelfValidation(unittest.TestCase):
    def _preflight(self, h: FakeRunner, tmp: str) -> dict[str, Any]:
        args = vpre.build_parser().parse_args(["--repo", REPO, "--pr", "50", "--workdir", tmp])
        return vpre.run_preflight(args, runner=h.runner, which_fn=lambda name: None)

    def test_preflight_refuses_pr_author(self) -> None:
        h = FakeRunner(pr_author="si4ai-builder[bot]", head=commit(name="other"), body="## Brief\nx\n")
        with as_role("builder"), tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                self._preflight(h, tmp)
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertIn("refused self-validation", str(ctx.exception))
        self.assertIn("PR author", str(ctx.exception))
        self.assertIn("independent role", str(ctx.exception))

    def test_post_refuses_pr_author_and_posts_nothing(self) -> None:
        h = FakeRunner(pr_author="app/si4ai-builder", head=commit(name="other"), body="## Brief\nx\n")
        with as_role("builder"):
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                vpost.run_post(post_args(), runner=h.runner)
        self.assertNotEqual(ctx.exception.exit_code, 0)
        self.assertIn("PR author", str(ctx.exception))
        self.assertEqual(h.writes(), [])

    def test_post_refuses_latest_commit_author(self) -> None:
        h = FakeRunner(pr_author="si4ai-release[bot]", head=commit(login="si4ai-builder[bot]"))
        with as_role("builder"):
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                vpost.run_post(post_args(), runner=h.runner)
        self.assertIn("latest commit author", str(ctx.exception))
        self.assertEqual(h.writes(), [])

    def test_preflight_refuses_latest_commit_role_trailer(self) -> None:
        h = FakeRunner(
            pr_author="si4ai-release[bot]",
            head=commit(name="shared identity", message="fix\n\nRole: builder\n"),
            body="## Brief\nx\n",
        )
        with as_role("builder"), tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                self._preflight(h, tmp)
        self.assertIn("latest commit author", str(ctx.exception))

    def test_post_refuses_brief_author_marker(self) -> None:
        h = FakeRunner(
            pr_author="si4ai-release[bot]",
            head=commit(login="si4ai-release[bot]"),
            body="## Brief\nx\n\nBrief-author: validator\n",
        )
        with as_role("validator"):
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                vpost.run_post(post_args(), runner=h.runner)
        self.assertIn("brief author", str(ctx.exception))
        self.assertEqual(h.writes(), [])

    def test_preflight_refuses_role_trailer_as_brief_marker(self) -> None:
        h = FakeRunner(
            pr_author="si4ai-release[bot]",
            head=commit(login="si4ai-release[bot]"),
            body="## Brief\nx\n\nRole: validator\n",
        )
        with as_role("validator"), tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(vg.SelfValidationRefused) as ctx:
                self._preflight(h, tmp)
        self.assertIn("brief author", str(ctx.exception))

    def test_different_role_passes_post(self) -> None:
        h = FakeRunner(pr_author="si4ai-builder[bot]", body="## Brief\nx\n\nRole: builder\n")
        with as_role("validator"):
            res = vpost.run_post(post_args(), runner=h.runner)
        self.assertEqual(res["acting_role"], "validator")
        self.assertTrue(res["posted_new"])
        self.assertEqual(len(h.writes()), 1)

    def test_different_role_passes_preflight_guard(self) -> None:
        h = FakeRunner(pr_author="si4ai-builder[bot]", body="## Brief\nx\n\nRole: builder\n")
        with as_role("validator"):
            res = vg.check_not_self(REPO, pr=50, sha=SHA_A, runner=h.runner)
        self.assertEqual(res["acting_role"], "validator")
        self.assertIn("brief author", res["checked"])

    def test_unknown_acting_role_fails_closed(self) -> None:
        h = FakeRunner()
        with as_role(None), mock.patch.object(vg, "_git_user_name", lambda: ""):
            with self.assertRaises(wc.WorkflowError) as ctx:
                vpost.run_post(post_args(), runner=h.runner)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("SI4AI_GH_APP_ROLE", str(ctx.exception))
        self.assertEqual(h.writes(), [])

    def test_cli_exit_code_is_nonzero_on_refusal(self) -> None:
        h = FakeRunner(pr_author="si4ai-builder[bot]")
        with as_role("builder"), mock.patch.object(wc, "github_env", lambda *a, **k: {}), \
                mock.patch.object(vpost.run_post, "__kwdefaults__", {"runner": h.runner}), \
                mock.patch("sys.stderr"):
            code = vpost.main([
                "--repo", REPO, "--sha", SHA_A, "--pr", "50", "--state", "success",
                "--description", "Pass", "--skip-mail",
            ])
        self.assertEqual(code, 3)


class TestOneVerdictPerHeadSha(unittest.TestCase):
    def test_same_verdict_already_posted_is_not_posted_again(self) -> None:
        h = FakeRunner(statuses=[
            {"context": "validator", "state": "success", "id": 9, "description": "Pass", "creator": VALIDATOR},
        ])
        with as_role("validator"):
            res = vpost.run_post(post_args(["--repost-same"]), runner=h.runner)
        self.assertFalse(res["posted_new"])
        self.assertEqual(res["status_id"], 9)
        self.assertEqual(h.writes(), [])

    def test_different_verdict_on_same_sha_is_refused(self) -> None:
        h = FakeRunner(statuses=[
            {"context": "validator", "state": "failure", "id": 9, "description": "Fail", "creator": VALIDATOR},
        ])
        with as_role("validator"):
            with self.assertRaises(wc.WorkflowError) as ctx:
                vpost.run_post(post_args(), runner=h.runner)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertEqual(h.writes(), [])

    def test_new_head_sha_gets_its_own_verdict(self) -> None:
        h = FakeRunner(statuses=[])
        with as_role("validator"):
            res = vpost.run_post(post_args(), runner=h.runner)
        self.assertTrue(res["posted_new"])
        self.assertEqual(len(h.writes()), 1)
        self.assertTrue(any(f"commits/{SHA_A}/statuses" in " ".join(c) for c in h.calls))
        self.assertFalse(any(f"statuses/{SHA_B}" in " ".join(c) for c in h.calls))

    def test_existing_comment_for_sha_is_checked_before_posting(self) -> None:
        body = vc.VerdictComment("PASS", SHA_A, "ci_gate green", "12 passed", "none", "clean").render()
        h = FakeRunner(comments={SHA_A: [{"id": 9001, "body": body, "html_url": "https://example.invalid/c", "user": VALIDATOR}]})
        extra = ["--verdict-comment", "--ci-summary", "ci_gate green", "--tests-summary", "12 passed",
                 "--mutants-summary", "none", "--hygiene-summary", "clean"]
        with as_role("validator"):
            res = vpost.run_post(post_args(extra), runner=h.runner)
        self.assertFalse(res["comment_posted_new"])
        self.assertEqual([c for c in h.writes() if "comments" in " ".join(c)], [])


class TestSanitizer(unittest.TestCase):
    def _refused(self, extra: list[str]) -> str:
        h = FakeRunner()
        with as_role("validator"):
            with self.assertRaises(vc.CommentRejected) as ctx:
                vpost.run_post(post_args(extra), runner=h.runner)
        self.assertEqual(h.writes(), [])
        return str(ctx.exception)

    def test_local_path_in_description_refused(self) -> None:
        self.assertIn("local path", self._refused(["--description", "Pass, log in /workspace/out.txt"]))

    def test_hostname_refused(self) -> None:
        self.assertIn("hostname", self._refused(["--note", "ran on localhost"]))

    def test_ip_refused(self) -> None:
        self.assertIn("ip address", self._refused(["--note", "host " + ".".join(["10", "0", "0", "7"]) + " answered"]))

    def test_email_refused(self) -> None:
        self.assertIn("email", self._refused(["--note", "mail desk" + "@" + "example.com"]))

    def test_credential_in_body_file_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "verdict.txt"
            p.write_text("token=" + "ghp_" + "a" * 36 + "\n", encoding="utf-8")
            msg = self._refused(["--body-file", str(p)])
        self.assertIn("secret", msg)

    def test_personal_name_refused(self) -> None:
        msg = self._refused(["--note", "checked by " + chr(90) + "orb" + "lat " + "Q" + "uen" + "wick"])
        self.assertIn("personal name", msg)

    def test_clean_text_posts(self) -> None:
        h = FakeRunner()
        with as_role("validator"):
            res = vpost.run_post(post_args(["--note", "all claims valid; ci_gate green"]), runner=h.runner)
        self.assertTrue(res["posted_new"])


if __name__ == "__main__":
    unittest.main()

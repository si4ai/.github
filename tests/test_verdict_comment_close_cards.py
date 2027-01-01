"""Unit tests for the validator verdict comment and release close-cards.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import release_ship as rs  # noqa: E402
import validator_post as vpost  # noqa: E402
import verdict_comment as vc  # noqa: E402
import workflow_common as wc  # noqa: E402

# These tests exercise the tools as the validator desk; the self-validation
# guard (card 1654) needs a known acting role, and CI runners have no git identity.
os.environ["SI4AI_GH_APP_ROLE"] = "validator"

REPO = "si4ai/example"
SHA_A = "a" * 40
SHA_B = "b" * 40
BOT = {"login": "si4ai-validator[bot]", "type": "Bot"}
COMMENT_URL = "https://github.com/si4ai/example/pull/50#issuecomment-9001"

COMMENT_ARGS = [
    "--verdict-comment", "--pr", "50",
    "--ci-summary", "ci_gate green",
    "--tests-summary", "12 passed",
    "--mutants-summary", "none",
    "--hygiene-summary", "clean",
]


def fake_proc(argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def clean_body(sha: str = SHA_A, verdict: str = "PASS") -> str:
    return vc.VerdictComment(
        verdict=verdict, head_sha=sha, ci="ci_gate green", targeted_tests="12 passed",
        mutants="none", hygiene="clean",
    ).render()


class TestVerdictCommentSchema(unittest.TestCase):
    def test_renders_fixed_four_line_schema(self) -> None:
        body = clean_body()
        self.assertEqual(body.splitlines(), [
            "verdict: PASS",
            f"head_sha: {SHA_A}",
            "checks: CI: ci_gate green; targeted tests: 12 passed; mutants: none; hygiene: clean",
            "warnings: none",
        ])
        self.assertEqual(vc.parse_comment(body)["head_sha"], SHA_A)

    def test_multiline_field_is_folded_to_one_line(self) -> None:
        c = vc.VerdictComment("FAIL", SHA_A, "red", "1\nfailed", "none", "clean", "nit\n here")
        self.assertEqual(len(c.render().splitlines()), 4)

    def test_empty_field_is_refused(self) -> None:
        with self.assertRaises(wc.WorkflowError):
            vc.VerdictComment("PASS", SHA_A, "", "x", "x", "x").render()

    def test_verdict_must_match_state(self) -> None:
        with self.assertRaises(wc.WorkflowError):
            vc.VerdictComment("FAIL", SHA_A, "x", "x", "x", "x").validate("success")
        vc.VerdictComment("PASS WITH WARNINGS", SHA_A, "x", "x", "x", "x").validate("success")

    def test_parse_rejects_other_comments(self) -> None:
        self.assertIsNone(vc.parse_comment("looks good"))
        self.assertIsNone(vc.parse_comment(clean_body() + "extra line\n"))


class TestPublicCommentGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = vc.PublicCommentGate()

    def assertBlocked(self, text: str, category: str) -> None:
        found = self.gate.findings(text)
        self.assertTrue(found, f"expected a finding for {text!r}")
        with self.assertRaises(vc.CommentRejected):
            self.gate.check(text)

    def test_clean_comment_passes(self) -> None:
        self.assertEqual(self.gate.findings(clean_body()), [])
        self.gate.check(clean_body(verdict="PASS"))

    def test_personal_names_rejected(self) -> None:
        for name in (bytes([65, 108, 108, 101, 110]).decode(), "reviewed by " + bytes([74, 111, 114, 100, 97, 110]).decode(),
         bytes([77, 97, 114, 116, 105, 110, 101, 122]).decode()):
            self.assertBlocked(f"warnings: {name}", "personal name")

    def test_local_paths_rejected(self) -> None:
        for path in ("/workspace/pr50/log.txt", "/home/user/x", "/Users/user/x",
                     "~/notes", "C:\\Users\\user\\x", "/tmp/out"):
            self.assertBlocked(f"checks: {path}", "path")

    def test_hostnames_rejected(self) -> None:
        for host in ("localhost", "db.internal", "build-box.local", "ip-10-0-0-1"):
            self.assertBlocked(f"checks: ran on {host}", "hostname")

    def test_ip_addresses_rejected(self) -> None:
        for ip in ("10." + "0.0.5", "192.168." + "1.20", "fe80:" + ":1"):
            self.assertBlocked(f"checks: {ip}", "address")

    def test_emails_rejected(self) -> None:
        self.assertBlocked("warnings: ping dev" + "@" + "example.org x", "email")
        self.assertBlocked("warnings: someone" + "@" + "corp-mail.com", "email")

    def test_secrets_rejected(self) -> None:
        for secret in ("ghp_" + "a1" * 18, "AKIA" + "A" * 16, "token=" + "Zx9" * 8,
                       "-----BEGIN RSA " + "PRIVATE KEY-----"):
            self.assertBlocked(f"checks: {secret}", "secret")

    def test_internal_mill_ids_rejected(self) -> None:
        for ref in ("letter #12", "mail #5", "card 1627", "todo 9", "card #3", "#1627"):
            self.assertBlocked(f"warnings: see {ref}", "mill")

    def test_non_ascii_rejected(self) -> None:
        self.assertBlocked("warnings: ok \u2014 fine", "non-ascii")

    def test_lowercase_and_all_caps_personal_names_rejected(self) -> None:
        names = [bytes(b).decode() for b in ([65, 108, 108, 101, 110], [74, 111, 114, 100, 97, 110],
                                            [77, 97, 114, 116, 105, 110, 101, 122])]
        for name in names:
            for variant in (name.lower(), name.upper()):
                for text in (f"warnings: reviewed by {variant}", f"{variant} reviewed the change",
                             f"warnings: {variant}"):
                    with self.subTest(text=text):
                        self.assertBlocked(text, "personal name")

    def test_line_start_personal_name_rejected(self) -> None:
        name = bytes([74, 111, 114, 100, 97, 110]).decode()
        for text in (name, f"{name} reviewed", f"warnings: none\n{name} reviewed",
                     f"checks: ok. {name} reran the suite"):
            with self.subTest(text=text):
                self.assertBlocked(text, "personal name")

    def test_ordinary_words_roles_and_technical_words_allowed_in_any_case(self) -> None:
        for text in ("warnings: builder and release agree; gardener remeasures",
                     "checks: ci_gate green, incl fixtures; reusing the cached run",
                     "checks: PASS and FAIL recorded; CPU and DNS checks ok",
                     "checks: ruff, mypy and pytest passed; apps lint clean",
                     "warnings: none"):
            with self.subTest(text=text):
                self.assertEqual(self.gate.findings(text), [])

    def test_https_urls_allowed_but_local_paths_still_rejected(self) -> None:
        for url in ("https://github.com/si4ai/example/pull/50#issuecomment-9001",
                    "http://example.com/x", "HTTPS://example.com/x",
                    "https://example.com/Users/page"):
            with self.subTest(url=url):
                self.assertEqual(self.gate.findings(f"warnings: see {url}"), [])
        for path in ("//server/share/x", "file:///home/user/x", "/home/user/x",
                     "/Users/user/x", "/workspace/x", "C:\\Users\\user", "\\\\server\\share"):
            with self.subTest(path=path):
                self.assertBlocked(f"checks: {path}", "path")

    def test_non_ascii_rejected_in_every_field(self) -> None:
        for text in ("warnings: caf\u00e9", "checks: done \u2713", "warnings: a\u00a0b",
                     "warnings: \u201cquoted\u201d"):
            with self.subTest(text=text):
                self.assertBlocked(text, "non-ascii")
        self.assertEqual(self.gate.findings("warnings: plain ascii - ok"), [])

    def test_scanner_load_failure_fails_closed(self) -> None:
        def broken() -> Any:
            raise ImportError("no scanner")

        gate = vc.PublicCommentGate([vc.ScannerRule(broken)])
        with self.assertRaises(vc.CommentRejected):
            gate.check(clean_body())


class PostHarness:
    def __init__(self, comments: list[dict[str, Any]] | None = None,
                 statuses: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.comments = comments or []
        self.statuses = statuses or []
        self.pages: list[list[dict[str, Any]]] | None = None

    def runner(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if f"repos/{REPO}/pulls/50" in joined:
            return fake_proc(argv, stdout=json.dumps({"head": {"sha": SHA_A}}))
        if f"issues/50/comments" in joined and "-X POST" in joined:
            return fake_proc(argv, stdout=json.dumps({"id": 9001, "html_url": COMMENT_URL}))
        if "issues/comments/" in joined and "-X PATCH" in joined:
            cid = argv[argv.index("-X") + 2].rsplit("/", 1)[-1]
            return fake_proc(argv, stdout=json.dumps(
                {"id": int(cid), "html_url": f"https://github.com/si4ai/example/pull/50#issuecomment-{cid}"}
            ))
        if f"issues/50/comments" in joined:
            if self.pages is not None:
                return fake_proc(argv, stdout="\n".join(json.dumps(page) for page in self.pages))
            return fake_proc(argv, stdout=json.dumps(self.comments))
        if f"commits/{SHA_A}/statuses" in joined:
            return fake_proc(argv, stdout=json.dumps(self.statuses))
        if f"statuses/{SHA_A}" in joined and "-X POST" in joined:
            return fake_proc(argv, stdout=json.dumps({"id": 77}))
        return fake_proc(argv, stdout='{"ok": true}')

    def posts(self, endpoint_part: str) -> list[list[str]]:
        return [c for c in self.calls if "-X POST" in " ".join(c) and endpoint_part in " ".join(c)]


def post_args(extra: list[str]) -> Any:
    return vpost.build_parser().parse_args([
        "--repo", REPO, "--sha", SHA_A, "--state", "success", "--description", "Pass",
        "--skip-mail", *extra,
    ])


class TestValidatorPostComment(unittest.TestCase):
    def test_posts_comment_first_then_links_status(self) -> None:
        h = PostHarness()
        res = vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        posts = [c for c in h.calls if "-X POST" in " ".join(c)]
        self.assertEqual(len(posts), 2)
        self.assertIn("issues/50/comments", " ".join(posts[0]))
        self.assertIn(f"statuses/{SHA_A}", " ".join(posts[1]))
        self.assertIn(f"body={clean_body()}", posts[0])
        self.assertIn(f"target_url={COMMENT_URL}", posts[1])
        self.assertEqual(res["comment_url"], COMMENT_URL)
        self.assertTrue(res["comment_posted_new"])
        self.assertEqual(res["status_fields"]["target_url"], COMMENT_URL)

    def test_existing_comment_for_same_sha_is_reused(self) -> None:
        h = PostHarness(comments=[
            {"id": 1, "body": clean_body(SHA_B), "html_url": "https://example.invalid/old", "user": BOT},
            {"id": 9001, "body": clean_body(SHA_A), "html_url": COMMENT_URL, "user": BOT},
        ])
        res = vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertEqual(h.posts("issues/50/comments"), [])
        self.assertFalse(res["comment_posted_new"])
        self.assertIn(f"target_url={COMMENT_URL}", h.posts(f"statuses/{SHA_A}")[0])

    def test_comment_listing_is_paginated_and_finds_match_on_later_page(self) -> None:
        h = PostHarness()
        h.pages = [
            [{"id": 1, "body": clean_body(SHA_B), "html_url": "https://example.invalid/old", "user": BOT}],
            [{"id": 9001, "body": clean_body(SHA_A), "html_url": COMMENT_URL, "user": BOT}],
        ]
        res = vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        listing = next(c for c in h.calls if "issues/50/comments?" in " ".join(c))
        self.assertIn("--paginate", listing)
        self.assertEqual(h.posts("issues/50/comments"), [])
        self.assertFalse(res["comment_posted_new"])
        self.assertIn(f"target_url={COMMENT_URL}", h.posts(f"statuses/{SHA_A}")[0])

    def test_same_sha_comment_with_other_verdict_is_refused(self) -> None:
        stale_url = "https://github.com/si4ai/example/pull/50#issuecomment-8001"
        h = PostHarness(comments=[
            {"id": 8001, "body": clean_body(SHA_A, verdict="PASS WITH WARNINGS"),
             "html_url": stale_url, "user": BOT},
        ])
        with self.assertRaises(wc.WorkflowError) as ctx:
            vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("at most one verdict", str(ctx.exception))
        self.assertEqual([c for c in h.calls if "-X PATCH" in " ".join(c) or "-X POST" in " ".join(c)], [])

    def test_same_sha_comment_with_other_text_is_refused(self) -> None:
        other = vc.VerdictComment("PASS", SHA_A, "ci_gate green", "11 passed", "none", "clean").render()
        h = PostHarness(comments=[{"id": 8002, "body": other, "html_url": COMMENT_URL, "user": BOT}])
        with self.assertRaises(wc.WorkflowError):
            vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertEqual([c for c in h.calls if "-X PATCH" in " ".join(c) or "-X POST" in " ".join(c)], [])

    def test_identical_same_sha_comment_is_reused_without_patch(self) -> None:
        h = PostHarness(comments=[{"id": 9001, "body": clean_body(SHA_A), "html_url": COMMENT_URL, "user": BOT}])
        res = vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertEqual([c for c in h.calls if "-X PATCH" in " ".join(c)], [])
        self.assertFalse(res["comment_updated"])

    def test_dry_run_refuses_stale_same_sha_comment_and_writes_nothing(self) -> None:
        h = PostHarness(comments=[
            {"id": 8001, "body": clean_body(SHA_A, verdict="PASS WITH WARNINGS"),
             "html_url": COMMENT_URL, "user": BOT},
        ])
        with self.assertRaises(wc.WorkflowError):
            vpost.run_post(post_args([*COMMENT_ARGS, "--dry-run"]), runner=h.runner)
        self.assertEqual([c for c in h.calls if "-X PATCH" in " ".join(c) or "-X POST" in " ".join(c)], [])

    def test_lookalike_user_comment_is_not_reused(self) -> None:
        h = PostHarness(comments=[
            {"id": 5, "body": clean_body(SHA_A), "html_url": "https://example.invalid/fake",
             "user": {"login": "si4ai-validator[bot]", "type": "User"}},
        ])
        vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertEqual(len(h.posts("issues/50/comments")), 1)

    def test_previous_same_status_without_link_is_kept_not_reposted(self) -> None:
        h = PostHarness(statuses=[
            {"context": "validator", "state": "success", "id": 9, "description": "Pass", "creator": BOT},
        ])
        res = vpost.run_post(post_args(COMMENT_ARGS), runner=h.runner)
        self.assertFalse(res["posted_new"])
        self.assertEqual(res["status_id"], 9)
        self.assertEqual(h.posts(f"statuses/{SHA_A}"), [])

    def test_hygiene_rejection_posts_nothing(self) -> None:
        h = PostHarness()
        args = post_args([*COMMENT_ARGS[:-1], "clean", "--warnings", "see letter #12"])
        with self.assertRaises(vc.CommentRejected):
            vpost.run_post(args, runner=h.runner)
        self.assertEqual([c for c in h.calls if "-X POST" in " ".join(c)], [])

    def test_dry_run_renders_and_posts_nothing(self) -> None:
        h = PostHarness()
        res = vpost.run_post(post_args([*COMMENT_ARGS, "--dry-run"]), runner=h.runner)
        self.assertEqual([c for c in h.calls if "-X POST" in " ".join(c)], [])
        self.assertEqual(res["comment_body"], clean_body())
        self.assertIn("comment:", vpost.format_compact(res))

    def test_comment_needs_pr_and_excludes_target_url(self) -> None:
        h = PostHarness()
        no_pr = [a for a in COMMENT_ARGS if a not in ("--pr", "50")]
        with self.assertRaises(wc.WorkflowError):
            vpost.run_post(post_args(no_pr), runner=h.runner)
        with self.assertRaises(wc.WorkflowError):
            vpost.run_post(post_args([*COMMENT_ARGS, "--target-url", "https://example.invalid"]), runner=h.runner)

    def test_without_flag_behavior_is_unchanged(self) -> None:
        h = PostHarness()
        res = vpost.run_post(post_args(["--pr", "50"]), runner=h.runner)
        self.assertEqual(h.posts("issues/50/comments"), [])
        self.assertFalse(res["comment_requested"])
        self.assertNotIn("target_url", res["status_fields"])


class MillHarness:
    def __init__(self, statuses: dict[str, str]) -> None:
        self.statuses = statuses
        self.calls: list[list[str]] = []

    def runner(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if "todo" in argv:
            cid = argv[argv.index("todo") + 2]
            if cid not in self.statuses:
                return fake_proc(argv, stdout=json.dumps({"ok": True, "result": []}))
            return fake_proc(argv, stdout=json.dumps(
                {"ok": True, "result": [{"id": int(cid), "status": self.statuses[cid]}]}
            ))
        return fake_proc(argv, stdout='{"ok": true}')

    def done_calls(self) -> list[str]:
        return [c[c.index("--done") - 1] for c in self.calls if "--done" in c]


def close_args(extra: list[str]) -> Any:
    return rs.build_parser().parse_args(["close-cards", "--repo", REPO, "--version", "1.0.0", *extra])


class TestReleaseCloseCards(unittest.TestCase):
    def test_closes_shipped_cards_and_leaves_remeasure_cards(self) -> None:
        h = MillHarness({"11": "shipped", "12": "shipped", "13": "shipped"})
        res = rs.cmd_close_cards(close_args([
            "--card", "11", "--card", "12", "--card", "13", "--remeasure-card", "12",
        ]), runner=h.runner)
        self.assertEqual(res["closed"], ["11", "13"])
        self.assertEqual(res["left_for_gardener"], ["12"])
        self.assertEqual(h.done_calls(), ["11", "13"])
        self.assertFalse(any("12" in c for c in h.calls))
        cmd = next(c for c in h.calls if "--done" in c)
        self.assertEqual(cmd[-4:], ["pass", "the-mill", "11", "--done"])

    def test_remeasure_only_card_is_reported_left(self) -> None:
        h = MillHarness({"12": "shipped"})
        res = rs.cmd_close_cards(close_args(["--remeasure-card", "12"]), runner=h.runner)
        self.assertEqual(res["left_for_gardener"], ["12"])
        self.assertEqual(h.calls, [])

    def test_not_shipped_or_done_cards_are_skipped(self) -> None:
        h = MillHarness({"11": "claimed", "12": "done", "13": "shipped"})
        res = rs.cmd_close_cards(close_args(["--card", "11", "--card", "12", "--card", "13"]), runner=h.runner)
        self.assertEqual(res["closed"], ["13"])
        self.assertEqual(res["skipped"], {"11": "status claimed, not shipped", "12": "already done"})
        self.assertEqual(h.done_calls(), ["13"])

    def test_missing_card_stops(self) -> None:
        h = MillHarness({})
        with self.assertRaises(wc.WorkflowError):
            rs.cmd_close_cards(close_args(["--card", "99"]), runner=h.runner)

    def test_dry_run_reads_cards_but_writes_nothing(self) -> None:
        h = MillHarness({"11": "shipped"})
        res = rs.cmd_close_cards(close_args(["--card", "11", "--remeasure-card", "12", "--dry-run"]), runner=h.runner)
        self.assertTrue(h.calls)
        self.assertTrue(all("todo" in c for c in h.calls))
        self.assertEqual(h.done_calls(), [])
        self.assertEqual(res["closed"], ["11"])
        self.assertIn("left_for_gardener=12", rs.format_compact(res))

    def test_dry_run_checks_status_like_live_run(self) -> None:
        statuses = {"11": "claimed", "12": "done", "13": "shipped", "14": "shipped"}
        dry = MillHarness(dict(statuses))
        res = rs.cmd_close_cards(close_args([
            "--card", "11", "--card", "12", "--card", "13", "--card", "14",
            "--remeasure-card", "14", "--dry-run",
        ]), runner=dry.runner)
        self.assertEqual(res["closed"], ["13"])
        self.assertEqual(res["skipped"], {"11": "status claimed, not shipped", "12": "already done"})
        self.assertEqual(res["left_for_gardener"], ["14"])
        self.assertEqual(dry.done_calls(), [])
        self.assertIn("closed=13 ", rs.format_compact(res) + " ")
        live = MillHarness(dict(statuses))
        live_res = rs.cmd_close_cards(close_args([
            "--card", "11", "--card", "12", "--card", "13", "--card", "14", "--remeasure-card", "14",
        ]), runner=live.runner)
        self.assertEqual(live_res["closed"], res["closed"])
        self.assertEqual(live_res["skipped"], res["skipped"])
        self.assertEqual(live.done_calls(), ["13"])

    def test_dry_run_missing_card_stops(self) -> None:
        h = MillHarness({})
        with self.assertRaises(wc.WorkflowError):
            rs.cmd_close_cards(close_args(["--card", "99", "--dry-run"]), runner=h.runner)

    def test_bad_or_missing_ids_refused(self) -> None:
        h = MillHarness({})
        with self.assertRaises(wc.WorkflowError):
            rs.cmd_close_cards(close_args(["--card", "abc"]), runner=h.runner)
        with self.assertRaises(wc.WorkflowError):
            rs.cmd_close_cards(close_args([]), runner=h.runner)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the PR #50 review fixes (Release and Validator findings)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import release_ship as rs  # noqa: E402
import validator_post as vpost  # noqa: E402
import validator_preflight as vpre  # noqa: E402
import workflow_common as wc  # noqa: E402

# These tests exercise the tools as the validator desk; the self-validation
# guard (card 1654) needs a known acting role, and CI runners have no git identity.
os.environ["SI4AI_GH_APP_ROLE"] = "validator"

REPO = "si4ai/example"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
BOT = {"login": "si4ai-validator[bot]", "type": "Bot"}


def fake_proc(argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=role", "-c", "user.email=role@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


class GitFixture:
    """A bare origin with release/1.0 and a persistent checkout cloned from it."""

    def __init__(self, tmp: Path) -> None:
        self.origin = tmp / "origin.git"
        seed = tmp / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "release/1.0")
        (seed / "pyproject.toml").write_text('version = "0.9.0"\n', encoding="utf-8")
        (seed / "CHANGELOG.md").write_text("# Changelog\n\n## [0.9.0]\n", encoding="utf-8")
        git(seed, "add", ".")
        git(seed, "commit", "-q", "-m", "base")
        git(tmp, "clone", "-q", "--bare", str(seed), str(self.origin))
        self.seed = seed

    def push_bump(self, version: str, branch: str = "bump/1.0.0") -> str:
        git(self.seed, "checkout", "-q", "-b", branch)
        (self.seed / "pyproject.toml").write_text(f'version = "{version}"\n', encoding="utf-8")
        (self.seed / "CHANGELOG.md").write_text(f"# Changelog\n\n## [{version}]\n", encoding="utf-8")
        git(self.seed, "commit", "-q", "-am", "bump")
        git(self.seed, "push", "-q", str(self.origin), f"HEAD:refs/heads/{branch}")
        return git(self.seed, "rev-parse", "HEAD")

    def push_empty_bump(self, branch: str) -> None:
        git(self.seed, "push", "-q", str(self.origin), f"release/1.0:refs/heads/{branch}")


class TestBumpPr(unittest.TestCase):
    def _run(self, tmp: Path, fx: GitFixture, extra: list[str] | None = None) -> tuple[dict[str, Any], list[list[str]]]:
        calls: list[list[str]] = []
        real = wc.run_cmd

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            if argv[0] == "gh":
                if argv[1:3] == ["pr", "create"]:
                    return fake_proc(argv, stdout="https://github.com/si4ai/example/pull/7\n")
                return fake_proc(argv)
            if argv[0] == "git" and "clone" in argv:
                return real(["git", "clone", "-q", str(fx.origin), argv[-1]], **kwargs)
            return real(argv, **kwargs)

        args = rs.build_parser().parse_args([
            "bump-pr", "--repo", REPO, "--version", "1.0.0", "--release-branch", "release/1.0",
            "--workdir", str(tmp / "wd"), *(extra or []),
        ])
        return rs.cmd_bump_pr(args, runner=runner), calls

    def test_refuses_when_no_bump_branch(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            fx = GitFixture(tmp)
            with self.assertRaises(wc.WorkflowError) as ctx:
                self._run(tmp, fx)
            self.assertIn("not found", str(ctx.exception))

    def test_refuses_empty_diff(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            fx = GitFixture(tmp)
            fx.push_empty_bump("bump/1.0.0")
            with self.assertRaises(wc.WorkflowError) as ctx:
                self._run(tmp, fx)
            self.assertIn("empty diff", str(ctx.exception))

    def test_refuses_wrong_version(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            fx = GitFixture(tmp)
            fx.push_bump("0.9.1")
            with self.assertRaises(wc.WorkflowError) as ctx:
                self._run(tmp, fx)
            self.assertIn("expected 1.0.0", str(ctx.exception))

    def test_pushes_bump_commit_and_arms_merge_commit(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            fx = GitFixture(tmp)
            bump_sha = fx.push_bump("1.0.0")
            res, calls = self._run(tmp, fx)
            self.assertEqual(res["bump_sha"], bump_sha)
            pushes = [c for c in calls if c[0] == "git" and "push" in c]
            self.assertEqual(len(pushes), 1)
            self.assertIn(f"{bump_sha}:refs/heads/bump/1.0.0", pushes[0])
            remote = git(fx.origin, "rev-parse", "refs/heads/bump/1.0.0")
            self.assertEqual(remote, bump_sha)
            merges = [c for c in calls if c[:3] == ["gh", "pr", "merge"]]
            self.assertEqual(len(merges), 1)
            self.assertIn("--merge", merges[0])
            self.assertNotIn("--squash", merges[0])


class TestValidatorIdentity(unittest.TestCase):
    def _runner_with(self, statuses: list[dict[str, Any]]) -> Any:
        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return fake_proc(argv, stdout=json.dumps(statuses))
        return runner

    def test_user_lookalike_login_is_not_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner_with([
                {"context": "validator", "state": "success", "id": 1,
                 "creator": {"login": "si4ai-validator[bot]", "type": "User"}},
            ])
            args = rs.build_parser().parse_args(["wait-pass", "--repo", REPO, "--sha", SHA_A, "--workdir", tmp])
            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_wait_pass(args, runner=runner)
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_bot_creator_is_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner_with([
                {"context": "validator", "state": "success", "id": 2, "creator": BOT},
            ])
            args = rs.build_parser().parse_args(["wait-pass", "--repo", REPO, "--sha", SHA_A, "--workdir", tmp])
            self.assertEqual(rs.cmd_wait_pass(args, runner=runner)["status_id"], 2)

    def test_latest_bot_status_decides(self) -> None:
        statuses = [
            {"context": "validator", "state": "success", "id": 3, "creator": BOT, "created_at": "2026-12-20T01:00:00Z"},
            {"context": "validator", "state": "failure", "id": 4, "creator": BOT, "created_at": "2026-12-20T02:00:00Z"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            args = rs.build_parser().parse_args(["wait-pass", "--repo", REPO, "--sha", SHA_A, "--workdir", tmp])
            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_wait_pass(args, runner=self._runner_with(statuses))
            self.assertEqual(ctx.exception.exit_code, 1)


class TestTagCarryOver(unittest.TestCase):
    def _tag(self, tmp: str, compare: dict[str, Any]) -> dict[str, Any]:
        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "/compare/" in " ".join(argv):
                return fake_proc(argv, stdout=json.dumps(compare))
            return fake_proc(argv, stdout=json.dumps([
                {"context": "validator", "state": "success", "id": 5, "creator": BOT},
            ]))
        args = rs.build_parser().parse_args([
            "tag", "--repo", REPO, "--version", "1.0.0", "--sha", SHA_B,
            "--pass-sha", SHA_A, "--workdir", tmp, "--dry-run",
        ])
        return rs.cmd_tag(args, runner=runner)

    def test_changelog_and_version_only_carries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self._tag(tmp, {"status": "ahead", "files": [
                {"filename": "CHANGELOG.md"}, {"filename": "pyproject.toml"}, {"filename": "pkg/__init__.py"},
            ]})
            self.assertTrue(res["carry_over"]["needed"])

    def test_code_change_refuses_carry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(wc.WorkflowError) as ctx:
                self._tag(tmp, {"status": "ahead", "files": [
                    {"filename": "CHANGELOG.md"}, {"filename": "pkg/core.py"},
                ]})
            self.assertIn("pkg/core.py", str(ctx.exception))

    def test_not_descendant_refuses_carry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(wc.WorkflowError):
                self._tag(tmp, {"status": "diverged", "files": [{"filename": "CHANGELOG.md"}]})


class TestEnqueue(unittest.TestCase):
    def _enqueue(self, tmp: str, base: str) -> tuple[dict[str, Any], list[list[str]]]:
        calls: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            if "pulls/9" in " ".join(argv):
                return fake_proc(argv, stdout=json.dumps({"head": {"sha": SHA_A}, "base": {"ref": base}}))
            if "/statuses" in " ".join(argv):
                return fake_proc(argv, stdout=json.dumps([
                    {"context": "validator", "state": "success", "id": 6, "creator": BOT},
                ]))
            return fake_proc(argv)

        args = rs.build_parser().parse_args(["enqueue", "--repo", REPO, "--pr", "9", "--workdir", tmp])
        return rs.cmd_enqueue(args, runner=runner), calls

    def test_pins_head_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res, calls = self._enqueue(tmp, "main")
            merge = [c for c in calls if c[:3] == ["gh", "pr", "merge"]][0]
            self.assertIn("--match-head-commit", merge)
            self.assertEqual(merge[merge.index("--match-head-commit") + 1], SHA_A)
            self.assertIn("--merge", merge)
            self.assertTrue(res["enqueued"])

    def test_refuses_non_main_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(wc.WorkflowError) as ctx:
                self._enqueue(tmp, "release/1.0")
            self.assertIn("expected main", str(ctx.exception))


class TestAnnounceAndPolling(unittest.TestCase):
    def test_announce_uses_mill_pass(self) -> None:
        args = rs.build_parser().parse_args([
            "announce", "--repo", REPO, "--version", "1.0.0", "--card", "1605", "--dry-run",
        ])
        res = rs.cmd_announce(args, runner=lambda argv, **k: fake_proc(argv))
        cmd = res["card_commands"][0]
        self.assertIn("pass", cmd)
        self.assertNotIn("shipped", cmd)
        self.assertEqual(cmd[-3:], ["pass", "the-mill", "1605"])

    def test_default_poll_intervals_at_least_300(self) -> None:
        p = rs.build_parser()
        self.assertGreaterEqual(p.parse_args(["wait-pass", "--repo", REPO]).poll_interval, 300)
        self.assertGreaterEqual(p.parse_args(["wait-pypi", "--repo", REPO]).poll_interval, 300)

    def test_short_poll_interval_is_clamped(self) -> None:
        sleeps: list[float] = []
        calls = {"n": 0}

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls["n"] += 1
            state = "pending" if calls["n"] == 1 else "success"
            return fake_proc(argv, stdout=json.dumps([
                {"context": "validator", "state": state, "id": 7, "creator": BOT},
            ]))

        with tempfile.TemporaryDirectory() as tmp:
            args = rs.build_parser().parse_args([
                "wait-pass", "--repo", REPO, "--sha", SHA_A, "--workdir", tmp,
                "--timeout", "1000", "--poll-interval", "15",
            ])
            rs.cmd_wait_pass(args, runner=runner, sleep_fn=sleeps.append)
        self.assertEqual(sleeps, [300])


class TestPreflightCleanTree(unittest.TestCase):
    def test_dirty_checkout_stops_before_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "wd" / "repo"
            repo_dir.mkdir(parents=True)
            git(repo_dir, "init", "-q")
            (repo_dir / "work.txt").write_text("unsaved\n", encoding="utf-8")
            calls: list[list[str]] = []

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(argv))
                return wc.run_cmd(argv, **kwargs)

            args = rs.build_parser().parse_args([
                "preflight", "--repo", REPO, "--release-branch", "release/1.0", "--workdir", str(Path(tmp) / "wd"),
            ])
            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_preflight(args, runner=runner)
            self.assertIn("dirty", str(ctx.exception))
            self.assertTrue((repo_dir / "work.txt").exists())
            flat = [" ".join(c) for c in calls]
            self.assertFalse(any("reset" in c or "clean" in c or "fetch" in c for c in flat))

    def test_release_doc_candidates_include_docs_paths(self) -> None:
        self.assertIn("docs/dev/BUILD.md", rs.RELEASE_DOC_CANDIDATES)
        self.assertIn("docs/RELEASE.md", rs.RELEASE_DOC_CANDIDATES)
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp) / "rel"
            repo_dir = wd / "repo"
            (repo_dir / ".git").mkdir(parents=True)
            (repo_dir / "docs" / "dev").mkdir(parents=True)
            (repo_dir / "docs" / "dev" / "BUILD.md").write_text("# build\n", encoding="utf-8")

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                joined = " ".join(argv)
                if "rev-parse HEAD" in joined:
                    return fake_proc(argv, stdout=SHA_A + "\n")
                if "rulesets" in joined:
                    return fake_proc(argv, stdout="[]")
                return fake_proc(argv)

            args = rs.build_parser().parse_args([
                "preflight", "--repo", REPO, "--release-branch", "release/1.0", "--workdir", str(wd),
            ])
            res = rs.cmd_preflight(args, runner=runner)
            self.assertEqual(res["release_doc"]["path"], "docs/dev/BUILD.md")


class TestRulesetCheck(unittest.TestCase):
    def _find(self, listing: list[dict[str, Any]], detail: dict[str, Any] | None) -> Any:
        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            joined = " ".join(argv)
            if "rulesets/" in joined:
                return fake_proc(argv, stdout=json.dumps(detail or {}))
            return fake_proc(argv, stdout=json.dumps(listing))
        with tempfile.TemporaryDirectory() as tmp:
            return rs._find_release_ruleset(REPO, "release/1.0", logs_dir=Path(tmp), runner=runner)

    def test_disabled_ruleset_is_not_present(self) -> None:
        self.assertIsNone(self._find([{"id": 1, "name": "merge queue release/1.0", "enforcement": "disabled"}], None))

    def test_ruleset_for_other_branch_is_not_present(self) -> None:
        detail = {"id": 2, "name": "merge queue release/1.0", "rules": [{"type": "merge_queue"}],
                  "conditions": {"ref_name": {"include": ["refs/heads/release/2.0"], "exclude": []}}}
        self.assertIsNone(self._find([{"id": 2, "name": "merge queue release/1.0", "enforcement": "active"}], detail))

    def test_ruleset_without_merge_queue_rule_is_not_present(self) -> None:
        detail = {"id": 3, "name": "merge queue release/1.0", "rules": [{"type": "deletion"}],
                  "conditions": {"ref_name": {"include": ["refs/heads/release/1.0"], "exclude": []}}}
        self.assertIsNone(self._find([{"id": 3, "name": "merge queue release/1.0", "enforcement": "active"}], detail))

    def test_active_matching_ruleset_is_present(self) -> None:
        detail = {"id": 4, "name": "merge queue release/1.0", "rules": [{"type": "merge_queue"}],
                  "conditions": {"ref_name": {"include": ["refs/heads/release/1.0"], "exclude": []}}}
        found = self._find([{"id": 4, "name": "merge queue release/1.0", "enforcement": "active"}], detail)
        self.assertEqual(found["id"], 4)


class TestInflightFormats(unittest.TestCase):
    def test_validator_log_done_failed_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "validator-inflight.txt"
            p.write_text(
                "# 2026-11-24 7:06 AM PT DONE (FAILED, 7:06 AM PT): rco #83 @" + SHA_A + " letter 6950\n"
                "# 2026-11-24 7:31 AM PT DONE (PASSED WITH WARNINGS): rco #83 @" + SHA_A + " letter 6967\n"
                "# 2026-11-26 4:00 PM PT DONE (FAILED, first FAIL): rco #88 @" + SHA_B + " letter 7033\n"
                "# 2026-11-26 4:21 PM PT DONE (FAILED, first FAIL): mill #528 @" + SHA_C + "\n"
                "FAIL t " + REPO + " " + "d" * 40 + " timeout\n",
                encoding="utf-8",
            )
            fails = wc.read_inflight_open_fails(p)
            self.assertEqual(len(fails), 3)
            self.assertFalse(any(SHA_A in f for f in fails))
            self.assertTrue(any(SHA_B in f for f in fails))
            self.assertTrue(any(SHA_C in f for f in fails))


class TestValidatorPostFixes(unittest.TestCase):
    def _run(self, statuses: list[dict[str, Any]], extra: list[str]) -> tuple[dict[str, Any], list[list[str]]]:
        calls: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            joined = " ".join(argv)
            if "-X POST" in joined:
                return fake_proc(argv, stdout=json.dumps({"id": 50}))
            if f"commits/{SHA_A}/statuses" in joined:
                return fake_proc(argv, stdout=json.dumps(statuses))
            return fake_proc(argv, stdout='{"ok": true}')

        args = vpost.build_parser().parse_args([
            "--repo", REPO, "--sha", SHA_A, "--state", "success", "--description", "Pass", *extra,
        ])
        return vpost.run_post(args, runner=runner), calls

    def test_lookalike_user_status_does_not_count_as_previous(self) -> None:
        res, _ = self._run([
            {"context": "validator", "state": "success", "id": 9, "description": "Pass",
             "creator": {"login": "si4ai-validator[bot]", "type": "User"}},
        ], ["--skip-mail"])
        self.assertEqual(res["status_id"], 50)
        self.assertIsNone(res["previous_status_id"])

    def test_same_verdict_recheck_sends_mail_without_repost(self) -> None:
        res, calls = self._run([
            {"context": "validator", "state": "success", "id": 9, "description": "Pass", "creator": BOT},
        ], ["--note", "body-only re-check"])
        self.assertEqual(res["status_id"], 9)
        self.assertFalse(res["posted_new"])
        self.assertFalse(any("-X POST" in " ".join(c) for c in calls))
        self.assertTrue(res["mail_sent"])

    def test_default_routing(self) -> None:
        res, _ = self._run([], ["--dry-run"])
        self.assertEqual(res["to_desks"], ["builder", "release"])
        cmd = res["mail_command"]
        self.assertIn("--to-desk", cmd)
        self.assertEqual(cmd[cmd.index("--to-desk") + 1], "builder")

    def test_explicit_routing_wins(self) -> None:
        res, _ = self._run([], ["--dry-run", "--to-desk", "gardener"])
        self.assertEqual(res["to_desks"], ["gardener"])


class TestHostlineAndPagination(unittest.TestCase):
    def test_hostline_gets_checkout_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "hostline.sh"
            script.write_text("#!/bin/sh\necho host\n", encoding="utf-8")
            seen: list[list[str]] = []

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                seen.append(list(argv))
                return fake_proc(argv, stdout="host\n")

            repo_dir = Path(tmp) / "repo"
            vpre.run_hostline(str(script), repo_dir, Path(tmp) / "logs", runner=runner)
            self.assertEqual(seen[0][-1], str(repo_dir))

    def test_paginated_lists_and_check_runs_are_joined(self) -> None:
        self.assertEqual(wc.parse_json_pages('[{"a": 1}]\n[{"a": 2}]'), [{"a": 1}, {"a": 2}])
        merged = wc.parse_json_pages('{"total_count": 2, "check_runs": [{"n": 1}]}{"total_count": 2, "check_runs": [{"n": 2}]}')
        self.assertEqual(merged["check_runs"], [{"n": 1}, {"n": 2}])
        seen: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(list(argv))
            return fake_proc(argv, stdout="[]")

        wc.gh_api_json("repos/x/y/rulesets", paginate=True, runner=runner)
        self.assertIn("--paginate", seen[0])


class TestGithubAuth(unittest.TestCase):
    def test_env_token_sets_askpass(self) -> None:
        env = wc.github_env({"GH_TOKEN": "t0k"})
        self.assertEqual(env["GH_TOKEN"], "t0k")
        self.assertTrue(Path(env["GIT_ASKPASS"]).is_file())
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        if os.name != "nt":  # Windows does not carry POSIX permission bits
            mode = stat.S_IMODE(os.stat(env["GIT_ASKPASS"]).st_mode)
            self.assertEqual(mode & 0o077, 0)
        self.assertTrue(env["GIT_ASKPASS"].endswith(".cmd" if os.name == "nt" else ".sh"))

    def test_caller_askpass_is_kept(self) -> None:
        env = wc.github_env({"GH_TOKEN": "t0k", "GIT_ASKPASS": "/opt/custom-askpass"})
        self.assertEqual(env["GIT_ASKPASS"], "/opt/custom-askpass")

    @unittest.skipIf(os.name == "nt", "shell token helper scripts are POSIX")
    def test_token_helper_script_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "token.sh"
            script.write_text("#!/bin/sh\necho helper-token\n", encoding="utf-8")
            script.chmod(0o700)
            env = wc.github_env({wc.GH_APP_TOKEN_SCRIPT_ENV: str(script)})
            self.assertEqual(env["GH_TOKEN"], "helper-token")
            self.assertIn("GIT_ASKPASS", env)

    def test_no_token_leaves_env_alone(self) -> None:
        env = wc.github_env({})
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GIT_ASKPASS", env)

    @unittest.skipIf(os.name == "nt", "uses sh")
    def test_run_cmd_passes_token_env_to_children(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t0k"}, clear=False):
            proc = wc.run_cmd(["sh", "-c", "echo $GH_TOKEN; test -x \"$GIT_ASKPASS\" && echo askpass"])
        self.assertEqual(proc.stdout.split(), ["t0k", "askpass"])


if __name__ == "__main__":
    unittest.main()

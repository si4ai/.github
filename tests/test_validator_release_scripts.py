"""Unit tests for validator_preflight.py, validator_post.py, and release_ship.py.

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


def fake_proc(
    argv: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class TestWorkflowCommon(unittest.TestCase):
    def test_summarize_check_runs_skip_hints(self) -> None:
        runs = [
            {"name": "ci_gate", "status": "completed", "conclusion": "success"},
            {"name": "pytest_linux", "status": "completed", "conclusion": "success"},
            {"name": "build_pack", "status": "completed", "conclusion": "success"},
            {"name": "check_pack", "status": "completed", "conclusion": "success"},
            {"name": "hygiene", "status": "completed", "conclusion": "success"},
            {"name": "CodeQL", "status": "completed", "conclusion": "success"},
            {"name": "docs_only_job", "status": "completed", "conclusion": "skipped"},
        ]
        summary = wc.summarize_check_runs(runs)
        self.assertEqual(summary["counts"], {"success": 6, "skipped": 1, "failed": 0, "pending": 0})
        self.assertTrue(summary["can_skip_local_full_pytest"])
        self.assertTrue(summary["can_skip_local_pack"])
        self.assertIn("ci_gate", summary["highlights"])
        self.assertIn("CodeQL", summary["highlights"])

    def test_summarize_check_runs_skipped_pytest_blocks_skip(self) -> None:
        runs = [
            {"name": "pytest_sql", "status": "completed", "conclusion": "skipped"},
            {"name": "build_pack", "status": "completed", "conclusion": "failure"},
        ]
        summary = wc.summarize_check_runs(runs)
        self.assertFalse(summary["can_skip_local_full_pytest"])
        self.assertFalse(summary["can_skip_local_pack"])

    def test_version_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text('name = "demo"\nversion = "1.2.3"\n', encoding="utf-8")
            pkg = root / "demo"
            pkg.mkdir()
            (pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
            (root / "CHANGELOG.md").write_text("# Changelog\n\n## [1.2.3] - 2026-12-20\n", encoding="utf-8")
            res = wc.check_version_consistency(root)
            self.assertTrue(res["consistent"])
            self.assertEqual(res["unique"], ["1.2.3"])

            (pkg / "__init__.py").write_text('__version__ = "1.2.2"\n', encoding="utf-8")
            res2 = wc.check_version_consistency(root)
            self.assertFalse(res2["consistent"])
            self.assertEqual(res2["unique"], ["1.2.2", "1.2.3"])

    def test_inflight_open_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inflight.txt"
            wc.append_inflight(p, "FAIL", [REPO, SHA_A, "timeout"])
            wc.append_inflight(p, "FAIL", [REPO, SHA_B, "flake"])
            wc.append_inflight(p, "DONE", [REPO, SHA_B, "success", "999"])
            open_fails = wc.read_inflight_open_fails(p)
            self.assertEqual(len(open_fails), 1)
            self.assertIn(SHA_A, open_fails[0])

    def test_build_mill_send_argv(self) -> None:
        argv = wc.build_mill_send_argv(
            desk="validator",
            roster="the-mill",
            office="cloud-office",
            to_desks=["release"],
            copy_desks=["builder", "gardener"],
            room="ship",
            body_file=Path("body.txt"),
        )
        self.assertEqual(
            argv,
            [
                "mill", "connect", "--office", "cloud-office", "-r", "the-mill", "validator",
                "--", "mill", "send",
                "--to-desk", "release",
                "--copy-desk", "builder",
                "--copy-desk", "gardener",
                "--room", "ship",
                "--body-file", "body.txt",
            ],
        )


class TestValidatorPreflight(unittest.TestCase):
    def test_stops_on_existing_validator_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if "pulls/12" in " ".join(argv):
                    return fake_proc(argv, stdout=json.dumps({
                        "head": {"sha": SHA_A, "ref": "release/1.0"},
                        "base": {"ref": "main"},
                        "title": "fold",
                        "state": "open",
                    }))
                if f"commits/{SHA_A}/statuses" in " ".join(argv):
                    return fake_proc(argv, stdout=json.dumps([
                        {"context": "validator", "state": "success", "id": 77, "description": "Pass",
                          "creator": {"login": "si4ai-validator[bot]", "type": "Bot"}},
                    ]))
                return fake_proc(argv)

            args = vpre.build_parser().parse_args([
                "--repo", REPO, "--pr", "12", "--workdir", tmp,
            ])
            with self.assertRaises(wc.WorkflowError) as ctx:
                vpre.run_preflight(args, runner=runner)
            self.assertEqual(ctx.exception.exit_code, 2)
            self.assertIn("existing validator status", str(ctx.exception))

    def test_stops_on_sha_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return fake_proc(argv, stdout=json.dumps({"sha": SHA_B}))

            args = vpre.build_parser().parse_args([
                "--repo", REPO, "--branch", "release/1.0", "--sha", SHA_A[:10], "--workdir", tmp,
            ])
            with self.assertRaises(wc.WorkflowError) as ctx:
                vpre.run_preflight(args, runner=runner)
            self.assertIn("head SHA mismatch", str(ctx.exception))

    def test_happy_path_compact_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp) / "v-demo"
            repo_dir = wd / "repo"
            (repo_dir / ".git").mkdir(parents=True)
            (repo_dir / "pyproject.toml").write_text('version = "0.3.3"\n', encoding="utf-8")
            inflight = Path(tmp) / "inflight.txt"

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                joined = " ".join(argv)
                if f"repos/{REPO}/pulls/399" in joined:
                    return fake_proc(argv, stdout=json.dumps({
                        "head": {"sha": SHA_A, "ref": "release/0.3.3"},
                        "base": {"ref": "main"},
                        "title": "release 0.3.3",
                        "state": "open",
                    }))
                if f"commits/{SHA_A}/statuses" in joined:
                    return fake_proc(argv, stdout="[]")
                if f"repos/{REPO}/actions/runs?" in joined:
                    return fake_proc(argv, stdout=json.dumps({"workflow_runs": [{
                        "id": 10,
                        "workflow_id": 1,
                        "name": "ci",
                        "path": ".github/workflows/ci.yml",
                        "event": "pull_request",
                        "head_sha": SHA_A,
                        "head_branch": "release/0.3.3",
                        "pull_requests": [{"number": 399}],
                        "status": "completed",
                        "conclusion": "success",
                    }]}))
                if f"repos/{REPO}/actions/runs/10/jobs" in joined:
                    return fake_proc(argv, stdout=json.dumps({"jobs": [
                        {"name": "ci_gate", "status": "completed", "conclusion": "success"},
                    ]}))
                if f"commits/{SHA_A}/check-runs" in joined:
                    return fake_proc(argv, stdout=json.dumps({
                        "check_runs": [
                            {"name": "ci_gate", "status": "completed", "conclusion": "success"},
                            {"name": "pytest", "status": "completed", "conclusion": "success"},
                            {"name": "build_pack", "status": "completed", "conclusion": "success"},
                        ]
                    }))
                if "log --oneline" in joined:
                    return fake_proc(argv, stdout="1111111 feat: slice\n2222222 fix: clean\n")
                if "diff --stat" in joined:
                    return fake_proc(argv, stdout=" a.py | 4 ++--\n 1 file changed, 2 insertions(+), 2 deletions(-)\n")
                if "merge-tree" in joined:
                    return fake_proc(argv, stdout="deadbeef\n")
                return fake_proc(argv)

            args = vpre.build_parser().parse_args([
                "--repo", REPO, "--pr", "399", "--sha", SHA_A[:8],
                "--workdir", str(wd), "--inflight", str(inflight),
            ])
            result = vpre.run_preflight(args, runner=runner, which_fn=lambda _: None)
            self.assertEqual(result["target"]["sha"], SHA_A)
            self.assertTrue(result["ci"]["can_skip_local_full_pytest"])
            self.assertEqual(len(result["commits"]), 2)
            self.assertTrue(result["merge_check"]["ok"])
            self.assertEqual(result["merge_check"]["tool"], "git-merge-tree")
            self.assertIn("RUNNING", inflight.read_text(encoding="utf-8"))
            compact = vpre.format_compact(result)
            self.assertIn("[ok] target:", compact)
            self.assertIn("skip_local_pytest=True", compact)


class TestValidatorPost(unittest.TestCase):
    def test_dry_run_makes_no_mutations(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            joined = " ".join(argv)
            if f"repos/{REPO}/pulls/399" in joined:
                return fake_proc(argv, stdout=json.dumps({"head": {"sha": SHA_A}}))
            if f"commits/{SHA_A}/statuses" in joined:
                return fake_proc(argv, stdout="[]")
            if joined.endswith(f"repos/{REPO}/commits/{SHA_A}"):
                return fake_proc(argv, stdout="{}")  # self-validation guard read
            raise AssertionError(f"unexpected mutating call in dry-run: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            inflight = Path(tmp) / "inflight.txt"
            args = vpost.build_parser().parse_args([
                "--repo", REPO, "--sha", SHA_A, "--pr", "399",
                "--state", "success", "--description", "Pass on 0.3.3",
                "--inflight", str(inflight),
                "--to-desk", "release", "--copy-desk", "builder",
                "--dry-run",
            ])
            result = vpost.run_post(args, runner=runner)
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["status_id"], "DRY_RUN")
            self.assertFalse(result["mail_sent"])
            self.assertFalse(inflight.exists())
            self.assertIn("status_id=DRY_RUN", result["mail_first_line"])
            self.assertEqual(len(calls), 4)  # + PR and commit reads by the self-validation guard

    def test_live_posts_status_updates_inflight_and_mails(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            joined = " ".join(argv)
            if f"commits/{SHA_A}/statuses" in joined:
                return fake_proc(argv, stdout="[]")
            if f"statuses/{SHA_A}" in joined and "-X POST" in joined:
                return fake_proc(argv, stdout=json.dumps({"id": 62120484767}))
            if argv[0] == "mill":
                return fake_proc(argv, stdout='{"ok": true}')
            return fake_proc(argv)

        with tempfile.TemporaryDirectory() as tmp:
            inflight = Path(tmp) / "inflight.txt"
            verdict = Path(tmp) / "verdict.txt"
            verdict.write_text("All targeted claims verified.", encoding="utf-8")
            args = vpost.build_parser().parse_args([
                "--repo", REPO, "--sha", SHA_A,
                "--state", "success", "--description", "Pass",
                "--inflight", str(inflight),
                "--verdict-file", str(verdict),
                "--to-desk", "release", "--copy-desk", "builder", "--copy-desk", "gardener",
            ])
            result = vpost.run_post(args, runner=runner)
            self.assertEqual(result["status_id"], 62120484767)
            self.assertTrue(result["mail_sent"])
            self.assertIn("DONE", inflight.read_text(encoding="utf-8"))
            self.assertIn("62120484767", result["mail_first_line"])
            self.assertTrue(any(c[0] == "mill" for c in calls))

    def test_refuses_head_move_and_refuses_newer_verdict_on_same_sha(self) -> None:
        def moved_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return fake_proc(argv, stdout=json.dumps({"head": {"sha": SHA_B}}))

        args = vpost.build_parser().parse_args([
            "--repo", REPO, "--sha", SHA_A, "--pr", "10",
            "--state", "success", "--description", "Pass",
        ])
        with self.assertRaises(wc.WorkflowError) as ctx:
            vpost.run_post(args, runner=moved_runner)
        self.assertIn("head moved", str(ctx.exception))

        posts: list[list[str]] = []

        def dup_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            joined = " ".join(argv)
            if "-X POST" in joined:
                posts.append(list(argv))
                return fake_proc(argv, stdout=json.dumps({"id": 12}))
            if f"commits/{SHA_A}/statuses" in joined:
                return fake_proc(argv, stdout=json.dumps([
                    {"context": "validator", "state": "failure", "id": 11, "description": "Fail",
                     "creator": {"login": "si4ai-validator[bot]", "type": "Bot"}},
                ]))
            return fake_proc(argv)

        args2 = vpost.build_parser().parse_args([
            "--repo", REPO, "--sha", SHA_A,
            "--state", "success", "--description", "Pass",
        ])
        # Card 1654: at most one verdict per exact head_sha.
        with self.assertRaises(wc.WorkflowError) as ctx2:
            vpost.run_post(args2, runner=dup_runner)
        self.assertEqual(ctx2.exception.exit_code, 2)
        self.assertIn("at most one verdict", str(ctx2.exception))
        self.assertEqual(posts, [])

class TestReleaseShip(unittest.TestCase):
    def test_preflight_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp) / "rel"
            repo_dir = wd / "repo"
            (repo_dir / ".git").mkdir(parents=True)
            (repo_dir / "docs").mkdir()
            (repo_dir / "docs" / "release-flow.md").write_text("# release\n", encoding="utf-8")
            (repo_dir / "pyproject.toml").write_text('version = "0.3.3"\n', encoding="utf-8")

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                joined = " ".join(argv)
                if "status --porcelain" in joined:
                    return fake_proc(argv, stdout="")
                if "rev-parse HEAD" in joined:
                    return fake_proc(argv, stdout=SHA_A + "\n")
                if "rulesets" in joined:
                    return fake_proc(argv, stdout=json.dumps([
                        {"id": 55, "name": "merge queue release/0.3.3"},
                    ]))
                return fake_proc(argv)

            args = rs.build_parser().parse_args([
                "preflight", "--repo", REPO, "--release-branch", "release/0.3.3",
                "--version", "0.3.3", "--workdir", str(wd),
            ])
            res = rs.cmd_preflight(args, runner=runner)
            self.assertTrue(res["ruleset_present"])
            self.assertEqual(res["ruleset_id"], 55)
            self.assertTrue(res["release_doc"]["found"])
            line = rs.format_compact(res)
            self.assertIn("[ok] preflight:", line)
            self.assertIn("ruleset=True", line)

    def test_wait_pass_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def ok_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return fake_proc(argv, stdout=json.dumps([
                    {
                        "context": "validator",
                        "state": "success",
                        "id": 9001,
                        "description": "Passed",
                        "creator": {"login": "si4ai-validator[bot]", "type": "Bot"},
                    }
                ]))

            args = rs.build_parser().parse_args([
                "wait-pass", "--repo", REPO, "--sha", SHA_A, "--workdir", tmp,
            ])
            res = rs.cmd_wait_pass(args, runner=ok_runner)
            self.assertEqual(res["status_id"], 9001)

            def untrusted_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return fake_proc(argv, stdout=json.dumps([
                    {
                        "context": "validator",
                        "state": "success",
                        "id": 9002,
                        "creator": {"login": "someone-else"},
                    }
                ]))

            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_wait_pass(args, runner=untrusted_runner)
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_enqueue_and_tag_require_validator_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def no_pass(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if "pulls/40" in " ".join(argv):
                    return fake_proc(argv, stdout=json.dumps({"head": {"sha": SHA_A}}))
                return fake_proc(argv, stdout="[]")

            args_enq = rs.build_parser().parse_args([
                "enqueue", "--repo", REPO, "--pr", "40", "--workdir", tmp, "--dry-run",
            ])
            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_enqueue(args_enq, runner=no_pass)
            self.assertEqual(ctx.exception.exit_code, 2)

            args_tag = rs.build_parser().parse_args([
                "tag", "--repo", REPO, "--version", "0.3.3", "--sha", SHA_A, "--workdir", tmp, "--dry-run",
            ])
            with self.assertRaises(wc.WorkflowError) as ctx2:
                rs.cmd_tag(args_tag, runner=no_pass)
            self.assertEqual(ctx2.exception.exit_code, 2)

            def has_pass(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if "/compare/" in " ".join(argv):
                    return fake_proc(argv, stdout=json.dumps({
                        "status": "ahead", "files": [{"filename": "CHANGELOG.md"}, {"filename": "pyproject.toml"}],
                    }))
                return fake_proc(argv, stdout=json.dumps([
                    {"context": "validator", "state": "success", "id": 123,
                     "creator": {"login": "si4ai-validator[bot]", "type": "Bot"}},
                ]))

            args_tag_ok = rs.build_parser().parse_args([
                "tag", "--repo", REPO, "--version", "0.3.3", "--sha", SHA_B,
                "--pass-sha", SHA_A, "--workdir", tmp, "--dry-run",
            ])
            tag_res = rs.cmd_tag(args_tag_ok, runner=has_pass)
            self.assertEqual(tag_res["tag"], "v0.3.3")
            self.assertEqual(tag_res["validator_status_id"], 123)
            self.assertFalse(tag_res["pushed"])

    def test_wait_pypi_digests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return fake_proc(argv, stdout=json.dumps({
                    "workflow_runs": [
                        {"id": 5067, "head_branch": "v0.3.3", "status": "completed", "conclusion": "success"},
                    ]
                }))

            def fetcher(pkg: str, ver: str) -> dict[str, Any]:
                return {
                    "urls": [
                        {"packagetype": "bdist_wheel", "filename": f"{pkg}-{ver}.whl", "digests": {"sha256": "1" * 64}},
                        {"packagetype": "sdist", "filename": f"{pkg}-{ver}.tar.gz", "digests": {"sha256": "2" * 64}},
                    ]
                }

            args = rs.build_parser().parse_args([
                "wait-pypi", "--repo", REPO, "--version", "0.3.3", "--workdir", tmp,
            ])
            res = rs.cmd_wait_pypi(args, runner=runner, pypi_fetcher=fetcher)
            self.assertEqual(res["workflow_run"]["id"], 5067)
            self.assertIn("bdist_wheel", res["artifacts"])
            self.assertIn("sdist", res["artifacts"])
            self.assertIn("bdist_wheel=111111111111", rs.format_compact(res))

    def test_cut_next_and_announce_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if "rulesets" in " ".join(argv):
                    return fake_proc(argv, stdout="[]")
                raise AssertionError(f"unexpected call in dry-run: {argv}")

            args_cut = rs.build_parser().parse_args([
                "cut-next-release", "--repo", REPO, "--next-branch", "release/0.3.4",
                "--workdir", tmp, "--dry-run",
            ])
            res_cut = rs.cmd_cut_next_release(args_cut, runner=runner)
            self.assertFalse(res_cut["pushed"])
            self.assertFalse(res_cut["ruleset_present"])

            args_ann = rs.build_parser().parse_args([
                "announce", "--repo", REPO, "--version", "0.3.3", "--sha", SHA_A,
                "--card", "1605", "--card", "1606",
                "--to-desk", "gardener", "--copy-desk", "builder",
                "--dry-run",
            ])
            res_ann = rs.cmd_announce(args_ann, runner=runner)
            self.assertEqual(len(res_ann["card_commands"]), 2)
            self.assertFalse(res_ann["mail_sent"])
            self.assertIn("mill", res_ann["mail_command"])


if __name__ == "__main__":
    unittest.main()

"""Regression tests for consolidated CI review fixes (Items 1-6 + 9)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import change_class as cc  # noqa: E402
import check_drift  # noqa: E402
import ci_canary  # noqa: E402
import common_allow  # noqa: E402
import gate_plan as gp  # noqa: E402
import release_ship as rs  # noqa: E402
import reuse_pass as rp  # noqa: E402
import run_os_pytest as rop  # noqa: E402
import validator_preflight as vpre  # noqa: E402
import workflow_common as wc  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


def _fake_proc(argv: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _write_thin_repo(root: Path, *, gate_toml: str) -> Path:
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / "ci.yml").write_text(
        f"""name: ci
on:
  pull_request:
    types: [opened, synchronize, reopened]
jobs:
  core:
    uses: si4ai/.github/.github/workflows/ci-core.yml@{SHA_A}
  ci_gate:
    needs: [core]
    runs-on: ubuntu-24.04
    steps:
      - run: echo ok
""",
        encoding="utf-8",
    )
    (root / "ci").mkdir(exist_ok=True)
    for name in ("pr_text.yml", "pytest-os.yml"):
        body = (ROOT / "workflow-templates" / name).read_text(encoding="utf-8")
        (wf / name).write_text(body.replace("<PINNED_SHA>", SHA_A), encoding="utf-8")
    (root / "ci" / "gate.toml").write_text(gate_toml, encoding="utf-8")
    return root


class TestItem1ZeroTestFallback(unittest.TestCase):
    def test_code_change_empty_rco_falls_back_to_full_pytest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "src" / "pkg").mkdir(parents=True)
            res = gp.select_for_changes(["src/pkg/app.py"], d, test_selector=lambda _: [])
            self.assertTrue(res["code_bucket_touched"])
            self.assertEqual(res["pytest_mode"], "full")
            self.assertEqual(res["flags"]["pytest"], "true")
            self.assertEqual(res["selected_tests"], [])

    def test_docs_only_still_stays_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "src" / "pkg").mkdir(parents=True)
            res = gp.select_for_changes(["docs/guide.md"], d, test_selector=lambda _: [])
            self.assertEqual(res["pytest_mode"], "none")
            self.assertTrue(res["docs_only"])


class TestItem2CoreJobsFailClosed(unittest.TestCase):
    def test_core_only_judge_fails_closed_on_missing_planned_core_job(self) -> None:
        env = dict(
            os.environ,
            NEEDS=json.dumps({"select": {"result": "success"}, "pytest": {"result": "success"}}),
            PLAN=json.dumps(["pytest", "pytest_macos"]),
        )
        proc = subprocess.run(
            [sys.executable, str(TOOLS / "gate_plan.py"), "judge", "--core-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("pytest_macos", proc.stdout)

    def test_core_only_judge_still_ignores_custom_repo_jobs(self) -> None:
        env = dict(
            os.environ,
            NEEDS=json.dumps({"select": {"result": "success"}, "pytest": {"result": "success"}}),
            PLAN=json.dumps(["pytest", "sql_book"]),
        )
        proc = subprocess.run(
            [sys.executable, str(TOOLS / "gate_plan.py"), "judge", "--core-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_check_drift_flags_unimplemented_core_jobs_in_gate_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _write_thin_repo(
                Path(td),
                gate_toml='always = ["hygiene"]\nflagged = ["pytest", "pytest_macos", "pytest_linux_arm64"]\n',
            )
            rep = check_drift.check(repo)
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["findings"])
            self.assertIn("pytest_macos", joined)
            self.assertIn("pytest_linux_arm64", joined)

    def test_core_implemented_jobs_matches_ci_core_yml(self) -> None:
        text = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        jobs_section = text.split("\njobs:\n", 1)[1]
        defined = set(re.findall(r"^  ([a-z0-9_]+):\s*$", jobs_section, re.MULTILINE))
        # protocol_conformance (shared rco conform) is implemented in ci-core.yml
        # but stays out of CORE_JOBS while caller repos still run their own job
        # of that name; core_gate judges it directly.
        self.assertEqual(cc.CORE_IMPLEMENTED_JOBS, defined - {"protocol_conformance"})
        self.assertIn("protocol_conformance", defined)


class TestItem3And4ReusePass(unittest.TestCase):
    def test_job_name_matches_last_segment_for_reusable_workflows(self) -> None:
        self.assertTrue(rp.job_name_matches("core / codeql_python", "codeql_python"))
        self.assertTrue(rp.job_name_matches("core / pack", "pack"))
        self.assertTrue(rp.job_name_matches("pack / build_pack", "pack"))
        self.assertFalse(rp.job_name_matches("core / pytest_py311", "pytest"))

    def test_minor_python_version_keys_without_installing_other_interpreters(self) -> None:
        self.assertEqual(rp.resolve_python_version("3.10"), "3.10")
        self.assertEqual(rp.resolve_python_version("3.11"), "3.11")
        self.assertEqual(rp.resolve_python_version("3.13"), "3.13")
        self.assertEqual(rp.resolve_python_version("3.11.9"), "3.11")
        k311 = rp.input_key_for("pytest_py311", "deadbeef", os_name="Linux-X64", py_version=rp.resolve_python_version("3.11"), scope_mode="full")
        k313 = rp.input_key_for("pytest_py313", "deadbeef", os_name="Linux-X64", py_version=rp.resolve_python_version("3.13"), scope_mode="full")
        self.assertIn("py=3.11", k311)
        self.assertIn("py=3.13", k313)

    def test_empty_or_missing_key_always_fails_closed(self) -> None:
        self.assertFalse(rp.fingerprints_match("", "reuse-key v2 job=pytest input=a os=Linux-X64 py=3.10 scope=full", "pytest"))
        self.assertFalse(rp.fingerprints_match("reuse-key v2 job=pytest input=a os=Linux-X64 py=3.10 scope=full", "", "pytest"))
        self.assertNotEqual(rp.verify(lambda _: {}, "si4ai/r", {}, "", ".github/workflows/ci.yml", {}), "")

        def fake_fetch(path: str) -> Any:
            if "/actions/runs?" in path:
                return {"workflow_runs": []}
            if "/commits/" in path and "/check-runs" in path:
                return {"total_count": 0, "check_runs": []}
            if "/commits/" in path:
                return {"commit": {"tree": {"sha": "t1"}}, "parents": []}
            return {}

        out = rp.find(fake_fetch, "si4ai/r", "", SHA_A, ["pytest", "pack"], {"pytest": ""}, ".github/workflows/ci.yml", log=lambda _: None)
        self.assertIsNone(out["pytest"])
        self.assertIsNone(out["pack"])

    def test_pack_prefers_core_pack_over_legacy_build_pack_and_newer_failure_blocks_reuse(self) -> None:
        pack_key = rp.input_key_for("pack", "abc123", os_name="Linux-X64", py_version="3.10", scope_mode="full")
        pytest_key = rp.input_key_for("pytest", "abc123", os_name="Linux-X64", py_version="3.10", scope_mode="full")

        def fake_fetch(path: str) -> Any:
            if path.endswith(f"/commits/{SHA_A}"):
                return {"commit": {"tree": {"sha": "tree1"}}, "parents": []}
            if "/actions/workflows/ci.yml/runs?" in path:
                return {"workflow_runs": [{
                    "id": 100,
                    "head_sha": SHA_B,
                    "event": "merge_group",
                    "status": "completed",
                    "conclusion": "success",
                    "repository": {"full_name": "si4ai/r"},
                    "head_repository": {"full_name": "si4ai/r"},
                }]}
            if "/actions/workflows/" in path and "/runs?" in path:
                return {"workflow_runs": []}
            if f"/commits/{SHA_B}/check-runs?" in path:
                return {
                    "total_count": 4,
                    "check_runs": [
                        # legacy pack / build_pack fails, while newer core / pack passes:
                        {
                            "id": 1, "name": "pack / build_pack", "status": "completed",
                            "conclusion": "failure", "completed_at": "2026-12-31T01:00:00Z",
                            "details_url": "https://github.com/si4ai/r/actions/runs/100/job/1",
                            "html_url": "https://github.com/si4ai/r/actions/runs/100/job/1",
                        },
                        {
                            "id": 2, "name": "core / pack", "status": "completed",
                            "conclusion": "success", "completed_at": "2026-12-31T02:00:00Z",
                            "details_url": "https://github.com/si4ai/r/actions/runs/100/job/2",
                            "html_url": "https://github.com/si4ai/r/actions/runs/100/job/2",
                        },
                        # older pytest passed, newer pytest failed on same fingerprint -> must block reuse!
                        {
                            "id": 3, "name": "core / pytest", "status": "completed",
                            "conclusion": "success", "completed_at": "2026-12-31T01:00:00Z",
                            "details_url": "https://github.com/si4ai/r/actions/runs/100/job/3",
                            "html_url": "https://github.com/si4ai/r/actions/runs/100/job/3",
                        },
                        {
                            "id": 4, "name": "core / pytest", "status": "completed",
                            "conclusion": "failure", "completed_at": "2026-12-31T03:00:00Z",
                            "details_url": "https://github.com/si4ai/r/actions/runs/100/job/4",
                            "html_url": "https://github.com/si4ai/r/actions/runs/100/job/4",
                        },
                    ],
                }
            if path.endswith("/actions/runs/100"):
                return {
                    "repository": {"full_name": "si4ai/r"},
                    "head_repository": {"full_name": "si4ai/r"},
                    "event": "merge_group",
                    "path": ".github/workflows/ci.yml",
                }
            if path.endswith("/actions/jobs/2"):
                return {"conclusion": "success", "steps": [{"name": pack_key, "conclusion": "success"}]}
            if path.endswith("/actions/jobs/3"):
                return {"conclusion": "success", "steps": [{"name": pytest_key, "conclusion": "success"}]}
            if path.endswith("/actions/jobs/4"):
                return {"conclusion": "failure", "steps": [{"name": pytest_key, "conclusion": "success"}]}
            return {"total_count": 0, "check_runs": []}

        out = rp.find(
            fake_fetch, "si4ai/r", "", SHA_A,
            ["pack", "pytest"], {"pack": pack_key, "pytest": pytest_key},
            ".github/workflows/ci.yml", log=lambda _: None,
        )
        self.assertIsNotNone(out["pack"])
        self.assertEqual(out["pack"]["id"], 2)
        self.assertIsNone(out["pytest"])


class TestItem4CanaryNoMergeQueue(unittest.TestCase):
    def test_canary_push_reuse_is_na_without_merge_group(self) -> None:
        def fake_fetch(path: str) -> Any:
            if "event=merge_group" in path:
                return {"workflow_runs": []}
            raise AssertionError(path)

        res = ci_canary.check_push_reuse_zero(fake_fetch, "si4ai/agent-efficiency-dashboard", SHA_A)
        self.assertEqual(res["status"], "N/A")
        self.assertIn("no merge queue", res["detail"])

    def test_canary_push_reuse_strict_when_merge_group_exists(self) -> None:
        def fake_fetch(path: str) -> Any:
            if "event=merge_group" in path:
                return {"workflow_runs": [{"id": 11, "path": ".github/workflows/ci.yml"}]}
            if "event=push" in path:
                return {"workflow_runs": [{"id": 12, "path": ".github/workflows/ci.yml"}]}
            if "/actions/runs/12/jobs" in path:
                return {"jobs": [
                    {"name": "core / pytest", "conclusion": "success"},
                    {"name": "ci_gate", "conclusion": "success"},
                ]}
            raise AssertionError(path)

        res = ci_canary.check_push_reuse_zero(fake_fetch, "si4ai/repo-context-optimizer", SHA_A)
        self.assertEqual(res["status"], "FAIL")


class TestItem5SmallFailClosedFixes(unittest.TestCase):
    def test_n2_os_gate_fails_closed_on_download_failure_or_success_without_records(self) -> None:
        needs = {"select": {"result": "success"}, "pytest_windows": {"result": "failure"}}
        errs, _, _ = rop.judge_os_legs(needs, {}, ["3.10"], defer_unavailable=True, download_outcome="failure")
        self.assertTrue(errs)
        self.assertTrue(any("download" in e for e in errs), errs)

        # download_outcome="cancelled" also fails closed under defer_unavailable=True
        errs2, _, _ = rop.judge_os_legs(needs, {}, ["3.10"], defer_unavailable=True, download_outcome="cancelled")
        self.assertTrue(errs2)

        # genuine unstarted runner (download succeeded, 0 artifacts) still defers when defer_unavailable=True.
        needs_cancel = {"select": {"result": "success"}, "pytest_windows": {"result": "cancelled"}}
        errs3, notices3, _ = rop.judge_os_legs(needs_cancel, {}, ["3.10"], defer_unavailable=True, download_outcome="success")
        self.assertEqual(errs3, [])
        self.assertTrue(notices3)

        wf = (ROOT / ".github" / "workflows" / "pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn("DOWNLOAD_LEGS_OUTCOME:", wf)

    def test_n3_windows_key_recorded_after_tests_and_n4_actionlint_no_silent_skip(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        win_block = wf.split("\n  pytest_windows:\n", 1)[1].split("\n  codeql_python:\n", 1)[0]
        self.assertLess(
            win_block.index("Install and run Windows pytest"),
            win_block.index("steps.leg_reuse.outputs.key"),
        )
        self.assertIn("if: success() && steps.leg_reuse.outputs.key != ''", win_block)

        al_block = wf.split("\n  actionlint:\n", 1)[1].split("\n  validator:\n", 1)[0]
        self.assertNotIn("skipping", al_block)
        self.assertIn("sha256sum -c", al_block)

    def test_n8_validator_preflight_uses_positional_rco_tests_args(self) -> None:
        seen: list[list[str]] = []

        def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(argv)
            return _fake_proc(argv, stdout="tests/test_a.py\n")

        with tempfile.TemporaryDirectory() as td:
            res = vpre.run_targeted_tests_list(
                Path(td), "main", Path(td), runner=runner, which_fn=lambda _: "/usr/bin/rco",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(seen[0], ["rco", "tests", "origin/main", "HEAD", "--list"])
        self.assertNotIn("--base", seen[0])


class TestItem6ReleasePreflightHardFailClosed(unittest.TestCase):
    def test_preflight_fails_closed_unconditionally_on_drift_and_no_bypass_flag(self) -> None:
        parser = rs.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["preflight", "--repo", "si4ai/r", "--allow-drift"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["preflight", "--repo", "si4ai/r", "--strict-drift"])

        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp) / "wd"
            repo_dir = wd / "repo"
            (repo_dir / ".github" / "workflows").mkdir(parents=True)
            (repo_dir / ".github" / "workflows" / "ci.yml").write_text("name: legacy\non: push\njobs:\n  x:\n    runs-on: ubuntu-24.04\n", encoding="utf-8")
            (repo_dir / "pyproject.toml").write_text('version = "0.1.0"\n', encoding="utf-8")

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                joined = " ".join(argv)
                if "status --porcelain" in joined:
                    return _fake_proc(argv, stdout="")
                if "rev-parse HEAD" in joined:
                    return _fake_proc(argv, stdout=SHA_A + "\n")
                if "rulesets" in joined:
                    return _fake_proc(argv, stdout="[]")
                return _fake_proc(argv)

            args = parser.parse_args([
                "preflight", "--repo", "si4ai/r", "--release-branch", "release/0.1.0",
                "--version", "0.1.0", "--workdir", str(wd),
            ])
            with self.assertRaises(wc.WorkflowError) as ctx:
                rs.cmd_preflight(args, runner=runner)
            self.assertIn("CI workflow drift detected", str(ctx.exception))

    def test_preflight_compact_line_prints_drift_status(self) -> None:
        base_res = {
            "subcommand": "preflight",
            "repo": "si4ai/r",
            "release_branch": "release/0.1.0",
            "head_sha": SHA_A,
            "clean": True,
            "release_doc": {"path": "docs/r.md", "sha256": "abc"},
            "ruleset_present": True,
            "version": {"consistent": True},
        }
        self.assertIn("drift=ok", rs.format_compact({**base_res, "ci_drift": {"checked": True, "ok": True, "findings": []}}))
        self.assertIn("drift=unchecked", rs.format_compact({**base_res, "ci_drift": {"checked": False, "ok": True, "findings": []}}))
        self.assertIn("drift=RED(1:", rs.format_compact({**base_res, "ci_drift": {"checked": True, "ok": False, "findings": ["bad pin"]}}))


class TestItem9AuditorTestsAndDocs(unittest.TestCase):
    def test_spin_and_wake_hold_paths_never_classify_as_docs_only(self) -> None:
        cases = [
            ["verify/spin/mill.pml"],
            ["verify/spin/README.md"],
            ["docs/protocol.md"],
            ["src/the_mill/wake.py"],
            ["src/the_mill/hold.py"],
            ["verify/spin/mill.pml", "docs/notes.md"],
        ]
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "src" / "the_mill").mkdir(parents=True)
            for files in cases:
                with self.subTest(files=files):
                    sel = gp.select_for_changes(files, d, test_selector=lambda _: [])
                    out = cc.apply_narrowing(sel, files, d, {}, {})
                    self.assertNotEqual(out.get("change_class"), "docs", out)
                    self.assertFalse(out.get("docs_only"), out)

    def test_common_allow_technical_supports_inline_reason_comments(self) -> None:
        self.assertIn("builder", common_allow.TECHNICAL)
        self.assertIn("validator", common_allow.TECHNICAL)
        self.assertIn("protocol", common_allow.TECHNICAL)
        self.assertIn("8.4.13.1", common_allow.ADDRESS)

    def test_ci_setup_doc_names_builder_red_main_owner_and_shadow_only(self) -> None:
        doc = (ROOT / "docs" / "ci-setup.md").read_text(encoding="utf-8")
        self.assertIn("Builder", doc)
        self.assertIn("shadow-only", doc)


if __name__ == "__main__":
    unittest.main()

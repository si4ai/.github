"""Shared ci-core protocol_conformance job: decide, run, core_gate, wiring."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import change_class as cc  # noqa: E402
import check_drift  # noqa: E402
import gate_plan as gp  # noqa: E402
import protocol_conform as pc  # noqa: E402

MANIFEST = '''version = 1

[protocol.demo]
mode = "shadow"
backend = "spin"
model = "verify/spin/demo.pml"
code = ["src/demo.py"]
'''


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=role@example.invalid", "-c", "user.name=role", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name)
        git(self.repo, "init", "-q")
        for rel, text in (("README.md", "hi\n"), ("docs/a.md", "a\n"), ("src/demo.py", "x = 1\n"),
                          ("src/other.py", "y = 1\n"), ("verify/spin/demo.pml", "active proctype A() { skip }\n")):
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self._td.cleanup()

    def commit(self, rel: str, text: str) -> str:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "change")
        return git(self.repo, "rev-parse", "HEAD")

    def pr(self, head: str, base_ref: str = "release/1.0.0", head_ref: str = "feat") -> dict[str, str]:
        return {"EVENT_NAME": "pull_request", "PR_BASE": self.base, "PR_HEAD": head,
                "PR_BASE_REF": base_ref, "PR_HEAD_REF": head_ref}


class TestDecide(RepoCase):
    def test_missing_manifest_skips(self) -> None:
        head = self.commit("src/demo.py", "x = 2\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["present"], out["run"]), ("false", "false"))

    def test_docs_only_change_skips(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("docs/a.md", "b\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["present"], out["run"], out["spin"]), ("true", "false", "true"))

    def test_declared_code_change_runs_pr_tier_with_base(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("src/demo.py", "x = 2\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["run"], out["tier"], out["base"]), ("true", "pr", self.base))

    def test_undeclared_code_change_runs(self) -> None:
        # import-graph dependencies are not listed in the manifest
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("src/other.py", "y = 2\n")
        self.assertEqual(pc.decide(self.repo, self.pr(head))["run"], "true")

    def test_manifest_change_runs_even_when_docs(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("conformance.toml", MANIFEST + "tests = [\"docs/a.md\"]\n")
        self.assertEqual(pc.decide(self.repo, self.pr(head))["run"], "true")

    def test_fold_runs_every_protocol(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("docs/a.md", "b\n")
        out = pc.decide(self.repo, self.pr(head, "main", "release/1.0.0"))
        self.assertEqual((out["run"], out["tier"]), ("true", "release"))

    def test_main_push_dispatch_and_main_merge_group_run_release_tier(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("docs/a.md", "b\n")
        events = [
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "PUSH_BEFORE": self.base, "PUSH_AFTER": head},
            {"EVENT_NAME": "workflow_dispatch"},
            {"EVENT_NAME": "schedule"},
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.0.0"},
            {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main", "MQ_BASE": self.base, "MQ_HEAD": head},
        ]
        for env in events:
            out = pc.decide(self.repo, env)
            self.assertEqual((out["run"], out["tier"]), ("true", "release"), env)

    def test_release_branch_push_docs_only_skips(self) -> None:
        self.base = self.commit("conformance.toml", MANIFEST)
        head = self.commit("docs/a.md", "b\n")
        env = {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/1.0.0",
               "PUSH_BEFORE": self.base, "PUSH_AFTER": head}
        self.assertEqual(pc.decide(self.repo, env)["run"], "false")

    def test_no_usable_base_runs(self) -> None:
        self.commit("conformance.toml", MANIFEST)
        env = {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/1.0.0", "PUSH_BEFORE": "0" * 40}
        self.assertEqual(pc.decide(self.repo, env)["run"], "true")

    def test_unreadable_manifest_runs(self) -> None:
        self.commit("conformance.toml", "version = [\n")
        out = pc.decide(self.repo, {"EVENT_NAME": "workflow_dispatch"})
        self.assertEqual(out["run"], "true")
        self.base = git(self.repo, "rev-parse", "HEAD")
        head = self.commit("docs/a.md", "c\n")
        self.assertEqual(pc.decide(self.repo, self.pr(head))["run"], "true")

    def test_legacy_spin_protocol_does_not_need_spin(self) -> None:
        self.commit("conformance.toml", MANIFEST.replace('mode = "shadow"', 'mode = "legacy"'))
        self.assertEqual(pc.decide(self.repo, {"EVENT_NAME": "workflow_dispatch"})["spin"], "false")

    def test_model_include_is_declared(self) -> None:
        (self.repo / "verify/spin/demo.pml").write_text('#include "inc.pml"\n', encoding="utf-8")
        declared, spin = pc.manifest_files(self.repo, {"protocol": {"demo": {
            "backend": "tla", "model": "verify/spin/demo.pml"}}})
        self.assertIn("verify/spin/demo.pml", declared)
        self.assertFalse(spin)

    def test_cli_decide_writes_github_output(self) -> None:
        out_file = self.repo / "gh_output"
        env = dict(os.environ, EVENT_NAME="pull_request", GITHUB_OUTPUT=str(out_file))
        proc = subprocess.run([sys.executable, str(TOOLS / "protocol_conform.py"), "decide"],
                              cwd=self.repo, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("present=false\n", out_file.read_text(encoding="utf-8"))
        self.assertIn("run=false\n", out_file.read_text(encoding="utf-8"))


class TestRun(unittest.TestCase):
    def test_run_passes_tier_base_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bindir = Path(td)
            # a fake rco that records its arguments; a .cmd launcher on Windows
            stub = bindir / "rco_stub.py"
            stub.write_text(
                "import sys\nfrom pathlib import Path\n"
                "Path(__file__).with_name('args').write_text('\\n'.join(sys.argv[1:]), encoding='utf-8')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                (bindir / "rco.cmd").write_text(
                    f'@echo off\r\n"{sys.executable}" "{stub}" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding="utf-8")
            else:
                fake = bindir / "rco"
                fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
                fake.chmod(0o755)
            env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                       CONFORM_TIER="release", CONFORM_BASE="abc123", CONFORM_LOG=str(bindir / "c.log"))
            proc = subprocess.run([sys.executable, str(TOOLS / "protocol_conform.py"), "run"],
                                  env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual((bindir / "args").read_text(encoding="utf-8").split(),
                             ["conform", "--tier", "release", "--log", str(bindir / "c.log"), "--base", "abc123"])


def core_needs(**over: str) -> dict:
    needs = {j: {"result": "success"} for j in (
        "select", "reuse", "hygiene", "hidden_code", "protocol_conformance")}
    for j in ("pytest", "pytest_py311", "pytest_py313", "pytest_windows", "codeql_python",
              "codeql_actions", "pack", "actionlint", "validator"):
        needs[j] = {"result": "skipped"}
    for k, v in over.items():
        needs[k] = {"result": v}
    return needs


class TestCoreGateJudge(unittest.TestCase):
    def judge(self, needs: dict, plan: str, core_only: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, NEEDS=__import__("json").dumps(needs), PLAN=plan)
        env.pop("REUSED", None)
        cmd = [sys.executable, str(TOOLS / "gate_plan.py"), "judge"] + (["--core-only"] if core_only else [])
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, cwd=ROOT)

    def test_shared_job_success_is_green(self) -> None:
        proc = self.judge(core_needs(), '["select", "reuse", "hygiene", "hidden_code"]')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_shared_job_failure_is_red(self) -> None:
        proc = self.judge(core_needs(protocol_conformance="failure"), '["select", "reuse", "hygiene", "hidden_code"]')
        self.assertEqual(proc.returncode, 1)
        self.assertIn("protocol_conformance is failure, expected success", proc.stdout)

    def test_shared_job_skipped_after_pre_ci_is_red(self) -> None:
        proc = self.judge(core_needs(protocol_conformance="skipped"), '["select", "reuse", "hygiene", "hidden_code"]')
        self.assertEqual(proc.returncode, 1)

    def test_shared_job_skipped_when_pre_ci_failed_is_not_blamed(self) -> None:
        probs = gp.judge_shared_conform(core_needs(hygiene="failure", protocol_conformance="skipped"))
        self.assertEqual(probs, [])

    def test_caller_gate_ignores_nothing_new(self) -> None:
        # a caller that still plans and runs its own protocol_conformance job
        needs = {"core": {"result": "success"}, "protocol_conformance": {"result": "success"}}
        self.assertEqual(gp.judge_caller(needs, ["hygiene", "protocol_conformance"], "true"), [])
        needs["protocol_conformance"] = {"result": "failure"}
        self.assertTrue(gp.judge_caller(needs, ["hygiene", "protocol_conformance"], "true"))
        self.assertNotIn("protocol_conformance", cc.CORE_JOBS)

    def test_plain_judge_unchanged(self) -> None:
        needs = core_needs(protocol_conformance="failure")
        proc = self.judge(needs, '["select", "reuse", "hygiene", "hidden_code"]', core_only=False)
        # without --core-only an unplanned job that ran is red, as before
        self.assertEqual(proc.returncode, 1)


class TestWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        start = self.text.index("\n  protocol_conformance:\n")
        self.block = self.text[start:self.text.index("\n  core_gate:\n")]

    def test_job_runs_after_pre_ci_and_detects_manifest(self) -> None:
        self.assertIn("needs: [select, hygiene, hidden_code]", self.block)
        self.assertIn("needs.hygiene.result == 'skipped'", self.block)
        self.assertIn("protocol_conform.py decide", self.block)
        self.assertIn('"repo-context-optimizer>=0.5.0"', self.block)
        self.assertIn("protocol_conform.py run", self.block)
        self.assertIn("fetch-depth: 0", self.block)

    def test_spin_install_has_microsoft_repo_fallback(self) -> None:
        self.assertIn("steps.decide.outputs.spin == 'true'", self.block)
        self.assertIn("packages\\.microsoft\\.com", self.block)
        self.assertIn("apt-get install -y spin gcc", self.block)

    def test_core_gate_needs_shared_job(self) -> None:
        gate = self.text[self.text.index("\n  core_gate:\n"):]
        self.assertIn("      - protocol_conformance\n", gate.split("if: always()")[0])

    def test_drift_allows_caller_protocol_job_during_rollout(self) -> None:
        self.assertNotIn("protocol_conformance", cc.CORE_JOBS)
        self.assertTrue(hasattr(check_drift, "declared_gate_jobs"))

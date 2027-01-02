"""Shared ci-core protocol_conformance job: decide, run, core_gate, wiring."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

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
    def setUp(self) -> None:
        super().setUp()
        (self.repo / "verify/spin/demo.pml").write_text(
            '#include "first.h"\nactive proctype A() { skip }\n', encoding="utf-8")
        (self.repo / "verify/spin/first.h").write_text('#include "../nested/second.h"\n', encoding="utf-8")
        (self.repo / "verify/nested").mkdir()
        (self.repo / "verify/nested/second.h").write_text("#define X 1\n", encoding="utf-8")
        self.base = self.commit("conformance.toml", MANIFEST)

    def events(self, head: str) -> dict[str, dict[str, str]]:
        return {
            "fold": self.pr(head, "main", "release/1.0.0"),
            "main push": {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
                          "PUSH_BEFORE": self.base, "PUSH_AFTER": head},
            "tag": {"EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.0.0",
                    "PUSH_BEFORE": self.base, "PUSH_AFTER": head},
            "main queue": {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main",
                           "MQ_BASE": self.base, "MQ_HEAD": head},
        }

    def test_missing_manifest_skips(self) -> None:
        (self.repo / "conformance.toml").unlink()
        head = self.commit("src/demo.py", "x = 2\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["present"], out["run"], out["spin"]), ("false", "false", "false"))

    def test_model_include_and_manifest_changes_run_spin_on_every_event(self) -> None:
        paths = ("verify/spin/demo.pml", "verify/spin/first.h", "verify/nested/second.h", "conformance.toml")
        for path in paths:
            with self.subTest(path=path):
                git(self.repo, "checkout", "-q", "--detach", self.base)
                content = (self.repo / path).read_text(encoding="utf-8")
                if path == "conformance.toml":
                    content += 'defines = ["X=2"]\n'
                else:
                    content += "/* changed */\n"
                head = self.commit(path, content)
                out = pc.decide(self.repo, self.pr(head))
                self.assertEqual((out["run"], out["spin"], out["tier"], out["base"]),
                                 ("true", "true", "pr", self.base))
                for name, env in self.events(head).items():
                    out = pc.decide(self.repo, env)
                    self.assertEqual((out["run"], out["spin"], out["tier"]), ("true", "true", "release"), name)

    def test_code_ci_test_and_docs_changes_skip_until_full_event(self) -> None:
        paths = ("src/demo.py", "src/other.py", ".github/workflows/ci.yml", "tests/test_demo.py",
                 "docs/a.md", "verify/spin/unrelated.h")
        for path in paths:
            with self.subTest(path=path):
                git(self.repo, "checkout", "-q", "--detach", self.base)
                (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                head = self.commit(path, "changed\n")
                ordinary = [
                    self.pr(head),
                    self.pr(head, "main", "feat"),
                    {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/1.0.0",
                     "PUSH_BEFORE": self.base, "PUSH_AFTER": head},
                    {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/release/1.0.0",
                     "MQ_BASE": self.base, "MQ_HEAD": head},
                ]
                for env in ordinary:
                    out = pc.decide(self.repo, env)
                    self.assertEqual((out["present"], out["run"], out["spin"]), ("true", "false", "false"), env)
                for name, env in self.events(head).items():
                    out = pc.decide(self.repo, env)
                    self.assertEqual((out["run"], out["spin"], out["tier"]), ("true", "false", "release"), name)

    def test_docs_only_change_skips(self) -> None:
        head = self.commit("docs/a.md", "b\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["present"], out["run"], out["spin"]), ("true", "false", "false"))

    def test_manifest_change_runs_with_documentation(self) -> None:
        self.commit("docs/a.md", "b\n")
        head = self.commit("conformance.toml", MANIFEST + 'tests = ["docs/a.md"]\n')
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["run"], out["spin"]), ("true", "true"))

    def test_deleted_or_renamed_model_and_include_run_spin(self) -> None:
        for path, rename in (("verify/spin/demo.pml", False), ("verify/spin/demo.pml", True),
                             ("verify/nested/second.h", False)):
            with self.subTest(path=path, rename=rename):
                git(self.repo, "checkout", "-q", "--detach", self.base)
                if rename:
                    git(self.repo, "mv", path, "verify/spin/renamed.txt")
                else:
                    git(self.repo, "rm", "-q", path)
                git(self.repo, "commit", "-qm", "remove")
                head = git(self.repo, "rev-parse", "HEAD")
                out = pc.decide(self.repo, self.pr(head))
                self.assertEqual((out["run"], out["spin"]), ("true", "true"))

    def test_declared_model_under_docs_with_other_extension(self) -> None:
        self.commit("conformance.toml", MANIFEST.replace("verify/spin/demo.pml", "docs/model.promela"))
        self.base = self.commit("docs/model.promela", "active proctype A() { skip }\n")
        head = self.commit("docs/model.promela", "active proctype B() { skip }\n")
        out = pc.decide(self.repo, self.pr(head))
        self.assertEqual((out["run"], out["spin"]), ("true", "true"))

    def test_fold_compares_against_merge_base(self) -> None:
        branch = self.commit("src/demo.py", "x = 2\n")
        git(self.repo, "checkout", "-q", "--detach", self.base)
        main = self.commit("verify/spin/demo.pml", "active proctype B() { skip }\n")
        git(self.repo, "checkout", "-q", "--detach", branch)
        env = self.pr(branch, "main", "release/1.0.0")
        env["PR_BASE"] = main
        out = pc.decide(self.repo, env)
        self.assertEqual((out["run"], out["spin"], out["base"]), ("true", "false", self.base))

    def test_dispatch_and_schedule_run_full_spin(self) -> None:
        head = self.commit("docs/a.md", "b\n")
        for event in ("workflow_dispatch", "schedule"):
            env = {"EVENT_NAME": event, "PUSH_BEFORE": self.base, "PUSH_AFTER": head}
            out = pc.decide(self.repo, env)
            self.assertEqual((out["run"], out["spin"], out["tier"]), ("true", "true", "release"), event)

    def test_no_usable_base_runs_full_check(self) -> None:
        head = self.commit("src/demo.py", "x = 2\n")
        events = [
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/1.0.0", "PUSH_BEFORE": "0" * 40},
            {"EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.0.0"},
            {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/1.0.0", "PR_HEAD": head},
            {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/1.0.0"},
        ]
        for env in events:
            out = pc.decide(self.repo, env)
            self.assertEqual((out["run"], out["spin"]), ("true", "true"), env)

    def test_diff_failure_runs_full_check(self) -> None:
        head = self.commit("src/demo.py", "x = 2\n")
        real = pc._git

        def fail_diff(*args: str) -> subprocess.CompletedProcess[str]:
            if args[0] == "diff":
                return subprocess.CompletedProcess(args, 1, "", "failed")
            return real(*args)

        with mock.patch.object(pc, "_git", side_effect=fail_diff):
            for env in [self.pr(head), *self.events(head).values()]:
                out = pc.decide(self.repo, env)
                self.assertEqual((out["run"], out["spin"]), ("true", "true"), env)

    def test_unreadable_manifest_runs(self) -> None:
        self.commit("conformance.toml", "version = [\n")
        out = pc.decide(self.repo, {"EVENT_NAME": "workflow_dispatch"})
        self.assertEqual((out["run"], out["spin"]), ("true", "true"))
        self.base = git(self.repo, "rev-parse", "HEAD")
        head = self.commit("docs/a.md", "c\n")
        self.assertEqual(pc.decide(self.repo, self.pr(head))["run"], "true")

    def test_legacy_and_other_backends_do_not_need_spin(self) -> None:
        for manifest in (MANIFEST.replace('mode = "shadow"', 'mode = "legacy"'),
                         MANIFEST.replace('backend = "spin"', 'backend = "tlc"')):
            head = self.commit("conformance.toml", manifest)
            out = pc.decide(self.repo, self.pr(head))
            self.assertEqual((out["run"], out["spin"]), ("true", "false"))
            self.assertEqual(pc.decide(self.repo, {"EVENT_NAME": "workflow_dispatch"})["spin"], "false")

    def test_cli_decide_writes_github_output(self) -> None:
        out_file = self.repo / "gh_output"
        head = self.commit("verify/spin/first.h", "#define Y 2\n")
        env = dict(os.environ, **self.pr(head), GITHUB_OUTPUT=str(out_file))
        proc = subprocess.run([sys.executable, str(TOOLS / "protocol_conform.py"), "decide"],
                              cwd=self.repo, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("present=true\n", out_file.read_text(encoding="utf-8"))
        self.assertIn("run=true\nspin=true\n", out_file.read_text(encoding="utf-8"))
        out_file.unlink()
        head = self.commit("src/demo.py", "x = 3\n")
        self.base = git(self.repo, "rev-parse", "HEAD~1")
        env = dict(os.environ, **self.pr(head), GITHUB_OUTPUT=str(out_file))
        proc = subprocess.run([sys.executable, str(TOOLS / "protocol_conform.py"), "decide"],
                              cwd=self.repo, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("run=false\nspin=false\n", out_file.read_text(encoding="utf-8"))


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


    def test_run_selects_static_checks_only_when_spin_is_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "conformance.toml").write_text(MANIFEST, encoding="utf-8")
            previous = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.object(pc.shutil, "which", return_value="/missing/rco"), \
                     mock.patch.object(pc.subprocess, "run", return_value=SimpleNamespace(returncode=3)) as call:
                    for spin in ("true", "false", ""):
                        env = {"CONFORM_TIER": "release", "CONFORM_BASE": "abc123", "CONFORM_SPIN": spin}
                        self.assertEqual(pc.run(env), 3)
                        cmd = call.call_args.args[0]
                        if spin == "false":
                            self.assertEqual(cmd[:3], [sys.executable, str((TOOLS / "protocol_conform.py").resolve()),
                                                       "_run-without-spin"])
                        else:
                            self.assertNotIn("_run-without-spin", cmd)
                        self.assertEqual(cmd[-4:], ["--log", "conform.log", "--base", "abc123"])
                    (root / "conformance.toml").write_text(MANIFEST.replace('"spin"', '"tlc"'), encoding="utf-8")
                    pc.run({"CONFORM_SPIN": "false"})
                    self.assertNotIn("_run-without-spin", call.call_args.args[0])
            finally:
                os.chdir(previous)


class TestWithoutSpin(unittest.TestCase):
    def test_adapter_preserves_static_checks_and_missing_model_errors(self) -> None:
        class FakeSpinAdapter:
            def run_checks(self, spec, model):
                raise AssertionError("SPIN must not run")

            def capabilities(self):
                raise AssertionError("SPIN version must not run")

            def flags(self):
                return ()

        class FakeOtherAdapter:
            def run_checks(self, spec, model):
                return ["other backend"]

        spin, other = FakeSpinAdapter(), FakeOtherAdapter()
        original_run, original_cap = FakeSpinAdapter.run_checks, FakeSpinAdapter.capabilities
        summary = SimpleNamespace(passed=0)
        results = []

        def original_check(decl, repo, backends, summary, notes):
            backend = spin if decl.backend == "spin" else other
            if decl.backend == "spin" and decl.model == "missing.pml":
                results.append("model file missing")
                return None
            found = backend.run_checks(SimpleNamespace(name=decl.name), Path(decl.model))
            if backend is spin:
                summary.passed += len(found)
            return decl.name

        modules = {}
        for name in ("rco", "rco.cli", "rco.conform", "rco.conform.run", "rco.conform.adapters",
                     "rco.conform.results", "rco.conform.spin"):
            modules[name] = ModuleType(name)
            if "." in name:
                parent, child = name.rsplit(".", 1)
                setattr(modules[parent], child, modules[name])
        modules["rco.conform.run"]._check_protocol = original_check
        modules["rco.conform.adapters"].BackendCapability = lambda *args: args
        modules["rco.conform.results"].CheckResult = lambda *args: args
        modules["rco.conform.results"].Status = SimpleNamespace(PASS="pass")
        modules["rco.conform.spin"].SpinAdapter = FakeSpinAdapter

        def cli(args):
            self.assertEqual(args, ["conform", "--tier", "release"])
            notes = []
            for name, backend, model in (("a", "spin", "a.pml"), ("b", "spin", "missing.pml"),
                                         ("c", "tlc", "c.tla")):
                decl = SimpleNamespace(name=name, backend=backend, model=model)
                extracted = modules["rco.conform.run"]._check_protocol(decl, Path("."), None, summary, notes)
                if extracted:
                    results.extend([f"{name}: extracted", f"{name}: anchors and drift"])
            self.assertEqual(spin.capabilities()[1], "skipped")
            self.assertEqual(notes, ["a: SPIN model check skipped; model inputs unchanged"])
            return 1

        modules["rco.cli"].main = cli
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(pc.main(["_run-without-spin", "--tier", "release"]), 1)
        self.assertEqual(results, ["a: extracted", "a: anchors and drift", "model file missing",
                                   "c: extracted", "c: anchors and drift"])
        self.assertEqual(summary.passed, 0)
        self.assertIs(FakeSpinAdapter.run_checks, original_run)
        self.assertIs(FakeSpinAdapter.capabilities, original_cap)
        self.assertIs(modules["rco.conform.run"]._check_protocol, original_check)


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
        self.assertIn("CONFORM_SPIN: ${{ steps.decide.outputs.spin }}", self.block)
        self.assertIn("packages\\.microsoft\\.com", self.block)
        self.assertIn("apt-get install -y spin gcc", self.block)

    def test_core_gate_needs_shared_job(self) -> None:
        gate = self.text[self.text.index("\n  core_gate:\n"):]
        self.assertIn("      - protocol_conformance\n", gate.split("if: always()")[0])

    def test_drift_allows_caller_protocol_job_during_rollout(self) -> None:
        self.assertNotIn("protocol_conformance", cc.CORE_JOBS)
        self.assertTrue(hasattr(check_drift, "declared_gate_jobs"))

"""Tests for compact CI failure triage; all GitHub calls are local fixtures."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import ci_triage as ct  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "ci_triage"
REPO = "si4ai/example"


def fixture(name: str) -> dict:
    return json.loads((FIX / (name + ".json")).read_text(encoding="utf-8"))


class TriageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ci-triage-")
        self.addCleanup(self.tmp.cleanup)
        self.calls: list[list[str]] = []
        self.lock = threading.Lock()
        self.annotations: dict[int, list[dict]] = {}
        self.escape_retry = False
        self.use("pytest")
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        patcher = mock.patch.object(ct, "gh", side_effect=self.fake_gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, name: str):
        self.data = copy.deepcopy(fixture(name))

    def fake_gh(self, args: list[str]) -> str:
        with self.lock:
            self.calls.append(list(args))
        if args[:2] == ["repo", "view"]:
            return json.dumps({"nameWithOwner": REPO})
        self.assertEqual(args[0], "api")
        path = args[1]
        prefix = f"repos/{REPO}/"
        self.assertTrue(path.startswith(prefix), path)
        path = path[len(prefix):]
        run = self.data["run"]
        if path == "pulls/42":
            return json.dumps({"head": {"sha": run["head_sha"]}})
        if path.startswith("actions/runs?"):
            self.assertIn("head_sha=" + run["head_sha"], path)
            return json.dumps({"workflow_runs": self.data.get("runs", [run])})
        if path == f"actions/runs/{run['id']}":
            return json.dumps(run)
        if path == f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100&page=1":
            jobs = [{k: v for k, v in j.items() if k != "log"} for j in self.data["jobs"]]
            return json.dumps({"jobs": jobs})
        m = re.fullmatch(r"check-runs/(\d+)/annotations\?per_page=100&page=1", path)
        if m:
            return json.dumps(self.annotations.get(int(m.group(1)), []))
        m = re.fullmatch(r"actions/jobs/(\d+)/logs", path)
        if m:
            if self.escape_retry and "--allow-escape-sequences" not in args:
                raise ct.TriageError("the response contains terminal escape sequences; pass --allow-escape-sequences")
            job = next(j for j in self.data["jobs"] if j["id"] == int(m.group(1)))
            if "log" not in job:
                raise AssertionError(f"unexpected log download for {job['name']}")
            return job["log"]
        raise AssertionError(f"unexpected gh call: {args}")

    def run_triage(self, *args: str, infer: bool = False, select: bool = True):
        argv = ["triage"]
        if select:
            argv.append(str(self.data["run"]["id"]))
        if not infer:
            argv.extend(["--repo", REPO])
        argv.extend(args)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ct.main(argv)
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args: str, **kw) -> str:
        code, out, err = self.run_triage(*args, **kw)
        self.assertEqual(code, 0, err)
        return out

    def downloads(self) -> set[str]:
        names = {str(j["id"]): j["name"] for j in self.data["jobs"]}
        result = set()
        for call in self.calls:
            if len(call) > 1:
                m = re.search(r"(?:actions/jobs/(\d+)/logs|check-runs/(\d+)/annotations)", call[1])
                if m:
                    result.add(names[m.group(1) or m.group(2)])
        return result

    def single(self, name: str, log: str, step: str = "check"):
        self.data = {
            "run": {"id": 100, "name": "ci", "head_branch": "feat/example", "head_sha": "a" * 40,
                    "status": "completed", "conclusion": "failure", "run_attempt": 1},
            "jobs": [{"id": 1, "name": name, "status": "completed", "conclusion": "failure",
                      "steps": [{"name": step, "conclusion": "failure"}], "log": log}],
        }

    def test_pytest_multi_leg_deduplication(self):
        out = self.ok(infer=True)
        self.assertIn(["repo", "view", "--json", "nameWithOwner"], self.calls)
        self.assertEqual(out.count("ModuleNotFoundError: No module named 'cryptography'"), 1)
        self.assertIn("6 legs: pytest, py310, py311, py313, windows 3.10, windows 3.13", out)
        self.assertIn("src/hybrid_classifier/bundles/signing.py:90", out)
        self.assertIn("[WinError 2]", out)
        self.assertIn("2 legs: windows 3.10, windows 3.13", out)
        self.assertIn("repro: python -m pytest -q", out)
        self.assertLessEqual(len(out.splitlines()), 20)
        data = json.loads(self.ok("--json"))
        self.assertEqual([len(f["tests"]) for f in data["failures"]], [5, 3])

    def test_secondary_gates_cancellations_and_timeouts_are_not_downloaded(self):
        self.data["jobs"].extend([
            {"id": 901, "name": "package", "status": "completed", "conclusion": "cancelled", "steps": []},
            {"id": 902, "name": "slow", "status": "completed", "conclusion": "timed_out", "steps": []},
        ])
        data = json.loads(self.ok("--json"))
        self.assertEqual(len(data["primary"]), 6)
        self.assertEqual([s["reason"] for s in data["secondary"]],
                         ["cancelled", "timed_out", "gate", "gate"])
        self.assertEqual(self.downloads(), {p["name"] for p in data["primary"]})
        self.assertEqual(self.calls[0], ["api", f"repos/{REPO}/actions/runs/{self.data['run']['id']}"])
        self.assertIn("/jobs?", self.calls[1][1])
        out = self.ok()
        self.assertEqual(sum(line.startswith("Secondary jobs:") for line in out.splitlines()), 1)
        self.assertIn("2 gate", out)

    def test_hygiene_and_pr_text(self):
        self.use("hygiene")
        data = json.loads(self.ok("--json"))
        self.assertEqual(data["failures"][0]["kind"], "hygiene")
        self.assertEqual(data["failures"][0]["error"], "personal name token")
        self.assertEqual(data["failures"][0]["location"], "git commit 69df41920dfe diff")
        self.single("pr_text", fixture("pr_text")["log"])
        data = json.loads(self.ok("--json"))
        self.assertEqual([(f["kind"], f["error"], f["location"]) for f in data["failures"]], [
            ("pr_text", "personal name token", "PR #42 title:1"),
            ("pr_text", "home path with a login name", "PR #42 body:7"),
        ])

    def test_gate_only_failure_reports_reuse_mismatch(self):
        self.use("gate")
        data = json.loads(self.ok("--json"))
        self.assertEqual([p["name"] for p in data["primary"]], ["ci_gate"])
        self.assertEqual(len(data["failures"]), 2)
        self.assertTrue(all(f["kind"] == "gate" for f in data["failures"]))
        self.assertIn("no passing run with its fingerprint", data["failures"][1]["error"])

    def test_collection_install_codeql_and_annotations(self):
        cases = [
            ("pytest", "================ ERRORS ================\n"
             "________________ ERROR collecting tests/test_a.py ________________\n"
             "ImportError while importing test module.\n"
             "E   ModuleNotFoundError: No module named 'missing_dep'\n"
             "tests/test_a.py:3: ModuleNotFoundError\n"
             "================ short test summary info ================\n"
             "ERROR tests/test_a.py\n", "collection", "tests/test_a.py:3"),
            ("install", "ERROR: No matching distribution found for missing-dep==1.0\n", "install", ""),
            ("hygiene", "hygiene report: aaaaaaaaaaaa..bbbbbbbbbbbb\n\n1 finding(s):\n"
             "- home path with a login name in src/a.py:12\n", "hygiene", "src/a.py:12"),
            ("codeql_python / analyze (python)", "##[error]Could not process query suite\n", "codeql", ""),
            ("reuse", "reuse fingerprint mismatch for package\n", "gate", ""),
        ]
        for name, log, kind, location in cases:
            with self.subTest(name=name):
                self.single(name, log)
                data = json.loads(self.ok("--json", "--no-cache"))
                self.assertEqual(data["failures"][0]["kind"], kind)
                self.assertEqual(data["failures"][0]["location"], location)
                self.assertEqual(data["fallbacks"], [])
        self.single("codeql_python / analyze (python)", "analysis stopped\n")
        self.annotations[1] = [{"annotation_level": "failure", "path": "src/a.py", "start_line": 8,
                               "title": "py/sql-injection", "message": "unsafe query"}]
        data = json.loads(self.ok("--json", "--no-cache"))
        self.assertEqual(data["failures"][0]["location"], "src/a.py:8")
        self.assertIn("unsafe query", data["failures"][0]["error"])

    def test_unittest_failure(self):
        log = ("======================================================================\n"
               "FAIL: test_one (test_example.Case.test_one)\n"
               "----------------------------------------------------------------------\n"
               "Traceback (most recent call last):\n"
               '  File "tests/test_example.py", line 9, in test_one\n'
               "    self.assertEqual(1, 2)\n"
               "AssertionError: 1 != 2\n")
        self.single("fixtures", log)
        data = json.loads(self.ok("--json"))
        self.assertEqual(data["failures"][0]["kind"], "unittest")
        self.assertEqual(data["failures"][0]["location"], "tests/test_example.py:9")

    def test_fallback_extracts_only_failed_step_tail(self):
        stamp = "2026-12-31T10:00:00.000Z "
        start = "2026-12-31T10:00:05Z "
        later = "2026-12-31T10:00:20Z "
        log = stamp + "##[group]Run setup\n" + stamp + "##[endgroup]\n" + stamp + "earlier setup\n"
        log += start + "##[group]Run check\n" + start + "echo source\n" + start + "##[endgroup]\n"
        log += "".join(start + f"\x1b[31mproblem line {i}\x1b[0m\n" for i in range(25))
        log += start + "\n" + start + "##[error]Process completed with exit code 2.\n"
        log += later + "##[group]Run cleanup\n" + later + "##[endgroup]\n" + later + "later cleanup\n"
        self.single("custom", log)
        self.data["jobs"][0]["steps"][0].update(
            started_at="2026-12-31T10:00:05Z", completed_at="2026-12-31T10:00:10Z")
        self.escape_retry = True
        data = json.loads(self.ok("--json"))
        self.assertEqual(data["fallbacks"][0]["tail"], [f"problem line {i}" for i in range(10, 25)])
        out = self.ok()
        self.assertIn("fell back to tail extraction", out)
        self.assertNotIn("later cleanup", out)
        self.assertNotIn("earlier setup", out)
        self.assertNotIn("2026-12-31T", out)
        self.assertNotIn("\x1b", out)
        self.assertLessEqual(len(out.splitlines()), 20)

    def test_redaction_in_markdown_json_and_cache(self):
        github = "gh" + "p_" + "A1b2C3d4" * 5
        aws = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        bearer = "bearer-value-" + "123456789"
        pem = ("-----BEGIN " + "RSA PRIVATE KEY-----\nprivate-material\n-----END "
               + "RSA PRIVATE KEY-----")
        branch = "fix/publish-pypi-nested-composite"
        self.single("custom", f"unexpected failure\n{github}\n{aws}\nAuthorization: Bearer {bearer}\n"
                    f"{pem}\npassword=hidden-password\n")
        self.data["run"]["head_branch"] = branch
        outputs = [self.ok(), self.ok("--json"), self.ok("--job", "custom", "--no-cache")]
        outputs += [p.read_text(encoding="utf-8") for p in Path(self.tmp.name).rglob("*.json")]
        for out in outputs:
            for secret in (github, aws, bearer, "private-material", "hidden-password"):
                self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", outputs[0])
        self.assertIn(branch, outputs[0])

    def test_json_formats_and_job_drilldown(self):
        a = json.loads(self.ok("--format", "json"))
        b = json.loads(self.ok("--json"))
        self.assertFalse(a["cached"])
        self.assertTrue(b["cached"])
        a.pop("cached")
        b.pop("cached")
        self.assertEqual(a, b)
        self.assertEqual(a["repo"], REPO)
        self.assertEqual(a["run_id"], 53003237155)
        self.calls.clear()
        out = self.ok("--job", "pytest_py310")
        self.assertEqual(self.downloads(), {"pytest_py310"})
        self.assertIn("Job 164115161826: pytest_py310", out)
        self.assertIn("Context (bounded tail", out)
        self.assertLessEqual(len(out.splitlines()), 30)
        gate = json.loads(self.ok("--json", "--job", "164115161826"))
        self.assertEqual(len(gate["primary"]), 1)
        code, _, err = self.run_triage("--job", "windows")
        self.assertEqual(code, 2)
        self.assertIn("matches several jobs", err)

    def test_cache_hit_refresh_and_new_attempt(self):
        self.ok()
        self.assertTrue(list(Path(self.tmp.name).rglob("*.json")))
        self.calls.clear()
        self.ok()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.downloads(), set())
        self.calls.clear()
        self.ok("--no-cache")
        self.assertEqual(len(self.downloads()), 6)
        self.data["run"]["run_attempt"] = 2
        self.calls.clear()
        data = json.loads(self.ok("--json"))
        self.assertFalse(data["cached"])
        self.assertEqual(data["attempt"], 2)
        self.assertEqual(len(self.downloads()), 6)

    def test_corrupt_cache_is_refetched(self):
        self.ok()
        for p in Path(self.tmp.name).rglob("*.json"):
            p.write_text("broken", encoding="utf-8")
        self.assertFalse(json.loads(self.ok("--json"))["cached"])

    def test_pull_request_selects_latest_completed_ci_run(self):
        run = self.data["run"]
        old = dict(run, id=1, created_at="2026-12-30T00:00:00Z", conclusion="failure")
        current = dict(run, created_at="2026-12-31T00:00:00Z")
        pending = dict(run, id=2, created_at="2026-12-31T01:00:00Z", status="in_progress", conclusion=None)
        other = dict(run, id=3, name="release", path=".github/workflows/release.yml",
                     created_at="2026-12-31T02:00:00Z")
        self.data["runs"] = [old, other, pending, current]
        data = json.loads(self.ok("--pr", "42", "--json", select=False))
        self.assertEqual(data["run_id"], run["id"])

    def test_pending_run_is_brief_and_not_cached(self):
        self.data["run"].update(status="in_progress", conclusion=None)
        out = self.ok()
        self.assertIn("in_progress", out)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertEqual(self.downloads(), set())
        self.assertEqual(list(Path(self.tmp.name).rglob("*.json")), [])

    def test_many_failures_remain_bounded(self):
        log = "".join(f"FAILED tests/test_many.py::test_{i} - AssertionError: value {i}\n" for i in range(30))
        self.single("pytest", log)
        self.data["jobs"].append({"id": 2, "name": "ci_gate", "status": "completed",
                                  "conclusion": "failure", "steps": []})
        out = self.ok()
        self.assertLessEqual(len(out.splitlines()), 20)
        self.assertIn("more failure group(s)", out)
        self.assertIn("Secondary jobs: 1", out)

    def test_invalid_arguments_are_actionable(self):
        for args in (("--pr", "2"), ("--jsno",), ("--job", "missing")):
            with self.subTest(args=args):
                code, _, err = self.run_triage(*args)
                self.assertEqual(code, 2)
                self.assertTrue(err)
        code, _, err = self.run_triage("--jsno")
        self.assertIn("--json", err)


class DispatchCase(unittest.TestCase):
    def cli(self, *args: str):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1",
                   MILL_TW_WATCH="test", GH_TOKEN="test", AED_TELEMETRY_PATH="off")
        return subprocess.run([sys.executable, "-m", "si4ai_cli", *args], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_help_and_unknown_command(self):
        for args in (("ci", "--help"), ("ci", "triage", "--help")):
            with self.subTest(args=args):
                p = self.cli(*args)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("triage", p.stdout)
                self.assertIn("--json", p.stdout)
        p = self.cli("ci", "trige")
        self.assertEqual(p.returncode, 2)
        self.assertIn("Did you mean 'triage'?", p.stderr)


if __name__ == "__main__":
    unittest.main()

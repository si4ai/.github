"""Windows matrix and daily OS legs reuse an earlier pass on the same fingerprint."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import reuse_pass as rp  # noqa: E402

REPO = "si4ai/example"
HEAD = "a" * 40
WF = ".github/workflows/ci.yml"


def v2(job, digest, scope="full", py="3.12", os_name="Windows-X64"):
    return rp.input_key_for(job, digest, os_name=os_name, py_version=py, scope_mode=scope)


def cr(cid, conclusion, done, name, run_id=500):
    url = f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}"
    return {"id": cid, "name": name, "status": "completed", "conclusion": conclusion,
            "completed_at": done, "head_sha": HEAD, "html_url": url, "details_url": url}


class Api:
    def __init__(self, runs, keys, event="pull_request"):
        self.runs = runs
        self.keys = keys
        self.event = event

    def __call__(self, path):
        if "/check-runs" in path:
            return {"total_count": len(self.runs), "check_runs": list(self.runs)}
        if "/actions/workflows/" in path or "/actions/runs?" in path:
            return {"workflow_runs": []}
        if "/pulls/" in path:
            return []
        if "/actions/runs/" in path:
            return {"repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                    "event": self.event, "path": WF}
        if "/actions/jobs/" in path:
            jid = int(path.rsplit("/", 1)[1])
            steps = [{"name": "setup", "conclusion": "success"}]
            if self.keys.get(jid):
                steps.append({"name": self.keys[jid], "conclusion": "success"})
            conclusion = next((r["conclusion"] for r in self.runs if r["id"] == jid), "success")
            return {"conclusion": conclusion, "steps": steps}
        raise AssertionError(path)


def leg(version, cid, conclusion="success", done="2027-01-02T08:00:00Z", caller="core"):
    return cr(cid, conclusion, done, f"{caller} / pytest_windows ({version})")


class WindowsMatrix(unittest.TestCase):
    def job(self, runs, keys, versions, digest="abc"):
        keys_wanted = {"pytest_windows": v2("pytest_windows", digest, py="3.10")}
        old = os.environ.get("REUSE_OS_PYTHON_VERSIONS")
        os.environ["REUSE_OS_PYTHON_VERSIONS"] = json.dumps(versions)
        try:
            return rp.find(Api(runs, keys), REPO, "", HEAD, ["pytest_windows"], keys_wanted, WF,
                           log=lambda _m: None)["pytest_windows"]
        finally:
            if old is None:
                os.environ.pop("REUSE_OS_PYTHON_VERSIONS", None)
            else:
                os.environ["REUSE_OS_PYTHON_VERSIONS"] = old

    def test_two_version_matrix_all_green_is_reused(self):
        runs = [leg("3.12", 1), leg("3.13", 2)]
        keys = {1: v2("pytest_windows", "abc", py="3.12"), 2: v2("pytest_windows", "abc", py="3.13")}
        self.assertIsNotNone(self.job(runs, keys, ["3.12", "3.13"]))

    def test_two_version_matrix_one_leg_failed_is_not_reused(self):
        runs = [leg("3.12", 1), leg("3.13", 2, conclusion="failure")]
        keys = {1: v2("pytest_windows", "abc", py="3.12"), 2: v2("pytest_windows", "abc", py="3.13")}
        self.assertIsNone(self.job(runs, keys, ["3.12", "3.13"]))

    def test_two_version_matrix_missing_leg_is_not_reused(self):
        runs = [leg("3.12", 1)]
        keys = {1: v2("pytest_windows", "abc", py="3.12")}
        self.assertIsNone(self.job(runs, keys, ["3.12", "3.13"]))

    def test_single_version_matrix_green_is_reused(self):
        runs = [leg("3.12", 1)]
        keys = {1: v2("pytest_windows", "abc", py="3.12")}
        self.assertIsNotNone(self.job(runs, keys, ["3.12"]))

    def test_single_version_matrix_failed_is_not_reused(self):
        runs = [leg("3.12", 1, conclusion="failure")]
        keys = {1: v2("pytest_windows", "abc", py="3.12")}
        self.assertIsNone(self.job(runs, keys, ["3.12"]))

    def test_changed_inputs_are_not_reused(self):
        runs = [leg("3.12", 1), leg("3.13", 2)]
        keys = {1: v2("pytest_windows", "old", py="3.12"), 2: v2("pytest_windows", "old", py="3.13")}
        self.assertIsNone(self.job(runs, keys, ["3.12", "3.13"], digest="new"))

    def test_default_versions_do_not_match_a_312_313_matrix(self):
        runs = [leg("3.12", 1), leg("3.13", 2)]
        keys = {1: v2("pytest_windows", "abc", py="3.12"), 2: v2("pytest_windows", "abc", py="3.13")}
        self.assertIsNone(self.job(runs, keys, ["3.10", "3.13"]))


class LegKey(unittest.TestCase):
    def run_leg(self, event, runs=(), keys=None, version="3.12"):
        env = {
            "GITHUB_REPOSITORY": REPO, "HEAD_SHA": HEAD, "GH_TOKEN": "t",
            "EVENT_NAME": event, "PR_HEAD_REPO": REPO, "PR_BASE_REF": "release/0.5.1",
            "REUSE_INPUT_HASH": "true", "REUSE_SCOPE_MODE": "full",
            "RUNNER_OS": "Windows", "RUNNER_ARCH": "X64",
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            env["GITHUB_OUTPUT"] = str(out)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = rp.main(["--leg-reuse", "pytest_windows", "--leg-python", version, "--input-hash"],
                               env=env, fetch=Api(list(runs), keys or {}, event="schedule"), root=ROOT)
            text = out.read_text() if out.exists() else ""
        return code, text, buf.getvalue()

    def outputs(self, text):
        got = {}
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                got[k] = v
        return got

    def test_leg_reuse_emits_the_recording_key(self):
        code, text, _ = self.run_leg("pull_request")
        self.assertEqual(code, 0)
        got = self.outputs(text)
        self.assertEqual(got.get("reused"), "false")
        key = got.get("key", "")
        self.assertTrue(key.startswith("reuse-key v2 "), text)
        parts = rp.parse_v2_key(key)
        self.assertEqual(parts.get("job"), "pytest_windows")
        self.assertEqual(parts.get("py"), "3.12")
        self.assertEqual(parts.get("os"), "Windows-X64")
        self.assertEqual(parts.get("scope"), "full")

    def test_scheduled_leg_reuses_unchanged_fingerprint(self):
        digest = rp.input_hash(ROOT, "pytest_windows")
        runs = [cr(1, "success", "2027-01-01T10:00:00Z", "pytest_os / pytest_macos (macos, 3.12)")]
        runs[0]["name"] = "pytest_os / pytest_windows (windows, 3.12)"
        keys = {1: v2("pytest_windows", digest, py="3.12")}
        code, text, log = self.run_leg("schedule", runs, keys)
        self.assertEqual(code, 0, log)
        self.assertEqual(self.outputs(text).get("reused"), "true", log)

    def test_scheduled_leg_runs_when_fingerprint_changed(self):
        runs = [cr(1, "success", "2027-01-01T10:00:00Z", "pytest_os / pytest_windows (windows, 3.12)")]
        keys = {1: v2("pytest_windows", "different-inputs", py="3.12")}
        code, text, log = self.run_leg("schedule", runs, keys)
        self.assertEqual(code, 0, log)
        self.assertEqual(self.outputs(text).get("reused"), "false", log)

    def test_manual_dispatch_leg_still_runs_fresh(self):
        digest = rp.input_hash(ROOT, "pytest_windows")
        runs = [cr(1, "success", "2027-01-01T10:00:00Z", "pytest_os / pytest_windows (windows, 3.12)")]
        keys = {1: v2("pytest_windows", digest, py="3.12")}
        code, text, log = self.run_leg("workflow_dispatch", runs, keys)
        self.assertEqual(code, 0, log)
        self.assertEqual(self.outputs(text).get("reused"), "false", log)


class WorkflowCopy(unittest.TestCase):
    def test_pytest_os_copies_toml_helper_beside_reuse_pass(self):
        text = (ROOT / ".github/workflows/pytest_os.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count('cp .si4ai-github/tools/_toml_compat.py "$RUNNER_TEMP/_toml_compat.py"'), 3)

    def test_copied_reuse_pass_starts_from_runner_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(ROOT / "tools/reuse_pass.py", tmp)
            shutil.copy(ROOT / "tools/_toml_compat.py", tmp)
            proc = subprocess.run(
                [sys.executable, str(Path(tmp) / "reuse_pass.py"), "--key", "pytest_macos", "--input-hash"],
                cwd=ROOT, capture_output=True, text=True,
                env=dict(os.environ, RUNNER_OS="macOS", RUNNER_ARCH="ARM64", REUSE_SCOPE_MODE="full"),
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reuse-key v2 job=pytest_macos", proc.stdout)

    def test_ci_core_reuse_uses_the_windows_matrix_versions(self):
        text = (ROOT / ".github/workflows/ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("REUSE_OS_PYTHON_VERSIONS: ${{ inputs.python_versions }}", text)
        self.assertIn("${{ steps.leg_reuse.outputs.key }}", text)


if __name__ == "__main__":
    unittest.main()

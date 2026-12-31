"""Regression checks for fingerprint-indexed reuse."""
from __future__ import annotations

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


def v2(job, digest, scope="selected", py="3.12.9", os_name="Linux-X64"):
    return rp.input_key_for(job, digest, os_name=os_name, py_version=py, scope_mode=scope)


def cr(cid, conclusion, done, name, sha=HEAD, run_id=500, status="completed"):
    url = f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}"
    return {"id": cid, "name": name, "status": status, "conclusion": conclusion, "completed_at": done,
            "head_sha": sha, "html_url": url, "details_url": url}


class KeyedApi:
    def __init__(self, runs, keys, workflow_runs=None, run_over=None):
        self.runs = runs
        self.keys = keys
        self.workflow_runs = workflow_runs or []
        self.run_over = run_over or {}
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if "/pulls/" in path:
            return [{"sha": HEAD, "commit": {"tree": {"sha": "T1"}}}]
        if "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            rows = [r for r in self.runs if r["head_sha"] == sha]
            return {"total_count": len(rows), "check_runs": rows}
        if "/actions/workflows/" in path or "/actions/runs?" in path:
            return {"workflow_runs": list(self.workflow_runs)}
        if "/actions/runs/" in path:
            run = {"repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                   "event": "pull_request", "path": WF}
            run.update(self.run_over)
            return run
        if "/actions/jobs/" in path:
            jid = int(path.rsplit("/", 1)[1])
            key = self.keys.get(jid, "")
            steps = [{"name": "setup", "conclusion": "success"}]
            if key:
                steps.append({"name": key, "conclusion": "success"})
            conclusion = "success"
            for r in self.runs:
                if r["id"] == jid:
                    conclusion = r["conclusion"] or "success"
            return {"conclusion": conclusion, "steps": steps}
        raise AssertionError(path)


class FingerprintIndex(unittest.TestCase):
    def test_unrelated_intervening_run_does_not_hide_matching_pass(self):
        job = "pytest"
        want = v2(job, "d8f5")
        other = v2(job, "ffff")
        api = KeyedApi(
            [cr(1, "success", "2026-12-10T10:00:00Z", job),
             cr(2, "success", "2026-12-10T11:00:00Z", job, run_id=501)],
            {1: want, 2: other},
        )
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertEqual(out[job]["id"], 1)

    def test_newer_failure_of_same_fingerprint_blocks_reuse(self):
        job = "pytest"
        want = v2(job, "d8f5")
        api = KeyedApi(
            [cr(1, "success", "2026-12-10T10:00:00Z", job),
             cr(2, "failure", "2026-12-10T11:00:00Z", job, run_id=501)],
            {1: want, 2: want},
        )
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertIsNone(out[job])

    def test_newer_failure_of_other_fingerprint_does_not_block(self):
        job = "pytest"
        want = v2(job, "d8f5")
        other = v2(job, "ffff")
        api = KeyedApi(
            [cr(1, "success", "2026-12-10T10:00:00Z", job),
             cr(2, "failure", "2026-12-10T11:00:00Z", job, run_id=501)],
            {1: want, 2: other},
        )
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertEqual(out[job]["id"], 1)

    def test_workflow_runs_are_filtered_to_the_target_workflow(self):
        job = "pytest"
        want = v2(job, "d8f5")
        api = KeyedApi([cr(1, "success", "2026-12-10T10:00:00Z", job)], {1: want})
        rp.find(api, REPO, "", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertTrue(any("/actions/workflows/ci.yml/runs" in c for c in api.calls))
        self.assertFalse(any(c.endswith("/actions/runs?per_page=100") for c in api.calls))

    def test_api_responses_are_cached_within_a_lookup(self):
        job = "pytest"
        want = v2(job, "d8f5")
        api = KeyedApi([cr(1, "success", "2026-12-10T10:00:00Z", job)], {1: want})
        rp.find(api, REPO, "9", HEAD, [job, "pytest"], {job: want}, WF, log=lambda _m: None)
        checks = [c for c in api.calls if "/check-runs" in c and "page=1" in c]
        self.assertEqual(len(checks), 1)


class ReusableNames(unittest.TestCase):
    def test_codeql_reusable_workflow_name_matches(self):
        job = "codeql_python"
        want = v2(job, "abc", scope="selected")
        recorded = v2(job, "abc", scope="full")
        api = KeyedApi(
            [cr(1, "success", "2026-12-10T10:00:00Z", "codeql_python / analyze (python)")],
            {1: recorded},
        )
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertEqual(out[job]["id"], 1)

    def test_pack_requires_every_child_pass(self):
        job = "pack"
        want = v2(job, "abc", scope="selected")
        recorded = v2(job, "abc", scope="full")
        runs = [
            cr(1, "success", "2026-12-10T10:00:00Z", "pack / build_pack"),
            cr(2, "success", "2026-12-10T10:01:00Z", "pack / check_pack"),
            cr(3, "success", "2026-12-10T10:02:00Z", "pack / cli_smoke"),
        ]
        api = KeyedApi(runs, {1: recorded, 2: recorded, 3: recorded})
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertIsNotNone(out[job])

    def test_pack_child_failure_blocks_reuse(self):
        job = "pack"
        want = v2(job, "abc")
        runs = [
            cr(1, "success", "2026-12-10T10:00:00Z", "pack / build_pack"),
            cr(2, "failure", "2026-12-10T10:01:00Z", "pack / check_pack"),
            cr(3, "success", "2026-12-10T10:02:00Z", "pack / cli_smoke"),
        ]
        api = KeyedApi(runs, {1: want, 2: want, 3: want})
        out = rp.find(api, REPO, "9", HEAD, [job], {job: want}, WF, log=lambda _m: None)
        self.assertIsNone(out[job])


class LineEndings(unittest.TestCase):
    def test_windows_crlf_hashes_equal_linux_lf(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / "src").mkdir()
            (root / "src" / "mod.py").write_bytes(b"print(1)\n")
            subprocess.run(["git", "add", "src/mod.py"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.email=role@example.com", "-c", "user.name=role",
                            "commit", "-qm", "init"], cwd=root, check=True)
            lf = rp.input_hash(root, "pytest")
            (root / "src" / "mod.py").write_bytes(b"print(1)\r\n")
            crlf = rp.input_hash(root, "pytest")
            self.assertEqual(lf, crlf)
            self.assertTrue(lf)


class OsLegs(unittest.TestCase):
    def test_one_leg_can_reuse_when_another_leg_differs(self):
        job = "pytest_windows"
        digest = "abc123"
        key310 = v2(job, digest, scope="selected", py="3.10.16", os_name="Windows-X64")
        key313 = v2(job, digest, scope="selected", py="3.13.2", os_name="Windows-X64")
        other = v2(job, "other", scope="selected", py="3.10.16", os_name="Windows-X64")
        runs = [
            cr(1, "success", "2026-12-10T10:00:00Z", "pytest_windows / pytest_windows (windows, 3.10)"),
            cr(2, "success", "2026-12-10T11:00:00Z", "pytest_windows / pytest_windows (windows, 3.10)", run_id=501),
            cr(3, "success", "2026-12-10T10:00:00Z", "pytest_windows / pytest_windows (windows, 3.13)"),
        ]
        api = KeyedApi(runs, {1: key310, 2: other, 3: key313})
        run, why = rp.find_os_leg(api, REPO, runs, job, digest, "selected", "3.10", WF, {})
        self.assertIsNotNone(run, why)
        self.assertEqual(run["id"], 1)

    def test_full_os_pass_satisfies_selected_leg(self):
        job = "pytest_windows"
        digest = "abc123"
        recorded = v2(job, digest, scope="full", py="3.10.16", os_name="Windows-X64")
        runs = [cr(1, "success", "2026-12-10T10:00:00Z", "pytest_windows / pytest_windows (windows, 3.10)")]
        api = KeyedApi(runs, {1: recorded})
        run, why = rp.find_os_leg(api, REPO, runs, job, digest, "selected", "3.10", WF, {})
        self.assertIsNotNone(run, why)


class EventChain(unittest.TestCase):
    def test_pr_merge_group_and_push_reuse_same_fingerprint(self):
        job = "pytest"
        want = v2(job, "same")
        for event in ("pull_request", "merge_group", "push"):
            with self.subTest(event=event):
                api = KeyedApi(
                    [cr(1, "success", "2026-12-10T10:00:00Z", job)],
                    {1: want},
                    run_over={"event": "pull_request"},
                )
                pr = "9" if event == "pull_request" else ""
                out = rp.find(api, REPO, pr, HEAD, [job], {job: want}, WF, log=lambda _m: None)
                self.assertEqual(out[job]["id"], 1)


class WorkflowWiring(unittest.TestCase):
    def test_codeql_and_pack_record_keys_and_os_checks_legs(self):
        cq = (ROOT / ".github/workflows/codeql.yml").read_text(encoding="utf-8")
        pk = (ROOT / ".github/workflows/pack.yml").read_text(encoding="utf-8")
        osy = (ROOT / ".github/workflows/pytest_os.yml").read_text(encoding="utf-8")
        self.assertIn("--key \"$REUSE_JOB\" --input-hash", cq)
        self.assertEqual(pk.count("--key pack --input-hash"), 3)
        self.assertIn("--leg-reuse pytest_windows", osy)
        self.assertIn("--seen", osy)


if __name__ == "__main__":
    unittest.main()

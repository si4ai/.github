"""Tests for the compact GitHub helpers in tools/gh_helper.py.

Run: python3 -m unittest tests.test_gh_helper -v
A fake gh on PATH serves canned responses, so no network is used.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
OLD = "1" * 40
NEW = "2" * 40

FAKE_GH = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
state_path = os.environ["FAKE_GH_STATE"]
state = json.load(open(state_path))
if args[:1] == ["api"] and "-f" in args:
    # api -X GET PATH -f k=v ... : fold fields back into the query string.
    rest = args[1:]
    method = rest[:2] == ["-X", "GET"]
    if method:
        rest = rest[2:]
    fields = [rest[i + 1] for i, a in enumerate(rest) if a == "-f"]
    base = rest[0]
    args = ["api", base + (("?" if "?" not in base else "&") + "&".join(fields) if fields else "")]
mode = state.get("mode", "ok")
def out(obj):
    print(json.dumps(obj)); sys.exit(0)
def err(msg, code=1):
    print(msg, file=sys.stderr); sys.exit(code)
if mode == "auth":
    err("HTTP 401: Bad credentials (https://api.github.com/) Try authenticating with: gh auth login")
if args[:2] == ["repo", "view"]:
    out({"nameWithOwner": state.get("repo", "si4ai/demo")})
if args[:2] == ["repo", "clone"]:
    import subprocess
    subprocess.run(["git", "clone", "-q", state["clone_from"][args[2]], args[3]], check=True)
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    pr = state["pr"]
    n = state.get("views", 0) + 1
    state["views"] = n
    json.dump(state, open(state_path, "w"))
    if pr is None:
        err("GraphQL: Could not resolve to a PullRequest with the number of 999. (repository.pullRequest)")
    out(pr)
if args[:2] == ["pr", "checks"]:
    if "--required" in args:
        req = state.get("required")
        if req is None:
            err("no required checks reported")
        out(req)
    out(state.get("checks", []))
if args[:2] == ["pr", "create"]:
    out_url = state.get("pr_url", "https://github.com/si4ai/demo/pull/7")
    print(out_url); sys.exit(0)
if args[:1] == ["api"]:
    path = args[2] if args[1] == "--jq" else args[1]
    if path == "repos/si4ai/demo":
        out({"default_branch": "main"})
    if path.startswith("repos/si4ai/.github/commits/"):
        ref = path.rsplit("/", 1)[1]
        if ref in state.get("commits", {}):
            out({"sha": state["commits"][ref]})
        err("gh: not found (HTTP 404)", 1)
    if "/pulls?" in path:
        out(state.get("branch_prs", []))
    if "/pulls/" in path:
        n = path.rsplit("/", 1)[1]
        prs = state.get("prs", {})
        if n in prs:
            out(prs[n])
        err("gh: not found (HTTP 404)")
    if "/check-runs/" in path and "/annotations" in path:
        out([])
    if "/actions/jobs/" in path and "/logs" in path:
        jid = path.split("/actions/jobs/")[1].split("/")[0]
        sys.stdout.write(state.get("logs", {}).get(jid, ""))
        sys.exit(0)
    if "/attempts/" in path and "/jobs" in path:
        rid = path.split("/actions/runs/")[1].split("/")[0]
        out({"jobs": state["jobs"][rid][-1]})
    if "/actions/runs/" in path and path.endswith("/jobs?filter=latest&per_page=100&page=1"):
        rid = path.split("/actions/runs/")[1].split("/")[0]
        seq = state["jobs"][rid]
        i = min(state.get("polls", 0), len(seq) - 1)
        out({"jobs": seq[i]})
    if "/actions/runs?head_sha=" in path:
        sha = path.split("head_sha=")[1].split("&")[0]
        seq = state["runs_for"].get(sha, [[]])
        i = min(state.get("polls", 0), len(seq) - 1)
        state["polls"] = state.get("polls", 0) + 1
        json.dump(state, open(state_path, "w"))
        out({"workflow_runs": seq[i]})
    if "/actions/runs/" in path:
        rid = path.rsplit("/", 1)[1]
        runs = state.get("runs", {})
        if rid in runs:
            seq = runs[rid]
            if isinstance(seq, list):
                i = min(state.get("polls", 0), len(seq) - 1)
                state["polls"] = state.get("polls", 0) + 1
                json.dump(state, open(state_path, "w"))
                out(seq[i])
            out(seq)
        err("gh: not found (HTTP 404)")
err("unexpected gh call: " + " ".join(args), 1)
'''


def run(sha_runs):
    return sha_runs


class HelperCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-helper-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        if os.name == "nt":
            # Windows cannot exec a shebang script; dispatch through gh.cmd.
            (self.bin / "gh_fake.py").write_text(FAKE_GH.replace("{python}", sys.executable), encoding="utf-8")
            (self.bin / "gh.cmd").write_text(
                f'@echo off\r\n"{sys.executable}" "%~dp0gh_fake.py" %*\r\n', encoding="utf-8")
        else:
            gh = self.bin / "gh"
            gh.write_text(FAKE_GH.replace("{python}", sys.executable), encoding="utf-8")
            gh.chmod(0o755)
        self.state = self.tmp / "state.json"
        self.log = self.tmp / "gh.log"
        self.write_state({})

    def write_state(self, state: dict) -> None:
        base = {"repo": "si4ai/demo", "commits": {NEW: NEW, "2222222": NEW}}
        base.update(state)
        self.state.write_text(json.dumps(base), encoding="utf-8")

    def cli(self, *args: str, cwd: Path | None = None, **extra: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["PYTHONPATH"] = str(SRC)
        env["MILL_TW_WATCH"] = "test"
        env["GH_TOKEN"] = "test"
        env["FAKE_GH_STATE"] = str(self.state)
        env["FAKE_GH_LOG"] = str(self.log)
        env["AED_TELEMETRY_PATH"] = "off"
        env.update(extra)
        return subprocess.run([sys.executable, "-m", "si4ai_cli", *args], cwd=str(cwd or self.tmp),
                              env=env, capture_output=True, text=True, timeout=120)

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=si4ai-builder[bot]", "-c",
                               "user.email=builder@example.com", "-C", str(repo), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def make_repo(self, name: str = "work", pin_file: bool = False) -> Path:
        repo = self.tmp / name
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / ".github" / "workflows" / "ci.yml").write_text(
            "name: ci\njobs:\n  core:\n    uses: si4ai/.github/.github/workflows/ci-core.yml@" + OLD + "\n"
            "  pin:\n    steps:\n      - uses: actions/checkout@v4\n        with:\n"
            "          repository: si4ai/.github\n          ref: " + OLD + "\n",
            encoding="utf-8")
        (repo / ".github" / "workflows" / "pr_text.yml").write_text(
            "jobs:\n  t:\n    uses: 'si4ai/.github/.github/workflows/pr_text.yml@" + OLD + "' # pin\n",
            encoding="utf-8")
        if pin_file:
            (repo / ".github" / "si4ai-pin").write_text(OLD + "\n", encoding="utf-8")
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", "-m", "init")
        return repo


def wf(id_: int, name: str, status: str, conclusion, attempt: int = 1) -> dict:
    return {"id": id_, "workflow_id": name, "name": name, "status": status, "conclusion": conclusion,
            "run_attempt": attempt, "html_url": f"https://github.com/si4ai/demo/actions/runs/{id_}"}


class TestHelp(HelperCase):
    def test_help_states_intent_usage_flags_examples(self) -> None:
        for args, words in (
            (("ci", "wait", "--help"), ("intent:", "when to use:", "--interval", "--timeout", "--no-triage",
                                        "--format md|json", "si4ai ci wait 42", "exit codes:")),
            (("pr", "status", "--help"), ("intent:", "when to use:", "--repo", "--format md|json",
                                          "si4ai pr status 42", "exit codes:")),
            (("ci", "bump-pin", "--help"), ("intent:", "when to use:", "--dry-run", "--open-pr", "--repos",
                                            "--repo-dir", "--branch", "--base", "si4ai ci bump-pin",
                                            "exit codes:")),
        ):
            with self.subTest(args=args):
                p = self.cli(*args)
                self.assertEqual(p.returncode, 0, p.stderr)
                for w in words:
                    self.assertIn(w, p.stdout)
                self.assertGreaterEqual(p.stdout.count("si4ai "), 3)

    def test_top_level_help_reminds_agents_of_helpers(self) -> None:
        p = self.cli("--help")
        for w in ("si4ai ci wait", "si4ai pr status", "si4ai ci bump-pin"):
            self.assertIn(w, p.stdout)

    def test_unknown_flag_suggests_help(self) -> None:
        p = self.cli("ci", "wait", "42", "--timout", "5")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--help", p.stderr)


SHA = "a" * 40


class TestWait(HelperCase):
    def test_pr_passes_after_polling_md(self) -> None:
        pending = [wf(10, "ci", "in_progress", None)]
        done = [wf(10, "ci", "completed", "success"), wf(11, "pr_text", "completed", "skipped")]
        self.write_state({"prs": {"42": {"head": {"sha": SHA}, "html_url": "https://github.com/si4ai/demo/pull/42"}},
                          "runs_for": {SHA: [pending, done]}})
        p = self.cli("ci", "wait", "42", "--interval", "0.01", "--timeout", "5")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("PASSED", p.stdout)
        self.assertIn("1 passed, 0 failed, 1 skipped", p.stdout)
        self.assertIn("polls: 2", p.stdout)
        self.assertLessEqual(len(p.stdout.strip().splitlines()), 10)

    def test_pr_url_json(self) -> None:
        done = [wf(10, "ci", "completed", "success")]
        self.write_state({"prs": {"42": {"head": {"sha": SHA}, "html_url": "u"}}, "runs_for": {SHA: [done]}})
        p = self.cli("ci", "wait", "https://github.com/si4ai/demo/pull/42", "--format", "json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual((data["kind"], data["target"], data["result"]), ("pr", "42", "passed"))

    def test_only_skipped_runs_means_ci_not_started(self) -> None:
        skipped = [wf(9, "release_queue", "completed", "skipped")]
        done = skipped + [wf(10, "ci", "completed", "success")]
        self.write_state({"prs": {"42": {"head": {"sha": SHA}, "html_url": "u"}},
                          "runs_for": {SHA: [skipped, done]}})
        p = self.cli("ci", "wait", "42", "--interval", "0.01", "--timeout", "5")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("polls: 2", p.stdout)

    def test_superseded_failed_run_is_ignored(self) -> None:
        runs = [wf(10, "pr_text", "completed", "failure"), wf(12, "pr_text", "completed", "success")]
        self.write_state({"prs": {"42": {"head": {"sha": SHA}, "html_url": "u"}}, "runs_for": {SHA: [runs]}})
        p = self.cli("ci", "wait", "--pr", "42")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_run_failure_appends_triage_excerpt(self) -> None:
        rid = "53057876421"
        job = {"id": 5, "name": "pytest", "status": "completed", "conclusion": "failure",
               "html_url": "https://github.com/si4ai/demo/actions/runs/1/job/5",
               "steps": [{"name": "Run tests", "status": "completed", "conclusion": "failure", "number": 1}]}
        run = dict(wf(int(rid), "ci", "completed", "failure"), head_sha=SHA, run_attempt=1)
        self.write_state({"runs": {rid: run}, "jobs": {rid: [[job]]},
                          "logs": {"5": "2026-12-31T00:00:00.000Z Traceback (most recent call last)\n"
                                        "2026-12-31T00:00:01.000Z AssertionError: boom\n"
                                        "2026-12-31T00:00:02.000Z ##[error]Process completed with exit code 1.\n"}})
        p = self.cli("ci", "wait", rid)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("FAILED", p.stdout)
        self.assertIn("failed: pytest", p.stdout)
        self.assertIn("AssertionError: boom", p.stdout)
        self.assertNotIn("triage unavailable", p.stdout)
        j = self.cli("ci", "wait", rid, "--json")
        self.assertIn("triage", json.loads(j.stdout))

    def test_run_failure_no_triage_json(self) -> None:
        rid = "53057876421"
        job = {"id": 5, "name": "pytest", "status": "completed", "conclusion": "failure", "html_url": "u"}
        self.write_state({"runs": {rid: dict(wf(int(rid), "ci", "completed", "failure"), head_sha=SHA)},
                          "jobs": {rid: [[job]]}})
        p = self.cli("ci", "wait", "--run", rid, "--no-triage", "--json")
        self.assertEqual(p.returncode, 1)
        data = json.loads(p.stdout)
        self.assertEqual(data["result"], "failed")
        self.assertNotIn("triage", data)

    def test_timeout_is_actionable(self) -> None:
        self.write_state({"prs": {"42": {"head": {"sha": SHA}, "html_url": "u"}},
                          "runs_for": {SHA: [[wf(10, "ci", "queued", None)]]}})
        p = self.cli("ci", "wait", "42", "--interval", "0.01", "--timeout", "0.05")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("TIMEOUT", p.stdout)
        self.assertIn("si4ai ci wait --pr 42 --repo si4ai/demo --timeout", p.stdout)

    def test_errors_are_actionable(self) -> None:
        self.write_state({"prs": {}})
        cases = [
            (("ci", "wait", "abc"), "Try:"),
            (("ci", "wait", "999"), "neither a pull request nor a workflow run"),
            (("ci", "wait", "https://github.com/si4ai/demo/pull/42", "--run"), "PR URL"),
            (("ci", "wait", "--run"), "--run needs a run id"),
            (("ci", "wait", "42", "--repo", "bad"), "OWNER/REPO"),
            (("ci", "wait", "42", "--interval", "-1"), "zero or positive"),
        ]
        for args, want in cases:
            with self.subTest(args=args):
                p = self.cli(*args)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(want, p.stderr)

    def test_missing_auth_is_actionable(self) -> None:
        self.write_state({"mode": "auth"})
        p = self.cli("ci", "wait", "42")
        self.assertEqual(p.returncode, 2)
        self.assertIn("GH_TOKEN", p.stderr)

    def test_missing_gh_is_actionable(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        p = self.cli("ci", "wait", "42", PATH=str(empty))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("gh", p.stderr)


def pr_view(**kw) -> dict:
    base = {"number": 42, "title": "Add thing", "url": "https://github.com/si4ai/demo/pull/42",
            "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "feat/x",
            "headRefOid": SHA, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": ""}
    base.update(kw)
    return base


def chk(name, bucket):
    return {"name": name, "bucket": bucket, "state": bucket.upper(), "link": "u"}


class TestStatus(HelperCase):
    def test_clean_md_and_json(self) -> None:
        self.write_state({"pr": pr_view(), "checks": [chk("ci_gate", "pass"), chk("skip", "skipping")],
                          "required": [chk("ci_gate", "pass")]})
        p = self.cli("pr", "status", "42")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("PR #42: Add thing", p.stdout)
        self.assertIn("MERGEABLE / CLEAN", p.stdout)
        self.assertIn("main <- feat/x", p.stdout)
        self.assertIn("required: 1", p.stdout)
        self.assertIn("ready to merge or queue", p.stdout)
        self.assertLessEqual(len(p.stdout.strip().splitlines()), 11)
        j = self.cli("pr", "status", "42", "--json")
        data = json.loads(j.stdout)
        self.assertEqual(data["merge_state"], "CLEAN")
        self.assertEqual(data["checks"]["passed"], 1)

    def test_dirty_pr_suggests_conflict_fix(self) -> None:
        self.write_state({"pr": pr_view(mergeable="CONFLICTING", mergeStateStatus="DIRTY"), "checks": []})
        p = self.cli("pr", "status", "42")
        self.assertIn("DIRTY", p.stdout)
        self.assertIn("resolve merge conflicts", p.stdout)

    def test_blocked_failing_suggests_triage(self) -> None:
        self.write_state({"pr": pr_view(mergeStateStatus="BLOCKED"),
                          "checks": [chk("pytest", "fail"), chk("lint", "pending")],
                          "required": [chk("pytest", "fail")]})
        p = self.cli("pr", "status", "https://github.com/si4ai/demo/pull/42", "--format", "json")
        data = json.loads(p.stdout)
        self.assertEqual(data["failing"], ["pytest"])
        self.assertEqual(data["pending"], ["lint"])
        self.assertIn("si4ai ci triage --pr 42", data["next"])
        self.assertEqual(data["required_not_passing"], ["pytest"])

    def test_behind_and_pending(self) -> None:
        self.write_state({"pr": pr_view(mergeStateStatus="BEHIND"), "checks": [chk("a", "pass")]})
        self.assertIn("update the branch", self.cli("pr", "status", "42").stdout)
        self.write_state({"pr": pr_view(), "checks": [chk("a", "pending")]})
        self.assertIn("si4ai ci wait 42", self.cli("pr", "status", "42").stdout)

    def test_infers_current_branch_pr(self) -> None:
        repo = self.make_repo()
        self.git(repo, "checkout", "-q", "-b", "feat/x")
        self.write_state({"branch_prs": [{"number": 42}], "pr": pr_view(), "checks": []})
        p = self.cli("pr", "status", cwd=repo)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("PR #42", p.stdout)

    def test_errors(self) -> None:
        self.write_state({"pr": None})
        p = self.cli("pr", "status", "999")
        self.assertEqual(p.returncode, 2)
        self.assertIn("not found", p.stderr)
        p = self.cli("pr", "status", "nope")
        self.assertEqual(p.returncode, 2)
        self.assertIn("si4ai pr status 42", p.stderr)
        p = self.cli("pr", "status", "https://github.com/si4ai/demo/actions/runs/123")
        self.assertIn("si4ai ci wait --run 123", p.stderr)
        self.write_state({"mode": "auth"})
        p = self.cli("pr", "status", "42", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertIn("GH_TOKEN", p.stderr)
        self.assertFalse(json.loads(p.stdout)["ok"])


class TestBumpPin(HelperCase):
    def test_dry_run_previews_without_writing(self) -> None:
        repo = self.make_repo(pin_file=True)
        p = self.cli("ci", "bump-pin", NEW, "--repo-dir", str(repo), "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("dry-run, 4 replacement(s)", p.stdout)
        self.assertIn(OLD, (repo / ".github" / "workflows" / "ci.yml").read_text())

    def test_short_sha_resolves_and_edits_in_place(self) -> None:
        repo = self.make_repo(pin_file=True)
        p = self.cli("ci", "bump-pin", "2222222", "--repo-dir", str(repo), "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["sha"], NEW)
        self.assertEqual(data["resolved_from"], "2222222")
        self.assertEqual(data["results"][0]["count"], 4)
        for f in ("ci.yml", "pr_text.yml"):
            text = (repo / ".github" / "workflows" / f).read_text()
            self.assertNotIn(OLD, text)
            self.assertIn(NEW, text)
        self.assertIn("# pin", (repo / ".github" / "workflows" / "pr_text.yml").read_text())
        self.assertEqual((repo / ".github" / "si4ai-pin").read_text().strip(), NEW)
        self.assertEqual(self.git(repo, "branch", "--show-current"), "main")

    def test_branch_created_without_commit(self) -> None:
        repo = self.make_repo()
        p = self.cli("ci", "bump-pin", NEW, "--repo-dir", str(repo), "--branch", "chore/pin")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.git(repo, "branch", "--show-current"), "chore/pin")
        self.assertTrue(self.git(repo, "status", "--porcelain"))

    def test_dirty_tree_refused(self) -> None:
        repo = self.make_repo()
        (repo / "x.txt").write_text("x")
        p = self.cli("ci", "bump-pin", NEW, "--repo-dir", str(repo))
        self.assertEqual(p.returncode, 2)
        self.assertIn("--dry-run", p.stderr)

    def test_bad_sha_errors(self) -> None:
        repo = self.make_repo()
        for sha, want in ((None, "missing <sha>"), ("main", "not a commit SHA"), ("3333333", "could not be resolved"),
                          ("3" * 40, "not a commit in si4ai/.github")):
            args = ["ci", "bump-pin"] + ([sha] if sha else []) + ["--repo-dir", str(repo), "--dry-run"]
            with self.subTest(sha=sha):
                p = self.cli(*args)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(want, p.stderr)

    def test_repos_requires_publish_or_preview(self) -> None:
        p = self.cli("ci", "bump-pin", NEW, "--repos", "si4ai/demo")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--open-pr", p.stderr)
        p = self.cli("ci", "bump-pin", NEW, "--dry-run", "--open-pr")
        self.assertIn("use one", p.stderr)

    def test_open_pr_from_cloned_repo_runs_checks(self) -> None:
        src = self.tmp / "source"
        shutil.copytree(ROOT / "tests" / "fixtures" / "gh_helper_caller", src)
        self.git(src, "init", "-q", "-b", "main")
        self.git(src, "add", ".")
        self.git(src, "commit", "-q", "-m", "init")
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(remote)], check=True)
        self.write_state({"clone_from": {"si4ai/demo": str(remote)}})
        p = self.cli("ci", "bump-pin", NEW, "--repos", "si4ai/demo", "--open-pr", "--json",
                     SI4AI_GH_APP_ROLE="builder")
        data = json.loads(p.stdout) if p.stdout.startswith("{") else {}
        self.assertIn(p.returncode, (0, 1), p.stderr)
        res = data["results"][0]
        self.assertGreater(res["count"], 3)
        self.assertEqual([c["check"] for c in res["checks"]], ["check_drift", "check_pins", "check_hygiene"])
        if p.returncode == 0:
            self.assertEqual(res["status"], "pr-opened")
            self.assertTrue(res["pr_url"])
            log = self.git(remote, "log", "--format=%s%n%b", "chore/bump-si4ai-pin-" + NEW[:7])
            self.assertIn("Role: builder", log)
        else:
            self.assertEqual(res["status"], "check-failed")
            branches = self.git(remote, "branch", "--list", "chore/*")
            self.assertEqual(branches, "")


    def test_open_pr_stops_when_a_check_fails(self) -> None:
        src = self.make_repo("source")
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(remote)], check=True)
        self.write_state({"clone_from": {"si4ai/demo": str(remote)}})
        p = self.cli("ci", "bump-pin", NEW, "--repos", "si4ai/demo", "--open-pr")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("check-failed", p.stdout)
        self.assertIn("nothing was pushed", p.stdout)
        self.assertEqual(self.git(remote, "branch", "--list", "chore/*"), "")


if __name__ == "__main__":
    unittest.main()

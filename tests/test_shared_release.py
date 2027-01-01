"""Shared pypi release pieces: release_build.yml, actions/publish-pypi and the release.yml template.

Checks the pins, that publishing stays out of the reusable workflow (pypi
matches the OIDC job_workflow_ref, which names a reusable workflow), and
runs the shipped tag-on-main shell text against real git repos.

Standard library only: the windows fixtures job has no pyyaml, so the
workflow text is read line by line instead of parsed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import release_ci_passed  # noqa: E402
BUILD = ROOT / ".github" / "workflows" / "release_build.yml"
ACTION = ROOT / "actions" / "publish-pypi" / "action.yml"
CONTAINER = ROOT / "actions" / "publish-pypi" / "container" / "action.yml"
LOCAL_CONTAINER = "./.github/.tmp/.generated-actions/si4ai-publish-pypi"
TEMPLATE = ROOT / "workflow-templates" / "release.yml"
PROPS = ROOT / "workflow-templates" / "release.properties.json"

PYPI_SHA = "7245906fb61fa33a13554f9d5fb856fe61758086"
PYPI_DIGEST = "sha256:411241df99067c98b6d08fd8e26d14e86740a22460599c2af571e6dc26e27ffc"
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "release",
    "GIT_AUTHOR_EMAIL": "release@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "release",
    "GIT_COMMITTER_EMAIL": "release@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_range_scan_action import find_bash  # noqa: E402

BASH = find_bash()


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def uses_in(src: str) -> list[str]:
    return [m.group(1).split(" #")[0].strip() for m in re.finditer(r"^\s*(?:- )?uses:\s*(\S+)", src, re.M)]


def block(src: str, key: str, indent: int) -> str:
    """lines under `key:` at the given indent, up to the next line at that indent or less."""
    lines = src.splitlines()
    head = " " * indent + key + ":"
    start = next(i for i, ln in enumerate(lines) if ln.rstrip() == head or ln.startswith(head + " "))
    out = []
    for ln in lines[start + 1:]:
        if ln.strip() and (len(ln) - len(ln.lstrip())) <= indent:
            break
        out.append(ln)
    return "\n".join(out)


def step_run(src: str, name: str) -> str:
    """The dedented `run: |` text of the step named `name`."""
    lines = src.splitlines()
    i = next(i for i, ln in enumerate(lines) if ln.strip() == f"- name: {name}")
    j = next(j for j in range(i + 1, len(lines)) if lines[j].strip() == "run: |")
    pad = len(lines[j]) - len(lines[j].lstrip()) + 2
    body = []
    for ln in lines[j + 1:]:
        if ln.strip() and (len(ln) - len(ln.lstrip())) < pad:
            break
        body.append(ln[pad:] if ln.strip() else "")
    return "\n".join(body) + "\n"


def keys_at(src: str, indent: int) -> list[str]:
    return [m.group(1) for ln in src.splitlines() if (m := re.match(r"^" + " " * indent + r"([A-Za-z_][\w-]*):", ln))]


class PinChecks(unittest.TestCase):
    def test_every_remote_action_is_pinned_to_a_sha(self) -> None:
        for path in (BUILD, ACTION):
            found = uses_in(text(path))
            self.assertTrue(found, path.name)
            for uses in found:
                if uses.startswith("./"):
                    continue
                self.assertRegex(uses, PINNED, f"{path.name}: {uses}")

    def test_publish_action_pins_match_the_repos(self) -> None:
        src = text(ACTION)
        container = text(CONTAINER)
        self.assertIn(PYPI_SHA, container)
        self.assertIn(f'ACTION_SHA: "{PYPI_SHA}"', src)
        self.assertIn(f'WANT_DIGEST: "{PYPI_DIGEST}"', src)
        self.assertIn("  using: docker", container)
        images = [ln.split(":", 1)[1].strip() for ln in container.splitlines() if ln.startswith("  image:")]
        self.assertEqual(images, [f"docker://ghcr.io/pypa/gh-action-pypi-publish@{PYPI_DIGEST}"])


class PublishStaysInTheCaller(unittest.TestCase):
    def test_build_workflow_never_publishes_or_asks_for_oidc(self) -> None:
        src = text(BUILD)
        self.assertNotIn("id-token", src)
        self.assertNotIn("environment:", src)
        for uses in uses_in(src):
            self.assertNotIn("gh-action-pypi-publish", uses)
        self.assertEqual(keys_at(block(src, "on", 0), 2), ["workflow_call"])

    def test_publish_action_is_composite(self) -> None:
        src = text(ACTION)
        self.assertIn("  using: composite", src)
        uses = uses_in(src)
        self.assertEqual(uses[0].split("@")[0], "actions/download-artifact")
        self.assertIn("- name: publish image digest matches pin", src)
        self.assertEqual(uses[-1], LOCAL_CONTAINER)
        self.assertEqual(uses.count(LOCAL_CONTAINER), 1)

    def test_template_publishes_from_its_own_job(self) -> None:
        src = text(TEMPLATE)
        jobs = block(src, "jobs", 0)
        publish = block(jobs, "publish_pypi", 2)
        self.assertNotRegex(publish, r"^    uses:", "publish_pypi must not call a reusable workflow")
        self.assertIn("      name: pypi", publish)
        self.assertIn("      id-token: write", publish)
        self.assertIn("needs: [build, pass_gate]", publish)
        self.assertEqual(len(uses_in(publish)), 1)
        self.assertTrue(uses_in(publish)[0].startswith("si4ai/.github/actions/publish-pypi@"))
        self.assertIn("uses: si4ai/.github/.github/workflows/release_build.yml@", block(jobs, "build", 2))
        self.assertIn("uses: si4ai/.github/.github/workflows/release_pass_gate.yml@", block(jobs, "pass_gate", 2))
        self.assertIn("\npermissions: {}\n", src)
        json.loads(text(PROPS))

    def test_template_inputs_exist_in_release_build(self) -> None:
        declared = set(keys_at(block(block(block(text(BUILD), "on", 0), "workflow_call", 2), "inputs", 4), 6))
        self.assertIn("dist_name", declared)
        given = keys_at(block(block(block(text(TEMPLATE), "jobs", 0), "build", 2), "with", 4), 6)
        self.assertTrue(given)
        for key in given:
            self.assertIn(key, declared)


@unittest.skipUnless(BASH, "bash needed")
class PinnedPublishContainer(unittest.TestCase):
    """nested pypa action derives its image from the outer action's repository.
    The shared composite must install its own docker action, pinned by digest."""

    def run_prepare(self, workspace: Path, os_name: str = "Linux") -> subprocess.CompletedProcess:
        script = step_run(text(ACTION), "prepare pinned publish container action")
        env = dict(os.environ, ACTION_PATH=str(ACTION.parent), GITHUB_WORKSPACE=str(workspace), RUNNER_OS=os_name)
        return subprocess.run([BASH, "-c", script], cwd=workspace, env=env, capture_output=True, text=True)

    def test_prepared_action_uses_pinned_pypa_image(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            workspace = Path(d)
            r = self.run_prepare(workspace)
            self.assertEqual(r.returncode, 0, r.stderr)
            prepared = text(workspace / LOCAL_CONTAINER / "action.yml")
            self.assertEqual(prepared, text(CONTAINER))
            self.assertEqual(
                [ln for ln in prepared.splitlines() if ln.startswith("  image:")],
                [f"  image: docker://ghcr.io/pypa/gh-action-pypi-publish@{PYPI_DIGEST}"],
            )

    def test_non_linux_runner_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            workspace = Path(d)
            r = self.run_prepare(workspace, "Windows")
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((workspace / LOCAL_CONTAINER).exists())

    def test_trusted_publishing_and_attestations_are_enabled(self) -> None:
        expected = {
            "user": "__token__",
            "password": "",
            "repository-url": "https://upload.pypi.org/legacy/",
            "packages-dir": "dist",
            "verify-metadata": "true",
            "skip-existing": "false",
            "verbose": "true",
            "print-hash": "true",
            "attestations": "true",
        }
        src = text(ACTION)
        last = src[src.rindex(f"    - uses: {LOCAL_CONTAINER}"):]
        given = {}
        for ln in last.splitlines()[2:]:
            key, value = ln.strip().split(":", 1)
            given[key] = value.strip().strip("'")
        self.assertEqual(given, expected)
        declared = block(text(CONTAINER), "inputs", 0)
        self.assertEqual(keys_at(declared, 2), list(expected))
        for key, value in expected.items():
            defaults = [ln.strip().split(":", 1)[1].strip().strip("'")
                        for ln in block(declared, key, 2).splitlines()
                        if ln.strip().startswith("default:")]
            self.assertEqual(defaults, [value], key)


class PublishContainerReferences(unittest.TestCase):
    def test_no_composite_nests_the_context_dependent_pypa_action(self) -> None:
        for base in (ROOT / "actions", ROOT / ".github" / "actions"):
            for path in sorted(base.rglob("action.y*ml")):
                for uses in uses_in(text(path)):
                    self.assertFalse(
                        uses.lower().startswith("pypa/gh-action-pypi-publish"),
                        f"{path.relative_to(ROOT)}: {uses} derives its image from the outer action",
                    )

    def test_publish_maps_the_running_action_path_after_digest_check(self) -> None:
        src = text(ACTION)
        self.assertIn("ACTION_PATH: ${{ github.action_path }}", src)
        self.assertLess(src.index("- name: publish image digest matches pin"),
                        src.index("- name: prepare pinned publish container action"))


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, **_GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


@unittest.skipUnless(shutil.which("git") and BASH, "git and bash needed")
class TagOnMain(unittest.TestCase):
    """The shipped 'tagged commit is on main' script, run with bash."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.script = step_run(text(BUILD), "tagged commit is on main")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote.git"
        self.work = root / "work"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(root, "clone", "-q", str(self.remote), str(self.work))
        (self.work / "f").write_text("1\n")
        git(self.work, "add", "f")
        git(self.work, "commit", "-q", "-m", "one")
        git(self.work, "push", "-q", "origin", "main")
        self.on_main = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "-b", "release/1.2.0")
        (self.work / "f").write_text("2\n")
        git(self.work, "commit", "-q", "-am", "two")
        git(self.work, "push", "-q", "origin", "release/1.2.0")
        self.on_release = git(self.work, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_script(self, sha: str, ref_name: str, allow_pre: bool) -> int:
        env = dict(os.environ, **_GIT_ENV, TAG_SHA=sha, REF_NAME=ref_name, ALLOW_PRE="true" if allow_pre else "false")
        return subprocess.run([BASH, "-c", self.script], cwd=self.work, env=env, capture_output=True, text=True).returncode

    def test_final_tag_on_main_passes(self) -> None:
        self.assertEqual(self.run_script(self.on_main, "v1.1.0", False), 0)
        self.assertEqual(self.run_script(self.on_main, "v1.1.0", True), 0)

    def test_tag_off_main_fails(self) -> None:
        self.assertNotEqual(self.run_script(self.on_release, "v1.2.0", False), 0)
        self.assertNotEqual(self.run_script(self.on_release, "v1.2.0", True), 0)

    def test_prerelease_only_when_allowed_and_on_its_release_branch(self) -> None:
        self.assertEqual(self.run_script(self.on_release, "v1.2.0rc1", True), 0)
        self.assertNotEqual(self.run_script(self.on_release, "v1.2.0rc1", False), 0)
        self.assertNotEqual(self.run_script(self.on_release, "v1.3.0rc1", True), 0)

    def test_unknown_tag_shape_fails_when_prereleases_allowed(self) -> None:
        self.assertNotEqual(self.run_script(self.on_main, "vnext", True), 0)


@unittest.skipUnless(BASH, "bash needed")
class VersionMatch(unittest.TestCase):
    def test_unknown_version_check_is_refused(self) -> None:
        script = step_run(text(BUILD), "tag matches the built version")
        env = dict(os.environ, REF_NAME="v1.0.0", DIST_NAME="x", VERSION_CHECK="other")
        r = subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


class NoTestRerunByDefault(unittest.TestCase):
    """pypi tag publish proves ci_gate already passed on this tree and reruns no tests."""

    def test_build_proves_ci_gate_passed_by_default(self) -> None:
        src = text(BUILD)
        inputs = block(block(block(src, "on", 0), "workflow_call", 2), "inputs", 4)
        ci_check = block(inputs, "ci_check", 6)
        self.assertIn("default: passed", ci_check)
        self.assertIn("python3 .si4ai-release-tools/tools/release_ci_passed.py", src)
        self.assertIn("      - name: ci_gate already passed on this tree", src)

    def test_tests_step_runs_only_when_rerun_is_asked(self) -> None:
        src = text(BUILD)
        i = src.index("      - name: Tests\n")
        step = src[i:src.index("\n      - ", i + 1)]
        self.assertIn("inputs.ci_check == 'rerun'", step)

    def test_lookup_can_read_checks_and_runs(self) -> None:
        src = text(BUILD)
        job = block(block(src, "jobs", 0), "build", 2)
        self.assertIn("      actions: read", job)
        self.assertIn("      checks: read", job)

    def test_template_does_not_rerun_ci_at_the_tag(self) -> None:
        jobs = block(text(TEMPLATE), "jobs", 0)
        self.assertNotIn("ci", keys_at(jobs, 2))
        self.assertNotIn("./.github/workflows/ci.yml", text(TEMPLATE))
        build = block(jobs, "build", 2)
        self.assertNotIn("needs:", build)
        self.assertIn("      actions: read", build)
        self.assertIn("      checks: read", build)
        self.assertNotIn("test_command", build)


REPO = "si4ai/example"
TREE = "a" * 40
OTHER_TREE = "b" * 40
HEAD = "1" * 40
SAME = "2" * 40


def check(cid: int, run_id: int, conclusion: str, done: str, name: str = "ci_gate") -> dict:
    return {
        "id": cid, "name": name, "status": "completed", "conclusion": conclusion, "completed_at": done,
        "app": {"slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}",
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}",
    }


def wf_run(event: str, path: str = ".github/workflows/ci.yml", head_repo: str = REPO) -> dict:
    return {"event": event, "path": path, "repository": {"full_name": REPO},
            "head_repository": {"full_name": head_repo}}


class FakeApi:
    def __init__(self, checks: dict, runs: dict, trees: dict, recent: list | None = None, pulls: list | None = None):
        self.checks, self.runs, self.trees = checks, runs, trees
        self.recent, self.pulls = recent or [], pulls or []

    def __call__(self, path: str) -> object:
        p = path.split("?")[0]
        if p == f"/repos/{REPO}/actions/runs":
            return {"workflow_runs": self.recent}
        if "/actions/workflows/" in p and p.endswith("/runs"):
            return {"workflow_runs": self.recent}
        if p.startswith(f"/repos/{REPO}/actions/runs/"):
            return self.runs[p.rsplit("/", 1)[1]]
        if p.endswith("/check-runs"):
            rows = self.checks.get(p.split("/")[-2], [])
            return {"check_runs": rows, "total_count": len(rows)}
        if p.endswith("/pulls"):
            return self.pulls
        if "/commits/" in p:
            sha = p.rsplit("/", 1)[1]
            return {"commit": {"tree": {"sha": self.trees.get(sha, OTHER_TREE)}}}
        raise AssertionError(path)


class CiGateAlreadyPassed(unittest.TestCase):
    def judge(self, api: FakeApi, shas: list[str], run_id: str = "999") -> tuple[bool, str]:
        return release_ci_passed.judge(api, REPO, shas, TREE, run_id)

    def test_merge_queue_pass_on_same_tree_proves_it(self) -> None:
        api = FakeApi({SAME: [check(1, 10, "success", "2026-12-27T02:00:00Z")]},
                      {"10": wf_run("merge_group")}, {HEAD: TREE, SAME: TREE})
        ok, why = self.judge(api, [HEAD, SAME])
        self.assertTrue(ok, why)

    def test_called_ci_gate_name_counts(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z", "ci / ci_gate")]},
                      {"10": wf_run("push")}, {HEAD: TREE})
        self.assertTrue(self.judge(api, [HEAD])[0])

    def test_no_earlier_pass_fails(self) -> None:
        api = FakeApi({}, {}, {HEAD: TREE})
        ok, why = self.judge(api, [HEAD])
        self.assertFalse(ok)
        self.assertIn("no earlier conclusive ci_gate", why)

    def test_newer_failure_overrides_older_pass(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z"),
                              check(2, 11, "failure", "2026-12-27T03:00:00Z")]},
                      {"10": wf_run("push"), "11": wf_run("push")}, {HEAD: TREE})
        ok, why = self.judge(api, [HEAD])
        self.assertFalse(ok)
        self.assertIn("failure", why)

    def test_pull_request_run_is_not_proof(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z")]},
                      {"10": wf_run("pull_request")}, {HEAD: TREE})
        self.assertFalse(self.judge(api, [HEAD])[0])

    def test_fork_run_is_not_proof(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z")]},
                      {"10": wf_run("push", head_repo="fork/example")}, {HEAD: TREE})
        self.assertFalse(self.judge(api, [HEAD])[0])

    def test_this_release_run_is_not_proof(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z")]},
                      {"10": wf_run("push", ".github/workflows/release.yml")}, {HEAD: TREE})
        self.assertFalse(self.judge(api, [HEAD], run_id="10")[0])

    def test_other_tree_is_not_proof(self) -> None:
        api = FakeApi({SAME: [check(1, 10, "success", "2026-12-27T02:00:00Z")]},
                      {"10": wf_run("push")}, {HEAD: TREE, SAME: OTHER_TREE})
        self.assertFalse(self.judge(api, [HEAD, SAME])[0])

    def test_cancelled_newer_run_does_not_hide_pass(self) -> None:
        api = FakeApi({HEAD: [check(1, 10, "success", "2026-12-27T02:00:00Z"),
                              check(2, 11, "cancelled", "2026-12-27T03:00:00Z")]},
                      {"10": wf_run("push"), "11": wf_run("push")}, {HEAD: TREE})
        self.assertTrue(self.judge(api, [HEAD])[0])

    def test_candidates_include_recent_runs_and_pull_request_heads_on_this_tree(self) -> None:
        recent = [{"repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                   "event": "merge_group", "head_commit": {"tree_id": TREE}, "head_sha": SAME}]
        pulls = [{"head": {"sha": "3" * 40, "repo": {"full_name": REPO}}}]
        api = FakeApi({}, {}, {HEAD: TREE, SAME: TREE, "3" * 40: TREE}, recent, pulls)
        with tempfile.TemporaryDirectory() as d:
            got = release_ci_passed.candidates(api, REPO, HEAD, TREE, Path(d))
        self.assertEqual(got[0], HEAD)
        self.assertIn(SAME, got)
        self.assertIn("3" * 40, got)

    def test_missing_inputs_exit_2(self) -> None:
        self.assertEqual(release_ci_passed.main([], env={}), 2)


if __name__ == "__main__":
    unittest.main()

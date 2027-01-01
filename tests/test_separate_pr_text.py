"""separate PR text checks, located hygiene reports, and technical vocabulary."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene as ch
import check_pack as cp
import check_pr_text as pt
import ci_triage
import common_allow

PLANTED_FIXTURE = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"
EMAIL = "private.person" + "@" + "mail.testcorp.net"
NAME = "".join(["Z", "or", "vath"])


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def pr_types(rel: str) -> list[str]:
    triggers = read(rel).split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    m = re.search(r"^  pull_request:\n((?:    .*\n)*)", triggers, re.M)
    if not m:
        raise AssertionError(f"{rel} has no pull_request trigger")
    types = re.search(r"^    types: (\[.*\])$", m.group(1), re.M)
    if not types:
        raise AssertionError(f"{rel} has no pull_request types")
    return [t.strip() for t in types.group(1)[1:-1].split(",")]


def job(rel: str, name: str) -> str:
    jobs = read(rel).split("\njobs:\n", 1)[1]
    m = re.search(r"^  " + re.escape(name) + r":\n((?:(?:    .*| *)\n)*)", jobs, re.M)
    if not m:
        return ""
    return m.group(0)


class SeparateWorkflows(unittest.TestCase):
    pairs = (
        ("workflow-templates/ci.yml", "workflow-templates/pr_text.yml"),
        (".github/workflows/ci.yml", ".github/workflows/pr_text_pr.yml"),
    )

    def test_code_ci_does_not_run_on_pr_edits(self):
        for ci, _ in self.pairs:
            with self.subTest(ci=ci):
                types = pr_types(ci)
                self.assertNotIn("edited", types)
                self.assertTrue({"opened", "synchronize", "reopened"} <= set(types))

    def test_separate_text_check_covers_edits_and_code_changes(self):
        for _, text in self.pairs:
            with self.subTest(text=text):
                self.assertTrue(
                    {"opened", "synchronize", "reopened", "edited"} <= set(pr_types(text))
                )
                body = job(text, "pr_text")
                self.assertIn(".github/workflows/pr_text.yml", body)
                self.assertIn("hygiene_mode:", body)
                self.assertNotIn("needs:", body)
                self.assertNotIn("pull_request_target", read(text))
                group = re.search(r"^  group: (.*)$", read(text), re.M).group(1)
                self.assertTrue(group.startswith("pr-text-"))

    def test_each_owner_checks_pr_text_once(self):
        for ci, _ in self.pairs:
            with self.subTest(ci=ci):
                self.assertEqual(job(ci, "pr_text"), "")
                if ci == "workflow-templates/ci.yml":
                    self.assertIn("ci-core.yml@<PINNED_SHA>", job(ci, "core"))
                    core_path = ".github/workflows/ci-core.yml"
                    self.assertNotIn("check_pr_text.py", job(core_path, "hygiene"))
                    self.assertIn("plan --separate-pr-text", job(core_path, "select"))
                else:
                    self.assertIn("scan_pr_text: false", job(ci, "hygiene"))
                    self.assertIn("gate_plan.py plan --separate-pr-text", job(ci, "select"))
                gate = job(ci, "ci_gate")
                self.assertIn("check_pr_text.py current --hygiene", gate)
                self.assertIn("github.event_name == 'merge_group'", gate)
                self.assertIn("pull-requests: read", gate)

    def test_legacy_callers_keep_existing_text_checks(self):
        self.assertRegex(
            read(".github/workflows/hygiene.yml"),
            r"scan_pr_text:\n(?:        .*\n)*?        default: true",
        )
        self.assertRegex(
            read(".github/workflows/pr_text.yml"),
            r"hygiene_mode:\n(?:        .*\n)*?        default: \"off\"",
        )


class HygieneLocations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "builder@example.com")
        self.git("config", "user.name", "builder")
        self.write("a.txt", "first\nsecond\nthird\nfourth\n")
        self.start = self.commit("base")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, stderr=subprocess.PIPE
        ).decode().strip()

    def write(self, name, text):
        (self.root / name).write_bytes(text.encode("utf-8"))

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ch.main(["--root", str(self.root), "--strict", *args])
        return code, out.getvalue() + err.getvalue()

    def findings(self, *args):
        code, output = self.cli(*args, "--json")
        return code, [(f["kind"], f["where"]) for f in json.loads(output)["findings"]]

    def test_history_reports_each_file_line_and_commit_without_secrets(self):
        self.write("a.txt", f"first\nsecond\nvalue {PLANTED_FIXTURE}\nfourth\ncontact {EMAIL}\n")
        self.write("with space.txt", f"clean\n++ added text\nalso {PLANTED_FIXTURE}\n")
        quoted = 'quote"name.txt'
        if os.name != "nt":
            self.write(quoted, f"clean\n{PLANTED_FIXTURE}\n")
        head = self.commit(f"add data\n\ncontact {EMAIL}")
        short = head[:12]

        staged_code, staged = self.findings("--staged")
        self.assertEqual(staged_code, 0, staged)

        code, output = self.cli("--base", self.start, "--head", head)
        self.assertEqual(code, 1)
        for location in (
            f"git commit {short}: a.txt:3",
            f"git commit {short}: a.txt:5",
            f"git commit {short}: with space.txt:3",
            f"git commit {short} message:3",
        ):
            self.assertIn(location, output)
        if os.name != "nt":
            self.assertIn(f"git commit {short}: {quoted}:2", output)
        _, json_output = self.cli("--base", self.start, "--head", head, "--json")
        for planted_value in (PLANTED_FIXTURE, EMAIL):
            self.assertNotIn(planted_value, output)
            self.assertNotIn(planted_value, json_output)

        # A later cleanup does not remove earlier commits from the history scan.
        self.write("a.txt", "clean\n")
        self.write("with space.txt", "clean\n")
        if os.name != "nt":
            self.write(quoted, "clean\n")
        cleaned = self.commit("clean up")
        code, later = self.findings("--base", self.start, "--head", cleaned)
        self.assertEqual(code, 1)
        self.assertIn(("credential shape (github-pat)", f"git commit {short}: a.txt:3"), later)

        triage = ci_triage.parse_hygiene(output.splitlines(), "hygiene")
        self.assertTrue(any(f"a.txt:3" in str(item.get("location", "")) for item in triage))

    def test_staged_tree_and_event_locations(self):
        mark = chr(0x2014)
        self.write("a.txt", f"first\nchanged {PLANTED_FIXTURE}\nthird\nfourth {mark}\n")
        self.git("add", "-A")
        code, output = self.cli("--staged")
        self.assertEqual(code, 1)
        self.assertIn("credential shape (github-pat) in a.txt:2", output)
        self.assertIn("typographic mark U+2014 in a.txt:4", output)
        self.assertNotIn(PLANTED_FIXTURE, output)

        event = self.base / "event.json"
        event.write_text(json.dumps({"pull_request": {
            "number": 7, "title": "clean title", "body": f"clean\ncontact {EMAIL}"
        }}), encoding="utf-8")
        code, found = self.findings("--tree", "--event", str(event))
        self.assertEqual(code, 1)
        self.assertIn(("credential shape (github-pat)", "a.txt:2"), found)
        self.assertIn(("email outside placeholder domains", "PR body:2"), found)

        code, output = self.cli("--tree", "--event", str(event))
        self.assertNotIn(PLANTED_FIXTURE, output)
        self.assertNotIn(EMAIL, output)

    def test_multiline_secret_and_sensitive_filename_are_not_lost(self):
        planted_value = "A1b2C3d4E5" * 3
        self.write("a.txt", "first\nsecond\nthird\nfourth\nTOKEN =\n" + planted_value + "\n")
        self.write(f"{EMAIL}.txt", f"{PLANTED_FIXTURE}\n")
        self.git("add", "-A")
        code, output = self.cli("--staged")
        self.assertEqual(code, 1)
        self.assertIn("credential shape (high-entropy-secret-assign) in a.txt:5", output)
        self.assertIn("<redacted path>:1", output)
        self.assertNotIn(EMAIL, output)
        self.assertNotIn(planted_value, output)
        self.assertNotIn(PLANTED_FIXTURE, output)

    def test_crlf_and_multiple_hunks_keep_git_line_numbers(self):
        self.write("a.txt", "".join(f"line {i}\n" for i in range(1, 11)))
        base = self.commit("prepare lines")
        lines = [f"line {i}\r\n" for i in range(1, 11)]
        lines[1] = f"changed {PLANTED_FIXTURE}\r\n"
        lines[8] = f"changed {EMAIL}\r\n"
        self.write("a.txt", "".join(lines))
        head = self.commit("change lines")
        code, found = self.findings("--base", base, "--head", head)
        self.assertEqual(code, 1)
        self.assertIn(("credential shape (github-pat)", f"git commit {head[:12]}: a.txt:2"), found)
        self.assertIn(("email outside placeholder domains", f"git commit {head[:12]}: a.txt:9"), found)

    def test_technical_vocabulary_keeps_sensitive_detection(self):
        words = (
            "Unmodelled", "Unmodeled", "Verifier", "Reaper", "Protocols", "Governor",
            "Validator", "Builder", "Auditor", "Gardener", "Release", "Typesetter",
            "Liaison", "Boxwatch", "Keyring", "Manifest", "Lineage", "Telemetry",
            "Webhook", "Daemon", "Artifact", "Classifier", "Shadow", "Rollout",
            "Preflight", "Hygiene", "Pytest", "Workflow", "Commit", "Merge", "Branch",
        )
        clean = "".join(f"this uses the {w} component\n" for w in words)
        self.write("a.txt", clean)
        head = self.commit("add technical terms")
        self.assertEqual(self.findings("--base", self.start, "--head", head), (0, []))
        with mock.patch.object(cp, "mill_root", lambda: self.root):
            for w in words:
                with self.subTest(word=w):
                    self.assertIn(w.casefold(), common_allow.TECHNICAL)
                    self.assertEqual(pt.scan([("PR #1 body", f"this uses the {w} component")]), [])

        (self.root / "ci").mkdir()
        (self.root / "ci" / "deny.txt").write_text("governor\n", encoding="utf-8")
        (self.root / "ci" / "hygiene.toml").write_text('deny_list = "ci/deny.txt"\n', encoding="utf-8")
        home = "/" + "home" + "/" + "privateuser" + "/file"
        self.write(
            "b.txt",
            f"this uses the {NAME} component\n"
            f"this uses the Verifier component {PLANTED_FIXTURE}\n"
            f"this uses the Manifest component {EMAIL}\n"
            f"this uses the Daemon component {home}\n",
        )
        bad = self.commit("add more data")
        code, output = self.cli("--base", head, "--head", bad)
        self.assertEqual(code, 1)
        for expected in (
            f"personal name token in git commit {bad[:12]}: b.txt:1",
            f"credential shape (github-pat) in git commit {bad[:12]}: b.txt:2",
            f"email outside placeholder domains in git commit {bad[:12]}: b.txt:3",
            f"home path with a login name in git commit {bad[:12]}: b.txt:4",
        ):
            self.assertIn(expected, output)
        for planted_value in (NAME, PLANTED_FIXTURE, EMAIL, home):
            self.assertNotIn(planted_value, output)

        self.write("c.txt", "this uses the Governor component\n")
        denied = self.commit("add denied term")
        code, found = self.findings("--base", bad, "--head", denied)
        self.assertEqual(code, 1)
        self.assertIn(("deny-list", f"git commit {denied[:12]}: c.txt:1"), found)

        with mock.patch.object(cp, "mill_root", lambda: self.root):
            self.assertTrue(pt.scan([("PR #1 body", f"this uses the {NAME} component")]))
            self.assertTrue(pt.scan([("PR #1 body", f"this uses the Verifier component {PLANTED_FIXTURE}")]))

    def pr_cli(self, command, event_name, event, mode="strict"):
        path = self.base / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        env = {
            "GITHUB_EVENT_NAME": event_name,
            "GITHUB_EVENT_PATH": str(path),
            "GITHUB_REPOSITORY": "example/repo",
            "GITHUB_TOKEN": "",
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(cp, "mill_root", lambda: self.root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pt.main([command, "--hygiene", mode])
        return code, out.getvalue() + err.getvalue()

    def test_combined_pr_text_preserves_both_rule_sets_and_deduplicates(self):
        mark = chr(0x2014)
        pr = {"number": 7, "title": "clean title", "body": f"clean {mark}\ncontact {EMAIL}\n"}
        code, output = self.pr_cli("event", "pull_request", {"pull_request": pr})
        self.assertEqual(code, 1, output)
        self.assertIn("PR #7 body:1: typographic mark U+2014", output)
        self.assertEqual(output.count("PR #7 body:2: email outside placeholder domains"), 1)
        self.assertNotIn(EMAIL, output)

        code, output = self.pr_cli("event", "pull_request", {"pull_request": {
            "number": 7, "title": "clean title", "body": f"clean {mark}\n"
        }}, mode="report")
        self.assertEqual(code, 0, output)
        self.assertIn("pr-text hygiene report: PR #7 body:1", output)

    def test_merge_queue_checks_latest_pr_text_and_fails_closed(self):
        event = {"merge_group": {
            "head_ref": "refs/heads/gh-readonly-queue/main/pr-7-" + "a" * 40
        }}
        bad = {"number": 7, "title": "clean title", "body": f"contact {EMAIL}"}
        good = {"number": 7, "title": "clean title", "body": "clean"}
        with mock.patch.object(pt, "_fetch_pr", return_value=bad) as fetch:
            code, output = self.pr_cli("current", "merge_group", event)
            self.assertEqual(code, 1, output)
            self.assertNotIn(EMAIL, output)
            self.assertEqual(fetch.call_args.args[:2], ("example/repo", 7))
        with mock.patch.object(pt, "_fetch_pr", return_value=good):
            self.assertEqual(self.pr_cli("current", "merge_group", event)[0], 0)
        with mock.patch.object(pt, "_fetch_pr", side_effect=OSError("unavailable")):
            self.assertEqual(self.pr_cli("current", "merge_group", event)[0], 1)
        self.assertEqual(self.pr_cli("current", "merge_group", {"merge_group": {}})[0], 1)

    def test_plan_moves_only_pr_text_out_of_code_ci(self):
        (self.root / "ci").mkdir()
        (self.root / "ci" / "gate.toml").write_text(
            'always = ["hygiene"]\nevent_jobs.pull_request = ["pr_text", "validator"]\n',
            encoding="utf-8",
        )
        env = dict(os.environ, EVENT_NAME="pull_request", SELECTED="{}", PYTHONDONTWRITEBYTECODE="1")
        env.pop("GITHUB_OUTPUT", None)

        def plan(*args):
            p = subprocess.run(
                [sys.executable, str(TOOLS / "gate_plan.py"), "--root", str(self.root), "plan", *args],
                env=env, check=True, capture_output=True, text=True,
            )
            return ast.literal_eval(p.stdout.strip().split("=", 1)[1])

        self.assertEqual(plan(), ["hygiene", "pr_text", "validator"])
        self.assertEqual(plan("--separate-pr-text"), ["hygiene", "validator"])
        env["EVENT_ACTION"] = "edited"
        self.assertEqual(plan("--separate-pr-text"), ["hygiene", "validator"])


if __name__ == "__main__":
    unittest.main()

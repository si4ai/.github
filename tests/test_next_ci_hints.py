"""Tests for compact next-step hints from si4ai ship and si4ai validate."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import release_ship as rs  # noqa: E402
import validator_post as vpost  # noqa: E402
import validator_preflight as vpre  # noqa: E402
import workflow_common as wc  # noqa: E402

REPO = "si4ai/example"
SHA = "a" * 40
URL = f"https://github.com/{REPO}/pull/12"


def ci(status="completed", conclusion="success"):
    return wc.summarize_check_runs([{"name": "ci_gate", "status": status, "conclusion": conclusion}])


def ship(sub, **fields):
    return {"subcommand": sub, "dry_run": False, "repo": REPO, **fields}


def bump(**fields):
    return ship("bump-pr", **{
        "bump_branch": "bump/1.0", "release_branch": "release/1.0",
        "version": "1.0", "pr_url": URL, "checks": [], **fields,
    })


def fold(summary=None, **fields):
    return ship("fold-pr", **{
        "release_branch": "release/1.0", "base": "main", "head_sha": SHA,
        "pr_url": URL, "ci": ci() if summary is None else summary, **fields,
    })


def enqueue(**fields):
    return ship("enqueue", **{
        "pr": 12, "head_sha": SHA, "validator_status_id": 5, "enqueued": True, **fields,
    })


def preflight(summary=None, **fields):
    res = {
        "target": {"repo": REPO, "ref_label": "pr-12", "head_ref": "release/1.0",
                   "base_ref": "main", "sha": SHA, "state": "open"},
        "ci": ci() if summary is None else summary,
        "version": {"consistent": True, "files": {}},
        "merge_check": {"ok": True, "tool": "git", "summary": "clean"},
        "hostline": {"ran": False},
        "targeted_tests": {"tool": "none"},
        "inflight_open_fails": [],
        "commits": [],
        "diffstat_summary": "",
        "repo_dir": "checkout",
        "logs_dir": "logs",
    }
    res.update(fields)
    return res


def post(**fields):
    res = {
        "dry_run": False, "repo": REPO, "ref": "pr-12", "sha": SHA,
        "context": "validator", "state": "success", "status_id": 5,
        "inflight_line": "", "comment_requested": False, "mail_command": [],
    }
    res.update(fields)
    return res


WAIT = f"next: si4ai ci wait 12 --repo {REPO}"
STATUS = f"next: si4ai pr status 12 --repo {REPO}"


def hints(text):
    return [line for line in text.splitlines() if line.startswith("next:")]


def invoke(module, argv, result=None, error=None):
    out, err = io.StringIO(), io.StringIO()

    def phase(_args):
        if error is not None:
            raise error
        return result

    if module is rs:
        stack = mock.patch.dict(rs.DISPATCH, {argv[0]: phase})
    else:
        name = "run_preflight" if module is vpre else "run_post"
        stack = mock.patch.object(module, name, side_effect=phase)
    with stack, mock.patch.object(wc, "github_env"), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module.main(argv)
    return code, out.getvalue(), err.getvalue()


POST_ARGS = ["--repo", REPO, "--sha", SHA, "--state", "success", "--description", "Pass"]


class NextHintsTest(unittest.TestCase):
    def test_ship_opened_prs(self):
        self.assertEqual(hints(rs.format_compact(bump())), [WAIT])
        self.assertEqual(hints(rs.format_compact(fold(ci("in_progress", None)))), [WAIT])
        self.assertEqual(hints(rs.format_compact(fold(ci("completed", "failure")))), [WAIT])
        self.assertEqual(hints(rs.format_compact(fold(wc.summarize_check_runs([])))), [WAIT])
        self.assertEqual(hints(rs.format_compact(fold(ci()))), [STATUS])

    def test_ship_enqueue_checks_merge_state(self):
        self.assertEqual(hints(rs.format_compact(enqueue())), [STATUS])

    def test_ship_dry_runs_and_unknown_prs_have_no_hint(self):
        for res in (bump(dry_run=True), fold(dry_run=True), enqueue(dry_run=True, enqueued=False),
                    bump(pr_url=""), fold(pr_url=""), bump(pr_url="unexpected")):
            with self.subTest(res=res):
                self.assertEqual(hints(rs.format_compact(res)), [])

    def test_validator_preflight(self):
        for summary in (ci("queued", None), ci("completed", "failure"), wc.summarize_check_runs([])):
            self.assertEqual(hints(vpre.format_compact(preflight(summary))), [WAIT])
        self.assertEqual(hints(vpre.format_compact(preflight(ci()))), [STATUS])
        conflict = preflight(ci("queued", None), merge_check={"ok": False, "tool": "git", "summary": "conflict"})
        self.assertEqual(hints(vpre.format_compact(conflict)), [STATUS])

    def test_validator_branch_does_not_guess_a_pr(self):
        for branch in ("release/1.0", "pr-12"):
            res = preflight(ci("queued", None))
            res["target"].update(ref_label=branch, state="branch")
            self.assertEqual(hints(vpre.format_compact(res)), [])
            _, out, _ = invoke(vpost, [*POST_ARGS, "--branch", branch], post(ref=branch))
            self.assertEqual(hints(out), [])

    def test_validator_post(self):
        for state in ("success", "failure"):
            code, out, _ = invoke(vpost, [*POST_ARGS, "--pr", "12"], post(state=state))
            self.assertEqual(code, 0)
            self.assertEqual(hints(out), [STATUS])
        _, out, _ = invoke(vpost, [*POST_ARGS, "--pr", "12", "--dry-run"], post(dry_run=True))
        self.assertEqual(hints(out), [])

    def cases(self):
        return [
            (rs, ["bump-pr", "--repo", REPO], bump()),
            (rs, ["fold-pr", "--repo", REPO], fold(ci("queued", None))),
            (rs, ["enqueue", "--repo", REPO, "--pr", "12"], enqueue()),
            (vpre, ["--repo", REPO, "--pr", "12"], preflight()),
            (vpost, [*POST_ARGS, "--pr", "12"], post()),
        ]

    def test_cli_text_and_unchanged_json(self):
        for module, argv, res in self.cases():
            with self.subTest(module=module.__name__, argv=argv[0]):
                before = json.loads(json.dumps(res))
                code, out, err = invoke(module, argv, res)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(len(hints(out)), 1)
                code, out, err = invoke(module, [*argv, "--json"], res)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), before)
                self.assertEqual(res, before)

    def run_error(self, module, argv, runner, **kwargs):
        args = module.build_parser().parse_args(argv)
        with self.assertRaises(wc.WorkflowError) as ctx:
            if module is rs:
                rs.DISPATCH[argv[0]](args, runner=runner, **kwargs)
            elif module is vpre:
                vpre.run_preflight(args, runner=runner)
            else:
                vpost.run_post(args, runner=runner)
        return ctx.exception

    def test_enqueue_and_validator_head_errors_point_to_status(self):
        def runner(argv, **kwargs):
            if "/pulls/12" in " ".join(argv):
                data = {"head": {"sha": SHA, "ref": "release/1.0"}, "base": {"ref": "main"}, "state": "open"}
            else:
                data = []
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

        with tempfile.TemporaryDirectory() as tmp:
            other = "b" * 40
            enqueue_args = ["enqueue", "--repo", REPO, "--pr", "12", "--workdir", tmp]
            for module, argv, code in (
                (rs, enqueue_args, 2),
                (rs, [*enqueue_args, "--sha", other], 1),
            ):
                exc = self.run_error(module, argv, runner)
                self.assertEqual(exc.exit_code, code)
                self.assertEqual(hints(str(exc)), [STATUS])

            exc = self.run_error(vpre, ["--repo", REPO, "--pr", "12", "--sha", other, "--workdir", tmp], runner)
            self.assertEqual(hints(str(exc)), [STATUS])

            with mock.patch.object(vpost.vg, "check_not_self", return_value={"acting_role": "validator"}), \
                 mock.patch.object(vpost, "check_public_safe"):
                argv = [*POST_ARGS, "--sha", other, "--pr", "12", "--skip-mail"]
                exc = self.run_error(vpost, argv, runner)
                self.assertEqual(hints(str(exc)), [STATUS])

    def test_release_workflow_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["wait-pypi", "--repo", REPO, "--version", "1.0", "--workdir", tmp]
            for status, conclusion, code, expected in (
                ("in_progress", None, 3, [f"next: si4ai ci wait --run 5067 --repo {REPO}"]),
                ("completed", "failure", 1, [f"next: si4ai ci wait --run 5067 --repo {REPO}"]),
                ("completed", "success", 3, []),
            ):
                def runner(cmd, **kwargs):
                    data = {"workflow_runs": [{"id": 5067, "head_branch": "v1.0",
                                               "status": status, "conclusion": conclusion}]}
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")
                exc = self.run_error(rs, argv, runner, pypi_fetcher=lambda pkg, ver: None)
                self.assertEqual(exc.exit_code, code)
                self.assertEqual(hints(str(exc)), expected)

if __name__ == "__main__":
    unittest.main()

"""Fixture checks for tools/check_validator_pass.py, the validator gate.

Run: python3 -m unittest discover -s tests -v

The API is a fake fetch, so no network. In the merge queue, the PR named
by the queue branch (pr-N), the PR being merged, passes when its head has
a `validator` success from the validator app; the same status from any
other creator, or no pr-N in the entry, fails. Squash-subject PRs in the
entry (card PRs already merged onto a release branch) are report-only
(card 1567). On a pull request the job reports and passes.
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import check_validator_pass as cvp  # noqa: E402

REPO = "si4ai/example"
HEAD = "a" * 40
BASE = "b" * 40
QHEAD = "c" * 40
CARD_A = "d" * 40
CARD_B = "e" * 40
# The fold entry of the-mill #655 (run 48784018749): card PRs squash-merged
# onto the release branch, then the release branch merged into main.
FOLD_SUBJECTS = [
    "tw: nested parent stored, link from the session (#645)",
    "score: the refusal for an unknown score lists scores (#646)",
    "Merge pull request #652 from si4ai/docs/rc-prerelease-step-v2",
    "changelog: regenerate the 0.8.22 block for #661 to #666 (#667)",
    "Merge pull request #655 from si4ai/release/0.8.22",
]
APP = {"login": "si4ai-validator[bot]", "type": "Bot"}
PERSON = {"login": "someone", "type": "User"}


def status(creator: dict, state: str, sid: int = 1, sha: str = HEAD) -> dict:
    return {"id": sid, "context": "validator", "state": state, "creator": creator,
            "url": f"https://api.github.com/repos/{REPO}/statuses/{sha}"}


def fake(statuses: list[dict], subjects: list[str] | None = None,
         heads: dict[int, str] | None = None,
         by_sha: dict[str, list[dict]] | None = None):
    heads = {5: HEAD, **(heads or {})}
    by_sha = {HEAD: statuses, **(by_sha or {})}

    def fetch(path: str):
        if path.startswith(f"/repos/{REPO}/compare/"):
            return {"commits": [{"commit": {"message": m}} for m in subjects or []]}
        m = re.fullmatch(rf"/repos/{re.escape(REPO)}/pulls/(\d+)", path)
        if m and int(m.group(1)) in heads:
            return {"head": {"sha": heads[int(m.group(1))]}}
        for sha, sts in by_sha.items():
            if path.startswith(f"/repos/{REPO}/commits/{sha}/statuses"):
                return sts
        if "/statuses?" in path:
            return []
        raise AssertionError(path)
    return fetch


def queue_event(n: int = 5) -> dict:
    return {"merge_group": {"head_ref": f"refs/heads/gh-readonly-queue/main/pr-{n}-{QHEAD}",
                            "base_sha": BASE, "head_sha": QHEAD}}


def run(name: str, event: dict, statuses: list[dict], **kw) -> tuple[int, list[str]]:
    lines: list[str] = []
    rc = cvp.run(name, event, REPO, fake(statuses, **kw), out=lines.append)
    return rc, lines


def fold(**kw) -> tuple[int, list[str]]:
    return run("merge_group", queue_event(655), kw.pop("statuses", []),
               subjects=FOLD_SUBJECTS,
               heads={655: HEAD, 645: CARD_A, 646: CARD_B, 667: CARD_B}, **kw)


class ValidatorPassFixtures(unittest.TestCase):
    def test_queue_passes_on_app_success(self):
        rc, lines = run("merge_group", queue_event(), [status(APP, "success")])
        self.assertEqual(rc, 0, lines)

    def test_queue_ignores_other_creator(self):
        rc, lines = run("merge_group", queue_event(), [status(PERSON, "success")])
        self.assertEqual(rc, 1, lines)
        self.assertIn("missing", lines[0])

    def test_queue_latest_app_status_wins(self):
        rc, lines = run("merge_group", queue_event(),
                        [status(APP, "failure", 2), status(APP, "success", 1)])
        self.assertEqual(rc, 1, lines)

    def test_queue_without_pr_fails_closed(self):
        event = {"merge_group": {"head_ref": "refs/heads/other", "base_sha": BASE, "head_sha": QHEAD}}
        rc, lines = run("merge_group", event, [])
        self.assertEqual(rc, 1, lines)

    def test_fold_passes_when_fold_pr_has_pass(self):
        # Card PRs on the release branch have no Pass; only #655 needs one.
        rc, lines = fold(statuses=[status(APP, "success")])
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any(l.startswith("OK: PR #655 ") for l in lines), lines)
        for n in (645, 646, 667):
            self.assertTrue(any(l.startswith(f"REPORT: PR #{n} ") for l in lines), lines)
        self.assertFalse(any(l.startswith("FAIL") for l in lines), lines)

    def test_fold_fails_when_fold_pr_lacks_pass(self):
        # Card PRs with a Pass do not stand in for the fold PR's own Pass.
        rc, lines = fold(statuses=[], by_sha={
            CARD_A: [status(APP, "success", sha=CARD_A)],
            CARD_B: [status(APP, "success", sha=CARD_B)]})
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL: PR #655 head aaaaaaaaaaaa: validator missing", lines)

    def test_fold_fails_when_fold_pr_pass_is_failure(self):
        rc, lines = fold(statuses=[status(APP, "failure")])
        self.assertEqual(rc, 1, lines)

    def test_entry_without_queue_pr_fails_closed_despite_subjects(self):
        event = {"merge_group": {"head_ref": "refs/heads/other", "base_sha": BASE, "head_sha": QHEAD}}
        rc, lines = run("merge_group", event, [status(APP, "success")],
                        subjects=FOLD_SUBJECTS, heads={645: HEAD})
        self.assertEqual(rc, 1, lines)

    def test_pull_request_reports_and_passes(self):
        event = {"pull_request": {"number": 5, "head": {"sha": HEAD}}}
        rc, lines = run("pull_request", event, [])
        self.assertEqual(rc, 0, lines)
        self.assertTrue(lines[0].startswith("WAITING"), lines)


if __name__ == "__main__":
    unittest.main()

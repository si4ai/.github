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
         by_sha: dict[str, list[dict]] | None = None,
         bases: dict[int, str] | None = None, calls: list[str] | None = None):
    heads = {5: HEAD, **(heads or {})}
    by_sha = {HEAD: statuses, **(by_sha or {})}
    bases = bases or {}

    def fetch(path: str):
        if calls is not None:
            calls.append(path)
        if path.startswith(f"/repos/{REPO}/compare/"):
            return {"commits": [{"commit": {"message": m}} for m in subjects or []]}
        m = re.fullmatch(rf"/repos/{re.escape(REPO)}/pulls/(\d+)", path)
        if m and int(m.group(1)) in heads:
            n = int(m.group(1))
            return {"head": {"sha": heads[n]}, "base": {"ref": bases.get(n, "main")}}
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
    # The card PRs were merged onto the release branch, so their base is that branch.
    kw.setdefault("bases", {655: "main", 645: "release/0.8.22", 646: "release/0.8.22",
                            667: "release/0.8.22"})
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
            self.assertTrue(any(l.startswith(f"REPORT: PR #{n} base release/0.8.22") for l in lines), lines)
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


# RCO fold #357 (queue run 48920695605): a card PR squash-merged onto
# release/0.2.5 is named by its "(#346)" subject inside the fold.
RCO_FOLD_SUBJECTS = [
    "README: Work in progress on the read cache (#346)",
    "Merge pull request #357 from si4ai/release/0.2.5",
]
MAIN_B = "f" * 40


def rco_fold(fold_statuses: list[dict], **kw) -> tuple[int, list[str]]:
    event = {"merge_group": {"head_ref": f"refs/heads/gh-readonly-queue/main/pr-357-{QHEAD}",
                             "base_ref": "refs/heads/main", "base_sha": BASE, "head_sha": QHEAD}}
    kw.setdefault("bases", {357: "main", 346: "release/0.2.5"})
    return run("merge_group", event, fold_statuses,
               subjects=RCO_FOLD_SUBJECTS, heads={357: HEAD, 346: CARD_A}, **kw)


class BaseBranchFixtures(unittest.TestCase):
    def test_release_branch_card_pr_in_fold_is_not_required(self):
        # #346 targets release/0.2.5 and has no Pass; only the fold PR #357 needs one.
        rc, lines = rco_fold([status(APP, "success")], by_sha={CARD_A: []})
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any(l.startswith("OK: PR #357 ") for l in lines), lines)
        self.assertFalse(any(l.startswith("FAIL") for l in lines), lines)

    def test_fold_pr_itself_is_still_required(self):
        rc, lines = rco_fold([], by_sha={CARD_A: [status(APP, "success", sha=CARD_A)]})
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL: PR #357 head aaaaaaaaaaaa: validator missing", lines)

    def test_other_pr_into_main_in_the_entry_is_still_required(self):
        # A batched PR whose base is main needs its own Pass even without one on its head.
        rc, lines = rco_fold([status(APP, "success")], by_sha={CARD_A: []},
                             bases={357: "main", 346: "main"})
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any(l.startswith("FAIL: PR #346 ") for l in lines), lines)

    def test_each_candidate_pr_is_read_once(self):
        calls: list[str] = []
        rc, lines = rco_fold([status(APP, "success")], by_sha={CARD_A: []}, calls=calls)
        self.assertEqual(rc, 0, lines)
        pulls = [c for c in calls if "/pulls/" in c]
        self.assertEqual(len(pulls), len(set(pulls)), pulls)


class RateLimitFixtures(unittest.TestCase):
    def test_rate_limit_in_merge_group_fails_red_with_reset_time(self):
        def limited(path: str):
            raise cvp.RateLimited("GitHub API rate limit, resets at 03:10:00 UTC (in 600s) (status 403)")
        lines: list[str] = []
        rc = cvp.run("merge_group", queue_event(357), REPO, limited, out=lines.append)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any("rate limit" in l and "resets at 03:10:00 UTC" in l for l in lines), lines)

    def test_http_403_rate_limit_becomes_rate_limited_with_reset(self):
        import io
        import urllib.error
        err = urllib.error.HTTPError("https://api.github.com/x", 403, "forbidden",
                                     {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1797045000"},
                                     io.BytesIO(b'{"message": "API rate limit exceeded"}'))

        def boom(*a, **k):
            raise err
        orig = cvp.urllib.request.urlopen
        cvp.urllib.request.urlopen = boom
        try:
            with self.assertRaises(cvp.RateLimited) as cm:
                cvp.http_fetch("/repos/x/y")
        finally:
            cvp.urllib.request.urlopen = orig
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("resets at", str(cm.exception))


# the-mill fold #774 (merge_group run 51707965334): commit 51259faf ends in
# "(#1620)", a mill card number that is not a pull request on the repo, so
# GET /pulls/1620 answers 404.
CARD_NUMBER_SUBJECTS = [
    "refactor: split wave 1 large modules into packages (#1620)",
    "Merge pull request #774 from si4ai/release/0.9.3",
]


def http_error(code: int):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, io.BytesIO(b"{}"))


def card_number_fold(fold_statuses: list[dict], missing: dict[int, int] | None = None,
                     subjects: list[str] | None = None, **kw) -> tuple[int, list[str]]:
    """missing maps a pulls number to the HTTP status its lookup raises."""
    missing = {1620: 404} if missing is None else missing
    event = {"merge_group": {"head_ref": f"refs/heads/gh-readonly-queue/main/pr-774-{QHEAD}",
                             "base_ref": "refs/heads/main", "base_sha": BASE, "head_sha": QHEAD}}
    inner = fake(fold_statuses, subjects=CARD_NUMBER_SUBJECTS if subjects is None else subjects,
                 heads={774: HEAD, **kw.pop("heads", {})}, **kw)

    def fetch(path: str):
        m = re.fullmatch(rf"/repos/{re.escape(REPO)}/pulls/(\d+)", path)
        if m and int(m.group(1)) in missing:
            raise http_error(missing[int(m.group(1))])
        return inner(path)
    lines: list[str] = []
    rc = cvp.run("merge_group", event, REPO, fetch, out=lines.append)
    return rc, lines


class CardNumberSubjectFixtures(unittest.TestCase):
    def test_card_number_subject_404_is_skipped(self):
        rc, lines = card_number_fold([status(APP, "success")])
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any(l.startswith("OK: PR #774 ") for l in lines), lines)
        self.assertTrue(any(l.startswith("REPORT: (#1620)") and "not a pull request" in l
                            for l in lines), lines)
        self.assertFalse(any(l.startswith("FAIL") for l in lines), lines)

    def test_card_number_subject_does_not_excuse_the_fold_pr(self):
        rc, lines = card_number_fold([])
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL: PR #774 head aaaaaaaaaaaa: validator missing", lines)

    def test_real_pr_into_main_beside_a_card_number_is_still_required(self):
        # skipping the card number must not skip a real PR into main with no pass.
        rc, lines = card_number_fold([status(APP, "success")], by_sha={CARD_A: []},
                                     subjects=CARD_NUMBER_SUBJECTS + ["fix: a batched change (#780)"],
                                     heads={780: CARD_A}, bases={780: "main"})
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any(l.startswith("FAIL: PR #780 ") for l in lines), lines)
        self.assertTrue(any(l.startswith("REPORT: (#1620)") for l in lines), lines)

    def test_real_pr_into_main_beside_a_card_number_passes_with_its_own_pass(self):
        rc, lines = card_number_fold([status(APP, "success")],
                                     by_sha={CARD_A: [status(APP, "success", sha=CARD_A)]},
                                     subjects=CARD_NUMBER_SUBJECTS + ["fix: a batched change (#780)"],
                                     heads={780: CARD_A}, bases={780: "main"})
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any(l.startswith("OK: PR #780 ") for l in lines), lines)

    def test_subject_lookup_network_error_still_fails_loudly(self):
        import urllib.error
        event = {"merge_group": {"head_ref": f"refs/heads/gh-readonly-queue/main/pr-774-{QHEAD}",
                                 "base_ref": "refs/heads/main", "base_sha": BASE, "head_sha": QHEAD}}
        inner = fake([status(APP, "success")], subjects=CARD_NUMBER_SUBJECTS, heads={774: HEAD})

        def fetch(path: str):
            if path.endswith("/pulls/1620"):
                raise urllib.error.URLError("network down")
            return inner(path)
        with self.assertRaises(urllib.error.URLError):
            cvp.run("merge_group", event, REPO, fetch, out=lambda _l: None)

    def test_subject_lookup_server_error_still_fails_loudly(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as cm:
            card_number_fold([status(APP, "success")], missing={1620: 500})
        self.assertEqual(cm.exception.code, 500)

    def test_subject_lookup_forbidden_still_fails_loudly(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as cm:
            card_number_fold([status(APP, "success")], missing={1620: 403})
        self.assertEqual(cm.exception.code, 403)

    def test_queue_pr_404_still_fails_loudly(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as cm:
            card_number_fold([status(APP, "success")], missing={774: 404})
        self.assertEqual(cm.exception.code, 404)


if __name__ == "__main__":
    unittest.main()

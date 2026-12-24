"""tools/queue_rearm.py: capped auto-re-arm after a transient merge-queue eviction (letter 7812)."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import queue_rearm as qr  # noqa: E402

SHA = "a" * 40


def node(n=7, base="release/0.9.3", reason="checks_timed_out", by="github-merge-queue[bot]",
         removed_at="2026-12-24T10:00:00Z", extra_events=(), comments=(), **kw):
    events = []
    if reason is not None:
        events.append({"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-12-24T09:50:00Z"})
        events.append({"__typename": "RemovedFromMergeQueueEvent", "createdAt": removed_at,
                       "reason": reason, "actor": {"login": by} if by else None})
    events += list(extra_events)
    d = {"number": n, "state": "OPEN", "isDraft": False, "headRefOid": SHA, "mergeStateStatus": "CLEAN",
         "baseRefName": base, "headRefName": f"card/{n}", "autoMergeRequest": None, "mergeQueueEntry": None,
         "labels": {"nodes": []}, "comments": {"nodes": [{"body": c} for c in comments]},
         "timelineItems": {"nodes": events}}
    d.update(kw)
    return d


class Fake:
    """A scripted gh: pull requests, open folds into main, and ci_gate runs per sha."""

    def __init__(self, nodes=(), folds=(), gate="success", fail_arm=False):
        self.nodes, self.folds, self.gate, self.fail_arm, self.calls = list(nodes), list(folds), gate, fail_arm, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[:3] == ["gh", "api", "graphql"]:
            q = next(a for a in argv if a.startswith("query="))
            if 'baseRefName: "main"' in q:
                return 0, json.dumps({"data": {"repository": {"pullRequests": {
                    "nodes": [{"headRefName": f} for f in self.folds]}}}})
            if "pullRequest(number" in q:
                import re
                num = int(re.search(r"pullRequest\(number: (\d+)\)", q).group(1))
                hit = [n for n in self.nodes if n["number"] == num]
                return 0, json.dumps({"data": {"repository": {"pullRequest": hit[0] if hit else None}}})
            return 0, json.dumps({"data": {"repository": {"pullRequests": {"nodes": self.nodes}}}})
        if argv[:2] == ["gh", "api"] and "/check-runs" in argv[2]:
            runs = [] if self.gate is None else [{"name": "ci_gate", "status": "completed",
                                                  "conclusion": self.gate, "started_at": "t"}]
            return 0, json.dumps({"check_runs": runs})
        if argv[:3] == ["gh", "pr", "merge"]:
            return (1, "") if self.fail_arm else (0, "")
        return 0, ""

    def writes(self):
        return [c for c in self.calls if c[:2] == ["gh", "pr"]]


def run(fake, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = qr.main(["--repo", "si4ai/the-mill", *args], run=fake)
    return rc, json.loads(out.getvalue()) if out.getvalue() else None


def verdict(n, folds=(), gate=True, limit=2):
    return qr.decide(qr.normalize(n), set(folds), limit, lambda sha: gate)


class Decision(unittest.TestCase):
    def test_transient_timeout_rearms(self):
        self.assertEqual(verdict(node())[0], "rearm")

    def test_non_code_only(self):
        for reason in ("failed_checks", "merge_conflict", "invalid_merge_commit", "manual", "merged", "weird"):
            with self.subTest(reason=reason):
                a, why = verdict(node(reason=reason))
                self.assertEqual(a, "skip")
                self.assertIn(reason, why)

    def test_never_requeued_after_removal(self):
        later = {"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-12-24T11:00:00Z"}
        self.assertEqual(verdict(node(extra_events=[later]))[0], "skip")

    def test_never_queued(self):
        self.assertEqual(verdict(node(reason=None))[0], "skip")

    def test_base_must_be_release(self):
        for base in ("main", "release/next", "feature/x", "release/0.9"):
            with self.subTest(base=base):
                self.assertEqual(verdict(node(base=base))[0], "skip")

    def test_guards(self):
        cases = {
            "draft": node(isDraft=True),
            "queued": node(mergeQueueEntry={"position": 1}),
            "armed": node(autoMergeRequest={"enabledAt": "t"}),
            "closed": node(state="MERGED"),
            "opt out": node(labels={"nodes": [{"name": "no-auto-merge"}]}),
            "held": node(labels={"nodes": [{"name": "queue-hold"}]}),
            "conflict": node(mergeStateStatus="DIRTY"),
            "blocked": node(mergeStateStatus="BLOCKED"),
            "behind": node(mergeStateStatus="BEHIND"),
            "unknown merge state": node(mergeStateStatus="UNKNOWN"),
            "removed by hand": node(by="si4ai-builder[bot]"),
            "remover unknown": node(by=None),
            "new commit": node(extra_events=[{"__typename": "PullRequestCommit",
                                              "commit": {"committedDate": "2026-12-24T10:30:00Z"}}]),
            "force push": node(extra_events=[{"__typename": "HeadRefForcePushedEvent",
                                              "createdAt": "2026-12-24T10:30:00Z"}]),
        }
        for name, n in cases.items():
            with self.subTest(case=name):
                self.assertEqual(verdict(n)[0], "skip")

    def test_commit_before_removal_is_fine(self):
        before = {"__typename": "PullRequestCommit", "commit": {"committedDate": "2026-12-24T09:00:00Z"}}
        self.assertEqual(verdict(node(extra_events=[before]))[0], "rearm")

    def test_fold_open_freezes(self):
        self.assertEqual(verdict(node(), folds=["release/0.9.3"])[0], "skip")
        self.assertEqual(verdict(node(), folds=["release/0.9.2"])[0], "rearm")

    def test_gate_must_be_green(self):
        self.assertEqual(verdict(node(), gate=False)[0], "skip")

    def test_cap(self):
        one = [f"{qr.MARK} 1/2 at {SHA}"]
        two = one + [f"{qr.MARK} 2/2 at {SHA}"]
        self.assertEqual(verdict(node(comments=one))[0], "rearm")
        self.assertEqual(verdict(node(comments=two))[0], "capped")
        self.assertEqual(verdict(node(comments=two), limit=1)[0], "capped")

    def test_new_head_starts_new_count(self):
        old = [f"{qr.MARK} 1/2 at {'b' * 40}", f"{qr.MARK} 2/2 at {'b' * 40}"]
        self.assertEqual(verdict(node(comments=old))[0], "rearm")

    def test_other_comments_do_not_count(self):
        self.assertEqual(qr.normalize(node(comments=["looks good", f"note {qr.MARK}"]))["rearms"], 0)


class Command(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        f = Fake([node()])
        rc, out = run(f)
        self.assertEqual(rc, 0)
        self.assertFalse(out["applied"])
        self.assertEqual(out["pull_requests"][0]["action"], "rearm")
        self.assertEqual(f.writes(), [])

    def test_apply_arms_and_marks(self):
        f = Fake([node()])
        rc, out = run(f, "--apply")
        self.assertEqual(rc, 0)
        self.assertEqual(f.writes(), [
            ["gh", "pr", "merge", "7", "-R", "si4ai/the-mill", "--auto"],
            ["gh", "pr", "comment", "7", "-R", "si4ai/the-mill", "--body", f"{qr.MARK} 1/2 at {SHA}"],
        ])

    def test_failed_arm_posts_no_marker(self):
        f = Fake([node()], fail_arm=True)
        rc, out = run(f, "--apply")
        self.assertEqual(rc, 1)
        self.assertEqual(out["failed"], ["arm #7"])
        self.assertEqual(len(f.writes()), 1)

    def test_cap_comments_once(self):
        two = [f"{qr.MARK} 1/2 at {SHA}", f"{qr.MARK} 2/2 at {SHA}"]
        f = Fake([node(comments=two)])
        rc, out = run(f, "--apply")
        self.assertEqual(out["pull_requests"][0]["action"], "capped")
        self.assertEqual(len(f.writes()), 1)
        self.assertTrue(f.writes()[0][-1].startswith(qr.CAP_MARK))
        g = Fake([node(comments=two + [f"{qr.CAP_MARK} after 2 re-arms; x, at {SHA}"])])
        run(g, "--apply")
        self.assertEqual(g.writes(), [])

    def test_red_or_missing_gate(self):
        for gate in ("failure", "cancelled", None):
            with self.subTest(gate=gate):
                rc, out = run(Fake([node()], gate=gate))
                self.assertEqual(out["pull_requests"][0]["action"], "skip")

    def test_gate_not_read_when_other_check_fails(self):
        f = Fake([node(reason="merge_conflict")])
        run(f)
        self.assertFalse(any("/check-runs" in " ".join(c) for c in f.calls))

    def test_fold_from_api(self):
        rc, out = run(Fake([node()], folds=["release/0.9.3"]))
        self.assertEqual(out["pull_requests"][0]["action"], "skip")

    def test_one_pr(self):
        rc, out = run(Fake([node(7), node(8)]), "--pr", "8")
        self.assertEqual([r["number"] for r in out["pull_requests"]], [8])

    def test_max_bounds(self):
        for bad in ("0", "3"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                run(Fake([node()]), "--max", bad)

    def test_api_error_exits_2(self):
        rc, out = run(lambda argv: (1, ""))
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()

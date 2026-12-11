"""tools/queue_batch.py: which armed pull requests enter the merge queue together (card 1477)."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import queue_batch as qb  # noqa: E402


def pr(n, armed=True, queued=False, draft=False, held=False):
    return {"number": n, "sha": f"{n:040x}", "draft": draft, "armed": armed, "queued": queued, "held": held}


def report(overlaps, numbers):
    """What rco merge-check --order prints: a pair per ordered couple, clean unless listed."""
    pairs = []
    for a in numbers:
        for b in numbers:
            if a != b:
                bad = frozenset((a, b)) in {frozenset(o) for o in overlaps}
                pairs.append({"first": f"{qb.REF_PREFIX}{a}", "then": f"{qb.REF_PREFIX}{b}", "clean": not bad, "overlap": []})
    return {"pairs": pairs, "order": [[f"{qb.REF_PREFIX}{n}" for n in numbers]]}


class Fake:
    """A scripted runner: records every command, answers rco from a table."""

    def __init__(self, prs=(), overlaps=(), rco=None):
        self.prs, self.overlaps, self.rco, self.calls = list(prs), overlaps, rco, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == "gh" and argv[1] == "api":
            nodes = [{"number": p["number"], "isDraft": p["draft"], "headRefOid": p["sha"],
                      "autoMergeRequest": {"enabledAt": "t"} if p["armed"] else None,
                      "mergeQueueEntry": {"position": 1} if p["queued"] else None,
                      "labels": {"nodes": [{"name": qb.HOLD_LABEL}] if p["held"] else []}}
                     for p in self.prs]
            return 0, json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes}}}})
        if argv[0] == "rco":
            if self.rco is not None:
                return self.rco
            nums = [int(r.rsplit("-", 1)[1]) for r in argv if r.startswith(qb.REF_PREFIX)]
            return 1, json.dumps(report(self.overlaps, nums))
        return 0, ""

    def writes(self):
        return [c for c in self.calls if c[:3] in (["gh", "pr", "merge"], ["gh", "pr", "edit"])]


def run(fake, *extra):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = qb.main(["--repo", "o/r", "--base", "release/1", *extra], run=fake)
    return code, json.loads(out.getvalue())


class QueueBatch(unittest.TestCase):
    def test_dry_run_changes_nothing(self) -> None:
        f = Fake([pr(1), pr(2)], overlaps=[(1, 2)])
        code, plan = run(f)
        assert code == 0 and plan["select"] == [1] and plan["hold"] == [2] and plan["applied"] is False
        assert f.writes() == []


    def test_clean_pull_requests_batch_together(self) -> None:
        code, plan = run(Fake([pr(1), pr(2), pr(3)]))
        assert plan["select"] == [1, 2, 3] and plan["hold"] == [] and plan["mode"] == "batch"


    def test_overlap_is_held_and_disarmed_on_apply(self) -> None:
        f = Fake([pr(1), pr(2), pr(3)], overlaps=[(1, 2)])
        code, plan = run(f, "--apply")
        assert code == 0 and plan["select"] == [1, 3] and plan["hold"] == [2]
        assert plan["why"]["2"] == "overlaps #1 in this batch"
        assert ["gh", "pr", "merge", "2", "-R", "o/r", "--disable-auto"] in f.calls
        assert ["gh", "pr", "edit", "2", "-R", "o/r", "--add-label", qb.HOLD_LABEL] in f.calls
        assert not any(c[:4] == ["gh", "pr", "merge", "1"] for c in f.calls)


    def test_overlap_with_queued_entry_waits_for_it(self) -> None:
        f = Fake([pr(5, queued=True), pr(6), pr(7)], overlaps=[(5, 6)])
        _, plan = run(f)
        assert plan["queued"] == [5] and plan["select"] == [7] and plan["hold"] == [6]
        assert plan["why"]["6"] == "overlaps queued #5"


    def test_held_pull_request_is_armed_again_when_clear(self) -> None:
        f = Fake([pr(4, armed=False, held=True), pr(5, queued=True)])
        code, plan = run(f, "--apply")
        assert plan["select"] == [4]
        assert ["gh", "pr", "merge", "4", "-R", "o/r", "--auto"] in f.calls
        assert ["gh", "pr", "edit", "4", "-R", "o/r", "--remove-label", qb.HOLD_LABEL] in f.calls


    def test_arming_uses_no_merge_method_flag(self) -> None:
        f = Fake([pr(4, armed=False, held=True)])
        run(f, "--apply")
        arm = next(c for c in f.calls if c[:3] == ["gh", "pr", "merge"])
        assert arm == ["gh", "pr", "merge", "4", "-R", "o/r", "--auto"]


    def test_drafts_and_unarmed_are_left_alone(self) -> None:
        f = Fake([pr(1, draft=True), pr(2, armed=False), pr(3)])
        _, plan = run(f, "--apply")
        assert plan["select"] == [3] and plan["hold"] == []
        assert f.writes() == []


    def test_batch_is_capped(self) -> None:
        _, plan = run(Fake([pr(n) for n in range(1, 7)]), "--max", "4")
        assert plan["select"] == [1, 2, 3, 4] and plan["hold"] == [5, 6]
        assert plan["why"]["5"] == "batch is full (4)"


    def test_rco_missing_arms_one_when_queue_empty(self) -> None:
        f = Fake([pr(1), pr(2)], rco=(127, "rco: not found"))
        _, plan = run(f)
        assert plan["mode"] == "one-at-a-time" and plan["select"] == [1] and plan["hold"] == [2]


    def test_rco_missing_arms_none_when_queue_busy(self) -> None:
        f = Fake([pr(9, queued=True), pr(1), pr(2)], rco=(2, ""))
        _, plan = run(f)
        assert plan["select"] == [] and plan["hold"] == [1, 2]


    def test_unparseable_or_incomplete_rco_answer_fails_closed(self) -> None:
        for answer in ((0, "not json"), (0, json.dumps({"pairs": [], "order": [[f"{qb.REF_PREFIX}1", f"{qb.REF_PREFIX}2"]]}))):
            _, plan = run(Fake([pr(1), pr(2)], rco=answer))
            assert plan["select"] == [1] and plan["hold"] == [2]


    def test_missing_pair_counts_as_overlap(self) -> None:
        rep = report([], [1, 2])
        rep["pairs"] = rep["pairs"][:1]  # only one direction answered
        _, plan = run(Fake([pr(1), pr(2)], rco=(0, json.dumps(rep))))
        assert plan["select"] == [1] and plan["hold"] == [2]


    def test_single_candidate_needs_no_rco(self) -> None:
        f = Fake([pr(1)])
        _, plan = run(f)
        assert plan["select"] == [1]
        assert not any(c[0] == "rco" for c in f.calls)


    def test_listing_failure_exits_2(self) -> None:
        def bad(argv):
            return 1, ""
        assert qb.main(["--repo", "o/r", "--base", "b"], run=bad) == 2


    def test_failed_write_is_reported(self) -> None:
        class F(Fake):
            def __call__(self, argv):
                if argv[:3] == ["gh", "pr", "merge"]:
                    return 1, ""
                return super().__call__(argv)
        code, plan = run(F([pr(1, armed=False, held=True)]), "--apply")
        assert code == 1 and plan["failed"] == ["arm #1"]


    def test_shared_changed_file_counts_as_overlap(self) -> None:
        rep = report([], [1, 2])
        for p in rep["pairs"]:
            p["overlap"] = ["src/a.py"]
        _, plan = run(Fake([pr(1), pr(2)], rco=(1, json.dumps(rep))))
        assert plan["select"] == [1] and plan["hold"] == [2]


    def test_first_goes_ahead_of_overlapping_lower_numbers(self) -> None:
        f = Fake([pr(1), pr(2), pr(9)], overlaps=[(1, 9), (2, 9)])
        _, plan = run(f, "--first", "9")
        assert plan["select"] == [9] and plan["hold"] == [1, 2]
        assert plan["why"]["1"] == "overlaps #9 in this batch"


if __name__ == "__main__":
    unittest.main()

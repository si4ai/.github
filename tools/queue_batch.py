"""Choose which armed pull requests enter the merge queue together (card 1477).

GitHub batches only entries that sit next to each other in the queue and
fails the whole batch when one entry is red. This tool decides who sits
next to whom. It reads the open pull requests into one branch, takes the
ones that are ready (not a draft) and armed for auto-merge, asks
`rco merge-check --order` which of them touch the same code, and keeps
only a group that does not overlap each other and does not overlap what
is already queued. Overlap means a text conflict, a file both changed, or a use
of what the other changed. Every other armed pull request is held: its
auto-merge is turned off and it gets the label below. A later run arms a
held pull request again once nothing ahead of it overlaps.

Fail closed: when rco is missing, fails, or gives no answer for a pair,
the pair counts as overlapping. Then one pull request is armed, and only
when the queue is empty.

Default is a dry run that prints the plan as JSON. --apply makes the
changes. It never merges, force-pushes, or edits a branch.

    python3 tools/queue_batch.py --repo OWNER/NAME --base release/X.Y.Z [--max 4] [--first N,N] [--apply]

Needs gh (logged in) and rco on PATH, and runs inside a clone of the repo.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Callable, Sequence

HOLD_LABEL = "queue-hold"
REF_PREFIX = "refs/queue-batch/pr-"
DEFAULT_MAX = 4

Runner = Callable[[Sequence[str]], "tuple[int, str]"]

_QUERY = """
query($owner: String!, $name: String!, $base: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, baseRefName: $base, first: 100) {
      nodes {
        number isDraft headRefOid
        autoMergeRequest { enabledAt }
        mergeQueueEntry { position }
        labels(first: 30) { nodes { name } }
      }
    }
  }
}
"""


def run_cmd(argv: Sequence[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    except OSError as e:
        return 127, str(e)
    return p.returncode, p.stdout


def list_prs(repo: str, base: str, run: Runner) -> list[dict]:
    owner, _, name = repo.partition("/")
    rc, out = run(["gh", "api", "graphql", "-f", f"query={_QUERY}", "-F", f"owner={owner}",
                   "-F", f"name={name}", "-F", f"base={base}"])
    if rc != 0:
        raise RuntimeError("gh could not list pull requests")
    nodes = json.loads(out)["data"]["repository"]["pullRequests"]["nodes"]
    prs = []
    for n in nodes:
        prs.append({
            "number": int(n["number"]), "sha": n["headRefOid"], "draft": bool(n["isDraft"]),
            "armed": n["autoMergeRequest"] is not None,
            "queued": n["mergeQueueEntry"] is not None,
            "held": HOLD_LABEL in {x["name"] for x in n["labels"]["nodes"]},
        })
    return sorted(prs, key=lambda p: p["number"])


def split(prs: list[dict]) -> tuple[list[int], list[int]]:
    """(queued numbers, candidate numbers). A candidate is ready and armed or held by this tool."""
    queued = [p["number"] for p in prs if p["queued"]]
    cands = [p["number"] for p in prs
             if not p["queued"] and not p["draft"] and (p["armed"] or p["held"])]
    return queued, cands


def overlap_graph(numbers: list[int], base: str, run: Runner) -> tuple[set[frozenset[int]], list[int]] | None:
    """Pairs that overlap, and rco's merge layers. None when rco gave no usable answer."""
    if len(numbers) < 2:
        return set(), list(numbers)
    for n in numbers:
        rc, _ = run(["git", "fetch", "-q", "origin", f"+refs/pull/{n}/head:{REF_PREFIX}{n}"])
        if rc != 0:
            return None
    rc, _ = run(["git", "fetch", "-q", "origin", f"+refs/heads/{base}:refs/queue-batch/base"])
    if rc != 0:
        return None
    refs = {f"{REF_PREFIX}{n}": n for n in numbers}
    rc, out = run(["rco", "merge-check", "--order", "--onto", "refs/queue-batch/base",
                   "--format", "json", *refs])
    if rc not in (0, 1):  # 1 is "findings": the report is still whole
        return None
    try:
        report = json.loads(out)
        clean = {(refs[p["first"]], refs[p["then"]]): bool(p["clean"]) and not p["overlap"]
                 for p in report["pairs"]}
        layers = [refs[b] for layer in report["order"] for b in layer]
    except (ValueError, KeyError, TypeError):
        return None
    edges: set[frozenset[int]] = set()
    for a in numbers:
        for b in numbers:
            if a < b:
                for key in ((a, b), (b, a)):
                    if not clean.get(key, False):  # no answer for a pair means overlap
                        edges.add(frozenset((a, b)))
    if sorted(layers) != sorted(numbers):
        return None
    return edges, layers


def choose(prs: list[dict], base: str, limit: int, run: Runner, first: Sequence[int] = ()) -> dict:
    queued, cands = split(prs)
    plan: dict = {"base": base, "queued": queued, "select": [], "hold": [], "mode": "batch", "why": {}}
    if not cands:
        return plan
    graph = overlap_graph(queued + cands, base, run)
    if graph is None:
        plan["mode"] = "one-at-a-time"
        if queued:
            plan["hold"] = list(cands)
            plan["why"] = {str(n): "rco gave no answer and the queue is not empty" for n in cands}
        else:
            plan["select"] = cands[:1]
            plan["hold"] = cands[1:]
            plan["why"] = {str(n): "rco gave no answer; one at a time" for n in cands[1:]}
        return plan
    edges, layers = graph
    rank = {n: i for i, n in enumerate(layers)}
    pinned = {n: i for i, n in enumerate(first)}  # --first: these go ahead of rco's order
    for n in sorted(cands, key=lambda n: (pinned.get(n, len(pinned)), rank[n], n)):
        behind = [q for q in queued if frozenset((n, q)) in edges]
        beside = [s for s in plan["select"] if frozenset((n, s)) in edges]
        if behind:
            plan["hold"].append(n)
            plan["why"][str(n)] = f"overlaps queued #{behind[0]}"
        elif beside:
            plan["hold"].append(n)
            plan["why"][str(n)] = f"overlaps #{beside[0]} in this batch"
        elif len(plan["select"]) >= limit:
            plan["hold"].append(n)
            plan["why"][str(n)] = f"batch is full ({limit})"
        else:
            plan["select"].append(n)
    return plan


def apply(plan: dict, prs: list[dict], repo: str, run: Runner) -> list[str]:
    """Make the plan true. Returns the commands that failed."""
    by = {p["number"]: p for p in prs}
    failed: list[str] = []

    def do(argv: list[str], what: str) -> None:
        rc, _ = run(argv)
        if rc != 0:
            failed.append(what)

    if any(not by[n]["armed"] or by[n]["held"] for n in plan["select"]) or plan["hold"]:
        run(["gh", "label", "create", HOLD_LABEL, "-R", repo, "--color", "FBCA04",
             "--description", "waits for the batch ahead; queue_batch.py arms it later"])
    for n in plan["select"]:
        p = by[n]
        if not p["armed"]:
            do(["gh", "pr", "merge", str(n), "-R", repo, "--auto"], f"arm #{n}")
        if p["held"]:
            do(["gh", "pr", "edit", str(n), "-R", repo, "--remove-label", HOLD_LABEL], f"unlabel #{n}")
    for n in plan["hold"]:
        p = by[n]
        if p["armed"]:
            do(["gh", "pr", "merge", str(n), "-R", repo, "--disable-auto"], f"disarm #{n}")
        if not p["held"]:
            do(["gh", "pr", "edit", str(n), "-R", repo, "--add-label", HOLD_LABEL], f"label #{n}")
    return failed


def main(argv: Sequence[str] | None = None, run: Runner = run_cmd) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True, help="OWNER/NAME")
    ap.add_argument("--base", required=True, help="the branch the pull requests merge into")
    ap.add_argument("--max", type=int, default=DEFAULT_MAX, dest="limit",
                    help=f"most pull requests armed per run (default {DEFAULT_MAX})")
    ap.add_argument("--first", default="", help="comma list of pull request numbers to batch before all others")
    ap.add_argument("--apply", action="store_true", help="arm and disarm; default is a dry run")
    a = ap.parse_args(argv)
    if a.limit < 1:
        ap.error("--max must be 1 or more")
    try:
        prs = list_prs(a.repo, a.base, run)
    except (RuntimeError, ValueError, KeyError, TypeError) as e:
        print(f"queue_batch: {e}", file=sys.stderr)
        return 2
    try:
        first = [int(x) for x in a.first.split(",") if x.strip()]
    except ValueError:
        ap.error("--first takes pull request numbers")
    plan = choose(prs, a.base, a.limit, run, first)
    plan["applied"] = False
    if a.apply:
        plan["failed"] = apply(plan, prs, a.repo, run)
        plan["applied"] = True
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 1 if plan.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())

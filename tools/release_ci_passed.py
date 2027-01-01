#!/usr/bin/env python3
"""release_ci_passed: prove ci_gate already passed on this tree before a pypi build.

Called by the shared release_build.yml on a v* tag push and on a
workflow_dispatch dry run. It replaces rerunning the test suite at the tag:
the release builds only when the required ci_gate check already passed for
the same git tree (the fold into main, its merge queue run, or the push to
main). No test runs here.

The tree is the code fingerprint the other gates key on (docs/reuse-pass.md:
the tree of the tested checkout). A squash, rebase or merge commit with the
same tree is the same code. Candidate commits are found the way
tools/reuse_pass.py finds them on merge_group and push: this commit, plus
recent same-repo workflow runs whose head_commit.tree_id is this tree; and
also the local commits with this tree and the pull requests of this commit
(their head commits, when those have this tree).

A check run counts as ci_gate when its name is ci_gate or ends in
" / ci_gate". It must come from a GitHub Actions run of this repository's
own ci.yml, from this repository's own branch, with event merge_group or
push. A pull_request run tests GitHub's merge of head and base, and a
ci.yml called from release.yml at the tag is the rerun this replaces, so
neither counts. Check runs of this release workflow run itself never count.

Newest conclusive decides, as in reuse_pass: success, failure and timed_out
count; cancelled, skipped and unfinished runs do not. The newest conclusive
ci_gate must be a success.

Exit 0 when proven, 1 when not proven or on any API error (a rate limit
prints its reset time), 2 when the inputs are missing. Standard library only.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reuse_pass  # noqa: E402

GATE = "ci_gate"
# merge_group and push test the commit itself; a pull_request run tests GitHub's merge
# of head and base, which can differ from the head tree, so it is not proof here.
PROVEN = ("merge_group", "push")
CI_WORKFLOW = "ci.yml"


def is_gate(name: str) -> bool:
    return name == GATE or name.endswith(" / " + GATE)


def tree_of(root: Path) -> str:
    return reuse_pass._git(root, "rev-parse", "HEAD^{tree}")


def local_same_tree(root: Path, tree: str) -> list[str]:
    out = reuse_pass._git(root, "rev-list", "--all", "--format=tree=%T")
    shas: list[str] = []
    sha = ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("commit "):
            sha = line.split()[1]
        elif line.startswith("tree=") and sha and line[5:] == tree:
            shas.append(sha)
    return shas


def commit_tree(fetch: Callable[[str], object], repo: str, sha: str) -> str:
    data = fetch(f"/repos/{repo}/commits/{sha}")
    if isinstance(data, dict):
        return str(((data.get("commit") or {}).get("tree") or {}).get("sha") or "")
    return ""


def pull_request_heads(fetch: Callable[[str], object], repo: str, head: str, tree: str) -> list[str]:
    """head commits of the pull requests of this commit, kept only when they have this tree."""
    shas: list[str] = []
    pulls = fetch(f"/repos/{repo}/commits/{head}/pulls?per_page={reuse_pass.PAGE}")
    for pr in pulls if isinstance(pulls, list) else []:
        if ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo:
            continue
        sha = str((pr.get("head") or {}).get("sha") or "")
        if sha and sha != head and sha not in shas and commit_tree(fetch, repo, sha) == tree:
            shas.append(sha)
    return shas


def candidates(fetch: Callable[[str], object], repo: str, head: str, tree: str, root: Path) -> list[str]:
    shas = [head]
    for sha in reuse_pass.candidates(fetch, repo, "", head, tree=tree):
        if sha not in shas:
            shas.append(sha)
    try:
        local = local_same_tree(root, tree)
    except Exception:  # noqa: BLE001 - a shallow or odd checkout just adds nothing
        local = []
    for sha in local + pull_request_heads(fetch, repo, head, tree):
        if sha not in shas:
            shas.append(sha)
    return shas


def judge(
    fetch: Callable[[str], object],
    repo: str,
    shas: list[str],
    tree: str,
    run_id: str,
    log: Callable[[str], None] = print,
) -> tuple[bool, str]:
    pool: list[dict] = []
    trees: dict[str, str] = {shas[0]: tree} if shas else {}
    for sha in shas:
        if sha not in trees:
            trees[sha] = commit_tree(fetch, repo, sha)
        if trees[sha] != tree:
            continue
        runs, cut = reuse_pass.check_runs(fetch, repo, sha)
        if cut:
            return False, "more than %d check runs on %s; nothing is proven" % (
                reuse_pass.PAGE * reuse_pass.MAX_PAGES, sha[:12])
        pool.extend(runs)
    rows = []
    seen_ids: set[int] = set()
    seen_runs: dict[str, dict] = {}
    for run in pool:
        if not is_gate(str(run.get("name") or "")) or run.get("status") != "completed":
            continue
        if (run.get("conclusion") or "") not in reuse_pass.CONCLUSIVE:
            continue
        if (run.get("app") or {}).get("slug") not in (None, "github-actions"):
            continue
        rid = int(run.get("id") or 0)
        if rid in seen_ids:
            continue
        m = reuse_pass.DETAILS.search(run.get("details_url") or "")
        if not m:
            continue
        wf_id = m.group(1)
        if run_id and wf_id == str(run_id):
            continue
        if wf_id not in seen_runs:
            seen_runs[wf_id] = fetch(f"/repos/{repo}/actions/runs/{wf_id}")
        wr = seen_runs[wf_id]
        if (wr.get("repository") or {}).get("full_name") != repo or \
                (wr.get("head_repository") or {}).get("full_name") != repo:
            continue
        if wr.get("event") not in PROVEN:
            continue
        # a ci.yml called from release.yml at the tag is the rerun this check
        # replaces; its run path is the caller's release.yml.
        if Path(str(wr.get("path") or "").split("@")[0]).name != CI_WORKFLOW:
            continue
        seen_ids.add(rid)
        rows.append(run)
    if not rows:
        return False, "no earlier conclusive ci_gate run on tree %s" % tree[:12]
    newest = max(rows, key=lambda r: (r.get("completed_at") or "", int(r.get("id") or 0)))
    url = newest.get("html_url") or newest.get("details_url") or ""
    if newest.get("conclusion") != "success":
        return False, "newest conclusive ci_gate on tree %s is %s: %s" % (
            tree[:12], newest.get("conclusion"), url)
    return True, "ci_gate passed earlier on tree %s: %s" % (tree[:12], url)


def main(argv: list[str] | None = None, env: dict[str, str] | None = None,
         fetch: Callable[[str], object] | None = None, root: Path | None = None) -> int:
    env = dict(os.environ) if env is None else env
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    root = root or Path.cwd()
    repo, head, token = env.get("GITHUB_REPOSITORY", ""), env.get("HEAD_SHA", "") or env.get("GITHUB_SHA", ""), \
        env.get("GH_TOKEN", "")
    if not (repo and head and (token or fetch)):
        print("release_ci_passed: GITHUB_REPOSITORY, HEAD_SHA and GH_TOKEN are required", file=sys.stderr)
        return 2
    get = fetch or (lambda path: reuse_pass.http_fetch(path, token))
    try:
        tree = tree_of(root)
        shas = candidates(get, repo, head, tree, root)
        ok, why = judge(get, repo, shas, tree, env.get("GITHUB_RUN_ID", ""))
    except reuse_pass.ApiError as exc:
        print("release_ci_passed failed: %s" % exc)
        return 1
    out = env.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write("passed=%s\n" % ("true" if ok else "false"))
    if ok:
        print("release_ci_passed: " + why + "; tests are not rerun")
        return 0
    print("release_ci_passed: " + why + ". The release does not rerun tests; "
          "ci_gate must already have passed on this tree (the merge into main). Not building for pypi.")
    return 1


if __name__ == "__main__":
    sys.exit(main())

"""One CI workflow, one gate: plan the jobs in select, judge them in ci_gate.

The code is shared; each caller keeps only its job lists in ci/gate.toml
(read from --root, default the current directory). A caller's CI checks
this repo out at its pin and runs:

    python3 .si4ai-github/tools/gate_plan.py plan     # in the select job
    python3 .si4ai-github/tools/gate_plan.py judge    # in the ci_gate job

plan: turns the path-selected flags (env SELECTED, a JSON object of
job -> "true") plus the fixed event rules in ci/gate.toml into the list of
jobs that must run for this commit. Every job in ci.yml runs only when it
is in the plan.

judge: runs in the ci_gate job (needs: every job, if: always()). It is
red unless select succeeded, every planned job is success, and every job
not in the plan is skipped. A crashed select, a cancelled job, a failed
job, or a job that ran without being planned is red.

A planned job that reuse-pass skipped (docs/reuse-pass.md) counts as
passed only when the gate proves it again through the API: the reuse job
succeeded, its `passed` output links that job to an earlier run, its `keys`
output gives the job's fingerprint, the event may skip at all, and a fresh
lookup finds that same run as the newest conclusive result with that key
and a success. Any lookup error, a missing link or key, a failed or
other-fingerprint run, or a newer failure keeps the job not passed. A
skipped planned job with no reuse evidence is red, as before. The judge
reads, all optional (without REUSED it makes no API call):

    REUSED       needs.<reuse>.outputs.passed  (job -> link, "" = ran)
    REUSE_KEYS   needs.<reuse>.outputs.keys    (job -> fingerprint key)
    REUSE_JOB    the reuse job's name in needs (default "reuse")
    REUSE_WORKFLOW, REUSE_NEVER_BASE           as given to reuse-pass
    GH_TOKEN, GITHUB_REPOSITORY, HEAD_SHA, PR_NUMBER, EVENT_NAME,
    PR_BASE_REF, PR_HEAD_REPO                  as reuse-pass reads them

The ci_gate job then needs actions: read, checks: read and
pull-requests: read. Only a job whose needs key is its check run name (a
job with no matrix) can be reused.

ci/gate.toml keys (all optional):

    always = ["job", ...]            # planned on every event
    flagged = ["job", ...]           # planned when its select flag is true
    event_jobs.pull_request = [...]  # planned when EVENT_NAME is that event
    flag_events.<job>.only = [...]   # flag true and EVENT_NAME in the list
    flag_events.<job>.not = [...]    # flag true and EVENT_NAME not in the list
    into_main = [...]                # planned only when the target is main: a pull
                                     # request onto main (PR_BASE_REF, else
                                     # GITHUB_BASE_REF), a merge group onto main
                                     # (MQ_BASE_REF, else the queue's GITHUB_REF),
                                     # or a push to main (PUSH_REF, else GITHUB_REF)
    tag = [...]                      # planned on a push of a v* tag (PUSH_REF, else
                                     # GITHUB_REF): release.yml calls ci.yml at the
                                     # tag, so the full suites run again before publish
    [fold]                           # job(s) planned on a fold, or on its flag
    job = "validator_checks"         # one job, or jobs = ["a", "b"], or both
    flag = "config_tamper"
    base = "main"                    # PR_BASE_REF
    head_prefix = "release/"         # PR_HEAD_REF starts with this
"""
from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reuse_pass as rp  # noqa: E402

CONFIG_REL = "ci/gate.toml"
MAIN = "main"
QUEUE_PREFIX = "gh-readonly-queue/"


def load_config(root: Path) -> dict:
    """The caller's ci/gate.toml; a missing file is an empty config, a bad one raises."""
    path = root / CONFIG_REL
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    return tomllib.loads(raw.decode("utf-8"))


def _ref(ref: str) -> str:
    ref = (ref or "").strip()
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def target_branch(env: dict[str, str]) -> str:
    """The branch this run lands on, or '' when the event has none or it is unknown."""
    event = env.get("EVENT_NAME", "")
    if event == "pull_request":
        return _ref(env.get("PR_BASE_REF") or env.get("GITHUB_BASE_REF", ""))
    if event == "merge_group":
        base = _ref(env.get("MQ_BASE_REF", ""))
        if base:
            return base
        ref = _ref(env.get("GITHUB_REF", ""))
        if ref.startswith(QUEUE_PREFIX) and "/pr-" in ref:
            return ref[len(QUEUE_PREFIX):].rsplit("/pr-", 1)[0]
        return ""
    if event == "push":
        ref = env.get("PUSH_REF") or env.get("GITHUB_REF", "")
        return _ref(ref) if (ref or "").strip().startswith("refs/heads/") or ref == MAIN else ""
    return ""


def is_release_tag(env: dict[str, str]) -> bool:
    """A push of a v* tag (release.yml's workflow_call keeps the tag push event)."""
    if env.get("EVENT_NAME", "") != "push":
        return False
    ref = (env.get("PUSH_REF") or env.get("GITHUB_REF", "")).strip()
    return ref.startswith("refs/tags/v")


def plan(flags: dict[str, str], env: dict[str, str], cfg: dict) -> list[str]:
    on = {k for k, v in flags.items() if str(v).lower() == "true"}
    event = env.get("EVENT_NAME", "")
    jobs = set(cfg.get("always", ()))
    jobs |= {j for j in cfg.get("flagged", ()) if j in on}
    for job, rule in (cfg.get("flag_events") or {}).items():
        if job not in on:
            continue
        only, never = rule.get("only"), rule.get("not")
        if (only is None or event in only) and (never is None or event not in never):
            jobs.add(job)
    jobs |= set((cfg.get("event_jobs") or {}).get(event, ()))
    if target_branch(env) == MAIN:
        jobs |= set(cfg.get("into_main", ()))
    if is_release_tag(env):
        jobs |= set(cfg.get("tag", ()))
    fold = cfg.get("fold")
    if fold:
        on_fold = (
            event == "pull_request"
            and _ref(env.get("PR_BASE_REF", "")) == fold.get("base", "main")
            and _ref(env.get("PR_HEAD_REF", "")).startswith(fold.get("head_prefix", "release/"))
        )
        if fold.get("flag") in on or on_fold:
            if "job" in fold:
                jobs.add(fold["job"])
            jobs |= set(fold.get("jobs", ()))
    return sorted(jobs)


def _job_id(link: str) -> str:
    m = rp.DETAILS.search(link or "")
    return m.group(2) if m else ""


def verify_reuse(
    needs: dict,
    planned: list[str] | None,
    env: dict[str, str],
    fetch: Callable[[str], object] | None = None,
    log: Callable[[str], None] = print,
) -> tuple[set[str], list[str]]:
    """(planned jobs proven reused, reasons a claimed reuse was refused).

    A planned job that is skipped counts only when reuse-pass linked it and a
    fresh lookup finds that same run: the newest conclusive result for the job
    on this pull request's tree, a success, with the job's key. Fails closed:
    any error refuses every claim."""
    raw = (env.get("REUSED") or "").strip()
    skipped = [j for j in (planned or []) if ((needs.get(j) or {}).get("result")) == "skipped"]
    if not raw or not skipped:
        return set(), []
    try:
        claims = json.loads(raw)
        keys = json.loads(env.get("REUSE_KEYS") or "{}")
        if not isinstance(claims, dict) or not isinstance(keys, dict):
            raise ValueError("not an object")
    except ValueError:
        return set(), ["reuse evidence is not a JSON object; no skip counts as passed"]
    claimed = {j: str(claims.get(j) or "") for j in skipped if claims.get(j)}
    if not claimed:
        return set(), []
    reuse_job = env.get("REUSE_JOB") or "reuse"
    got = (needs.get(reuse_job) or {}).get("result")
    if got != "success":
        return set(), [f"{reuse_job} is {got}, so no reuse skip counts as passed"]
    no = rp.refusal(env, env.get("REUSE_NEVER_BASE") or "main")
    if no:
        return set(), [f"{no}, so no reuse skip counts as passed"]
    probs = []
    for job in sorted(claimed):
        if not _job_id(claimed[job]):
            probs.append(f"{job}: reuse link names no workflow job")
        if not keys.get(job):
            probs.append(f"{job}: reuse evidence has no fingerprint key")
    lookup = sorted(j for j in claimed if _job_id(claimed[j]) and keys.get(j))
    if not lookup:
        return set(), probs
    repo, head, token = env.get("GITHUB_REPOSITORY", ""), env.get("HEAD_SHA", ""), env.get("GH_TOKEN", "")
    pr = env.get("PR_NUMBER", "")
    if not (repo and head and (token or fetch)):
        return set(), probs + ["reuse check needs GITHUB_REPOSITORY, HEAD_SHA and GH_TOKEN"]
    if env.get("EVENT_NAME", "") == rp.EVENT and not pr:
        return set(), probs + ["reuse check on pull_request needs PR_NUMBER"]
    get = fetch or (lambda path: rp.http_fetch(path, token))
    workflow = env.get("REUSE_WORKFLOW") or ".github/workflows/ci.yml"
    try:
        found = rp.find(get, repo, pr, head, lookup, {j: str(keys[j]) for j in lookup}, workflow, log=log)
    except Exception as exc:  # noqa: BLE001 - any lookup failure fails closed
        return set(), probs + [f"reuse check failed, no skip counts as passed: {exc}"]
    ok = set()
    for job in lookup:
        run = found.get(job)
        if not run:
            probs.append(f"{job}: no passing run with its fingerprint is the newest result")
        elif str(run.get("id") or "") != _job_id(claimed[job]) and _job_id(run.get("html_url") or "") != _job_id(claimed[job]):
            probs.append(f"{job}: the reuse link is not the newest passing run ({run.get('html_url')})")
        else:
            ok.add(job)
    return ok, probs


def judge(needs: dict, planned: list[str] | None, reused: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Return the reasons the gate is red; empty means green.

    A planned job in `reused` (proven by verify_reuse) may be skipped."""
    probs = []
    sel = (needs.get("select") or {}).get("result")
    if sel != "success":
        probs.append(f"select is {sel}, not success")
    if planned is None:
        probs.append("select produced no plan")
        planned = []
    for job in planned:
        if job not in needs:
            probs.append(f"{job} is planned but ci_gate does not need it")
    for job, info in sorted(needs.items()):
        if job == "select":
            continue
        got = (info or {}).get("result")
        want = "success" if job in planned else "skipped"
        if got == "skipped" and want == "success" and job in reused:
            continue
        if got != want:
            probs.append(f"{job} is {got}, expected {want}")
    return probs


def main(argv: list[str]) -> int:
    args = argv[1:]
    root = Path(".")
    if "--root" in args:
        i = args.index("--root")
        try:
            root = Path(args[i + 1])
        except IndexError:
            print("usage: gate_plan.py [--root DIR] plan|judge", file=sys.stderr)
            return 2
        del args[i:i + 2]
    cmd = args[0] if args else ""
    if cmd == "plan":
        flags = json.loads(os.environ.get("SELECTED") or "{}")
        jobs = plan(flags, dict(os.environ), load_config(root))
        line = "plan=" + json.dumps(jobs, separators=(",", ":"))
        print(line)
        out = os.environ.get("GITHUB_OUTPUT", "")
        if out:
            with open(out, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        return 0
    if cmd == "judge":
        needs = json.loads(os.environ.get("NEEDS") or "{}")
        raw = os.environ.get("PLAN") or ""
        try:
            planned = json.loads(raw) if raw else None
        except ValueError:
            planned = None
        reused, reuse_probs = verify_reuse(needs, planned, dict(os.environ))
        probs = judge(needs, planned, reused) + reuse_probs
        print("plan:", raw or "(none)")
        for job, info in sorted(needs.items()):
            note = " (passed earlier on the same fingerprint)" if job in reused else ""
            print(f"  {job}: {(info or {}).get('result')}{note}")
        for p in probs:
            print("::error::" + p)
        print("ci_gate:", "RED" if probs else "GREEN")
        return 1 if probs else 0
    print("usage: gate_plan.py [--root DIR] plan|judge", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

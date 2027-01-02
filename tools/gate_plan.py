"""One CI workflow, one gate: plan the jobs in select, judge them in ci_gate.

The code is shared; each caller keeps only its job lists in ci/gate.toml
(read from --root, default the current directory). A caller's CI checks
this repo out at its pin and runs:

    python3 .si4ai-github/tools/gate_plan.py select   # compute flags & pytest_mode from changed paths
    python3 .si4ai-github/tools/gate_plan.py plan     # in the select job
    python3 .si4ai-github/tools/gate_plan.py judge    # in the ci_gate job

plan: turns the path-selected flags (env SELECTED, a JSON object of
job -> "true") plus the fixed event rules in ci/gate.toml into the list of
jobs that must run for this commit. Every job in ci.yml runs only when it
is in the plan.

  - PR title/body edits belong to the separate pr_text workflow
    (workflow-templates/pr_text.yml). Use plan --separate-pr-text to move
    pr_text out of ci.yml. Legacy callers that still receive an edited
    event plan the same jobs as any other pull_request run for this commit,
    so a title or body edit never turns a failed code job green.
  - Manual workflow_dispatch with DISPATCH_SUITE=<job|all>: plans the
    requested suite directly (so any suite, especially OS-specific suites,
    can be run manually).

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

    REUSED            needs.<reuse>.outputs.passed  (job -> link, "" = ran)
    REUSE_KEYS        needs.<reuse>.outputs.keys    (job -> fingerprint key)
    REUSE_JOB         the reuse job's name in needs (default "reuse")
    REUSE_WORKFLOW, REUSE_NEVER_BASE, REUSE_SCOPE_MODE   as given to reuse-pass
    GH_TOKEN, GITHUB_REPOSITORY, HEAD_SHA, PR_NUMBER, EVENT_NAME,
    PR_BASE_REF, PR_HEAD_REF, PR_HEAD_REPO               as reuse-pass reads them

ci/gate.toml keys (all optional):

    always = ["job", ...]            # planned on every event (except PR body edits)
    flagged = ["job", ...]           # planned when its select flag is true
    event_jobs.pull_request = [...]  # planned when EVENT_NAME is that event
    pr_edit_jobs = [...]             # ignored: a PR edit plans the normal jobs
    flag_events.<job>.only = [...]   # flag true and EVENT_NAME in the list
    flag_events.<job>.not = [...]    # flag true and EVENT_NAME not in the list
    into_main = [...]                # planned only when the target is main
    into_release = [...]             # planned when the target is release/*
    tag = [...]                      # planned on a push of a v* tag (legacy)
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
import sys as _sys
from pathlib import Path as _Path
_tools_dir = str(_Path(__file__).resolve().parent)
if _tools_dir not in _sys.path:
    _sys.path.insert(0, _tools_dir)
import _toml_compat as tomllib  # noqa: E402
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reuse_pass as rp  # noqa: E402

CONFIG_REL = "ci/gate.toml"
SELECT_CONFIG_REL = "ci/test-select.toml"
MAIN = "main"
RELEASE_PREFIX = "release/"
QUEUE_PREFIX = "gh-readonly-queue/"
WORKFLOW_GLOBS = (".github/workflows/**", ".github/actions/**", "workflow-templates/**")


def load_config(root: Path, config_path: str = CONFIG_REL) -> dict:
    """The caller's gate.toml; a missing file is an empty config, a bad one raises."""
    p = Path(config_path)
    path = p if p.is_absolute() else (root / p)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    return tomllib.loads(raw.decode("utf-8"))


def load_select_config(root: Path) -> dict:
    """The caller's ci/test-select.toml; a missing file is an empty config, a bad one raises."""
    path = root / SELECT_CONFIG_REL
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


def select_for_changes(
    changed_files: list[str],
    root: Path,
    *,
    test_selector: Callable[[list[str]], list[str]] | None = None,
) -> dict:
    """Map changed repo-relative paths to flags, mapped/selected tests, and pytest_mode.

    Supports declarative [path_map], [code_buckets], [job_inputs], and [[rule]]
    tables in ci/test-select.toml. Enforces zero-test safety: if a code bucket
    is touched and test_selector returns 0 tests (or raises), pytest_mode falls
    back to 'full' (recall-biased), because an empty selector list is not proof
    that nothing needs testing. Callers that did not run a selector also get
    'full'. 'none' is only for changes that touch no code bucket, no edited
    test file, and no mapped path.
    """
    sel_cfg = load_select_config(root)
    job_inputs = rp.load_job_inputs(root)
    files = sorted({f.strip().removeprefix("./") for f in changed_files if f and f.strip()})

    flags: dict[str, str] = {}

    # 1. Explicit [[rule]] entries from ci/test-select.toml
    for rule in sel_cfg.get("rule") or []:
        if not isinstance(rule, dict):
            continue
        r_paths = rule.get("paths") or []
        r_jobs = rule.get("jobs") or []
        for f in files:
            if any(rp.match_glob(f, g) for g in r_paths):
                for j in r_jobs:
                    flags[j] = "true"

    # 2. Declarative [path_map]: specific file glob -> specific test file(s)
    mapped_tests: set[str] = set()
    path_map = sel_cfg.get("path_map") or {}
    if isinstance(path_map, dict):
        for pat, targets in path_map.items():
            if not isinstance(pat, str) or not isinstance(targets, list):
                continue
            if any(rp.match_glob(f, pat) for f in files):
                for t in targets:
                    if isinstance(t, str) and t.strip():
                        mapped_tests.add(t.strip())

    # 3. Narrow per-job input buckets (split CodeQL, actionlint, pack, custom jobs)
    for job_name, globs in job_inputs.items():
        if job_name in ("hygiene", "pytest", "pytest_full", "pytest_windows", "pytest_macos", "pytest_linux_arm64", "pytest_os"):
            continue
        if globs and any(rp.match_glob(f, g) for f in files for g in globs):
            flags[job_name] = "true"
        elif job_name not in flags:
            flags[job_name] = "false"

    codeql_langs: list[str] = []
    if flags.get("codeql_python") == "true":
        codeql_langs.append("python")
    if flags.get("codeql_actions") == "true":
        codeql_langs.append("actions")
    if codeql_langs:
        flags["codeql"] = "true"
    elif "codeql" not in flags:
        flags["codeql"] = "false"

    # 4. Code buckets + zero-test safety
    cb_cfg = sel_cfg.get("code_buckets") or {}
    cb_paths = cb_cfg.get("paths") if isinstance(cb_cfg, dict) and isinstance(cb_cfg.get("paths"), list) else None
    if cb_paths is None:
        cb_paths = [*rp.detect_package_globs(root), "pyproject.toml", "tools/ci-lock/**"]
    fallback_job = (cb_cfg.get("fallback_job") if isinstance(cb_cfg, dict) else None) or "pytest"

    code_bucket_touched = any(rp.match_glob(f, g) for f in files for g in cb_paths)
    edited_test_files = [
        f for f in files
        if (rp.match_glob(f, "tests/**/*.py") or f == "conftest.py") and f.endswith(".py")
    ]
    workflow_touched = any(rp.match_glob(f, g) for f in files for g in WORKFLOW_GLOBS)
    workflow_only = bool(files) and all(any(rp.match_glob(f, g) for g in WORKFLOW_GLOBS) for f in files)
    import change_class as _cc  # noqa: E402 - sibling module

    docs_only = (
        bool(files)
        and all(_cc.is_ordinary_doc(f) for f in files)
        and not code_bucket_touched
        and not edited_test_files
        and not workflow_touched
        and not mapped_tests
    )

    pytest_mode = "none"
    selected_tests: list[str] = []
    fallback_reason = ""

    if code_bucket_touched:
        flags[fallback_job] = "true"
        if test_selector is not None:
            try:
                picked = [t for t in (test_selector(files) or []) if isinstance(t, str) and t.strip()]
            except Exception as exc:  # noqa: BLE001 - fail closed to full pytest
                pytest_mode = "full"
                fallback_reason = f"test selector failed ({exc}); falling back to full pytest"
                selected_tests = []
            else:
                if not picked:
                    # Code bucket was touched, so an empty selector list is not
                    # proof that nothing needs testing (e.g. new file or graph gap).
                    # fall back to full pytest (python 3.10 on ordinary PRs, full
                    # matrix when python_matrix_full=true).
                    pytest_mode = "full"
                    selected_tests = []
                    flags[fallback_job] = "true"
                    fallback_reason = "code bucket touched and the selector returned 0 tests; falling back to full pytest"
                else:
                    pytest_mode = "selected"
                    selected_tests = sorted(set(picked) | mapped_tests)
        else:
            # No code-test selector ran (the CLI select never passes one), so
            # nothing proves which tests cover the changed code. Mapped tests
            # from [path_map] cover only their own files, never the code change.
            pytest_mode = "full"
            fallback_reason = "code bucket touched and no code-test selector ran; falling back to full pytest"
            selected_tests = []
    elif edited_test_files:
        flags[fallback_job] = "true"
        pytest_mode = "selected"
        selected_tests = sorted(set(edited_test_files) | mapped_tests)
    elif mapped_tests:
        flags[fallback_job] = "true"
        pytest_mode = "mapped"
        selected_tests = sorted(mapped_tests)
    else:
        if fallback_job not in flags:
            flags[fallback_job] = "false"
        pytest_mode = "none"
        selected_tests = []

    import change_class as _cc  # noqa: E402 - sibling module

    py_matrix_full = _cc.is_python_matrix_trigger(files)
    flags["python_matrix_full"] = "true" if py_matrix_full else "false"
    return {
        "flags": flags,
        "mapped_tests": sorted(mapped_tests),
        "selected_tests": selected_tests,
        "pytest_mode": pytest_mode,
        "pytest_fallback_reason": fallback_reason,
        "code_bucket_touched": code_bucket_touched,
        "workflow_only": workflow_only,
        "docs_only": docs_only,
        "codeql_languages": codeql_langs,
        "python_matrix_full": py_matrix_full,
    }


def drop_deleted_tests(res: dict, files: list[str], root: Path) -> dict:
    """Do not pass deleted test files to pytest.

    Only a target whose file changed and is absent from the current checkout is
    dropped. Other missing targets stay, so a wrong path_map still fails.
    When no selected test remains, run the full suite.
    """
    changed = set(files)

    def deleted(target: str) -> bool:
        path = target.split("::", 1)[0]
        return path in changed and not (root / path).exists()

    out = dict(res)
    for key in ("selected_tests", "mapped_tests"):
        if key in res:
            out[key] = [t for t in res[key] if not deleted(t)]
    if res.get("selected_tests") and not out["selected_tests"] and res.get("pytest_mode") in ("selected", "mapped"):
        out["pytest_mode"] = "full"
        out["flags"] = {**(res.get("flags") or {}), "pytest": "true"}
        out["pytest_fallback_reason"] = "every selected test file was deleted; falling back to full pytest"
    removed = [t for t in res.get("selected_tests", []) if deleted(t)]
    if removed:
        print("deleted tests not selected: " + ", ".join(removed), file=sys.stderr)
    return out


def compute_scope_mode(env: dict[str, str], pytest_mode: str = "") -> str:
    """policy #2: deterministic scope_mode shared by PR, merge_group, and push.

    Post-merge push uses the exact same scope rule as merge_group for the same
    target branch, so push reuses the identical green merge_group tree instead
    of forcing a mismatched full rerun.
    """
    pm = (pytest_mode or env.get("PYTEST_MODE") or "").strip()
    if pm == "smoke":
        return "selected"
    event = (env.get("EVENT_NAME") or "").strip()
    pr_base = _ref(env.get("PR_BASE_REF", ""))
    pr_head = _ref(env.get("PR_HEAD_REF", ""))
    if event == "pull_request" and pr_base == MAIN and pr_head.startswith(RELEASE_PREFIX):
        return "full"
    mq_base = _ref(env.get("MQ_BASE_REF", ""))
    if event == "merge_group" and mq_base == MAIN:
        return "full"
    gh_ref = _ref(env.get("GITHUB_REF", ""))
    if event == "push" and gh_ref == MAIN:
        return "full"
    if pm == "mapped":
        return "mapped"
    if pm == "full":
        return "full"
    return "selected"


def plan(
    flags: dict[str, str],
    env: dict[str, str],
    cfg: dict,
    *,
    core_matrix: bool = False,
) -> list[str]:
    event = env.get("EVENT_NAME", "")

    # A PR title/body edit keeps the normal plan for this commit. Narrowing it
    # to pr_text would let ci_gate go green while a code job on this SHA failed
    # or never ran. Unchanged jobs are skipped only through proven reuse.

    # Manual workflow_dispatch suite override (e.g. running a single OS suite on demand).
    suite = (env.get("DISPATCH_SUITE") or "").strip()
    if event == "workflow_dispatch" and suite and suite not in ("auto", "all"):
        return sorted({s.strip() for s in suite.split(",") if s.strip()})

    on = {k for k, v in flags.items() if str(v).lower() == "true"}
    jobs = set(cfg.get("always", ()))
    jobs |= {j for j in cfg.get("flagged", ()) if j in on}
    for job, rule in (cfg.get("flag_events") or {}).items():
        if job not in on:
            continue
        only, never = rule.get("only"), rule.get("not")
        if (only is None or event in only) and (never is None or event not in never):
            jobs.add(job)
    jobs |= set((cfg.get("event_jobs") or {}).get(event, ()))
    target = target_branch(env)
    if target == MAIN:
        jobs |= set(cfg.get("into_main", ()))
    if target.startswith(RELEASE_PREFIX):
        jobs |= set(cfg.get("into_release", ()))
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
    matrix_jobs = list(cfg.get("python_matrix") or ())
    if core_matrix and not matrix_jobs:
        import change_class as _cc  # noqa: E402 - sibling module

        matrix_jobs = list(_cc.DEFAULT_PYTHON_MATRIX_JOBS)
    if matrix_jobs:
        import change_class as _cc  # noqa: E402 - sibling module

        if _cc.needs_full_python_matrix(flags, env):
            if "pytest" in jobs:
                jobs |= set(matrix_jobs)
        else:
            # policy #1: a repo gate.toml that lists pytest_py311/pytest_py313 as
            # flagged jobs (turned on by a path rule such as ci/**) must not run
            # them on an ordinary single-version PR.
            jobs -= set(matrix_jobs)
    # Explicit caller opt-outs from ci-core.yml (for repos that run custom
    # service-backed test suites such as MySQL + Node). Unset or "true" keeps
    # all planned jobs (fail closed).
    if (env.get("RUN_PYTEST") or "").strip().lower() == "false":
        jobs -= {"pytest", "pytest_py311", "pytest_py313"} | set(matrix_jobs)
    if (env.get("RUN_WINDOWS") or "").strip().lower() == "false":
        jobs.discard("pytest_windows")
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
    on this pull request's tree (or matching v2 input hash), a success, with the
    job's key. Fails closed: any error refuses every claim."""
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
    scope_mode = (env.get("REUSE_SCOPE_MODE") or "").strip()
    no = rp.refusal(env, env.get("REUSE_NEVER_BASE") or "", scope_mode=scope_mode)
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


def judge_caller(
    needs: dict,
    planned: list[str] | None,
    core_ok: str,
    core_jobs: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Judge a thin caller ci.yml that delegates common jobs to ci-core.yml.

    Checks that the core reusable workflow succeeded (core_ok == 'true' and
    needs.core.result == 'success') and that every custom repo-specific job
    matches the plan (planned -> success, unplanned -> skipped, and no planned
    custom job is missing from ci_gate.needs).
    """
    import change_class as _cc  # noqa: E402 - sibling module

    known_core = set(core_jobs) if core_jobs is not None else set(_cc.CORE_JOBS)
    probs: list[str] = []
    core_res = (needs.get("core") or {}).get("result")
    if core_res != "success":
        probs.append(f"core is {core_res}, expected success")
    if str(core_ok).strip().lower() != "true":
        probs.append(f"core_ok is {core_ok!r}, expected 'true'")
    if planned is None:
        return probs + ["core wrote no valid plan"]
    planned_set = set(planned)
    custom_planned = planned_set - known_core
    custom_needs = {k: v for k, v in needs.items() if k != "core"}
    for job in sorted(custom_planned - set(custom_needs)):
        probs.append(f"planned custom job {job} is missing from ci_gate.needs")
    for job in sorted(custom_needs):
        got = (custom_needs[job] or {}).get("result")
        want = "success" if job in custom_planned else "skipped"
        if got != want:
            probs.append(f"{job} is {got}, expected {want}")
    return probs


SHARED_CONFORM_JOB = "protocol_conformance"


def judge_shared_conform(needs: dict) -> list[str]:
    """Judge the shared ci-core protocol_conformance job (rco conform).

    The job is not planned through ci/gate.toml: caller repos may still plan
    and run their own protocol_conformance job, and the plan is shared with
    their caller gate. core_gate judges the shared job directly instead. It
    runs whenever select succeeded and pre-CI passed, and skips itself
    internally when the repo has no conformance.toml, so it must be success
    then. When select failed or pre-CI failed, a skipped job is expected and
    the gate is already red for that earlier failure.
    """
    if SHARED_CONFORM_JOB not in needs:
        return []
    got = (needs.get(SHARED_CONFORM_JOB) or {}).get("result")
    if got == "success":
        return []
    sel = (needs.get("select") or {}).get("result")
    hyg = (needs.get("hygiene") or {}).get("result")
    hid = (needs.get("hidden_code") or {}).get("result")
    pre_ok = sel == "success" and hyg in ("success", "skipped") and hid in ("success", "skipped")
    if got == "skipped" and not pre_ok:
        return []
    return [f"{SHARED_CONFORM_JOB} is {got}, expected success"]


def _write_outputs(pairs: list[tuple[str, str]]) -> None:
    out = os.environ.get("GITHUB_OUTPUT", "")
    for name, value in pairs:
        line = f"{name}={value}"
        print(line)
        if out:
            with open(out, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")


def main(argv: list[str]) -> int:
    args = argv[1:]
    root = Path(".")
    if "--root" in args:
        i = args.index("--root")
        try:
            root = Path(args[i + 1])
        except IndexError:
            print("usage: gate_plan.py [--root DIR] select|plan|judge", file=sys.stderr)
            return 2
        del args[i:i + 2]
    gate_config = CONFIG_REL
    if "--gate-config" in args:
        i = args.index("--gate-config")
        try:
            gate_config = args[i + 1]
        except IndexError:
            print("usage: gate_plan.py [--root DIR] [--gate-config PATH] select|scope|plan|judge", file=sys.stderr)
            return 2
        del args[i:i + 2]
    cmd = args[0] if args else ""
    separate = cmd == "plan" and "--separate-pr-text" in args[1:]
    core_matrix = cmd == "plan" and "--core-matrix" in args[1:]
    core_only = cmd == "judge" and "--core-only" in args[1:]
    caller_mode = cmd == "judge" and "--caller" in args[1:]
    if cmd == "select":
        raw_changed = os.environ.get("CHANGED_FILES", "")
        changed = [p for p in args[1:] if not p.startswith("--")]
        if not changed and raw_changed:
            changed = [line.strip() for line in raw_changed.splitlines() if line.strip()]
        import change_class as cc  # noqa: E402 - sibling module

        selector = None if os.environ.get("GATE_SELECT_RCO", "1") == "0" else cc.rco_selector(root, dict(os.environ))
        res = select_for_changes(changed, root, test_selector=selector)

        files = sorted({f.strip().removeprefix("./") for f in changed if f and f.strip()})
        res = cc.apply_narrowing(res, files, root, dict(os.environ), load_select_config(root))
        res = drop_deleted_tests(res, files, root)
        print(f"change class: {res.get('change_class', 'paths')}", file=sys.stderr)
        if res.get("pin_change"):
            print(f"pin change: {res['pin_change']['reason']}", file=sys.stderr)
        _write_outputs([
            ("change_class", str(res.get("change_class", "paths"))),
            ("selected", json.dumps(res["flags"], sort_keys=True, separators=(",", ":"))),
            ("pytest_mode", res["pytest_mode"]),
            ("selected_tests", json.dumps(res["selected_tests"], separators=(",", ":"))),
            ("mapped_tests", json.dumps(res["mapped_tests"], separators=(",", ":"))),
            ("codeql_languages", json.dumps(res["codeql_languages"], separators=(",", ":"))),
            ("python_matrix_full", "true" if res.get("python_matrix_full") else "false"),
        ])
        return 0
    if cmd == "scope":
        mode = compute_scope_mode(dict(os.environ), os.environ.get("PYTEST_MODE", ""))
        _write_outputs([("scope_mode", mode)])
        return 0
    if cmd == "plan":
        flags = json.loads(os.environ.get("SELECTED") or "{}")
        jobs = plan(flags, dict(os.environ), load_config(root, gate_config), core_matrix=core_matrix)
        if separate:
            jobs = [job for job in jobs if job != "pr_text"]
        import change_class as cc  # noqa: E402 - sibling module

        jobs = cc.drop_empty_os_jobs(jobs, dict(os.environ))
        _write_outputs([("plan", json.dumps(jobs, separators=(",", ":")))])
        return 0
    if cmd == "judge":
        needs = json.loads(os.environ.get("NEEDS") or "{}")
        all_needs = needs
        raw = os.environ.get("PLAN") or ""
        try:
            planned = json.loads(raw) if raw else None
        except ValueError:
            planned = None
        if caller_mode:
            probs = judge_caller(needs, planned, os.environ.get("CORE_OK", ""))
            print("plan:", raw or "(none)")
            for job, info in sorted(needs.items()):
                print(f"  {job}: {(info or {}).get('result')}")
            for p in probs:
                print("::error::" + p)
            print("ci_gate:", "RED" if probs else "GREEN")
            return 1 if probs else 0
        if core_only and planned is not None:
            import change_class as cc  # noqa: E402 - sibling module

            # Keep every planned CORE_JOBS entry so unimplemented core jobs
            # (such as pytest_macos or pytest_linux_arm64) fail closed in judge()
            # instead of vanishing silently; only non-core custom jobs are left
            # to the caller's ci_gate.
            effective_planned = [j for j in planned if j in cc.CORE_JOBS]
            # The shared protocol_conformance job is judged by
            # judge_shared_conform below, not against the plan: caller repos
            # may still plan their own job of that name.
            if SHARED_CONFORM_JOB in needs:
                needs = {k: v for k, v in needs.items() if k != SHARED_CONFORM_JOB}
        else:
            effective_planned = planned
        reused, reuse_probs = verify_reuse(needs, effective_planned, dict(os.environ))
        probs = judge(needs, effective_planned, reused) + reuse_probs
        if core_only:
            probs += judge_shared_conform(all_needs)
        print("plan:", raw or "(none)")
        for job, info in sorted(needs.items()):
            note = " (passed earlier on the same fingerprint)" if job in reused else ""
            print(f"  {job}: {(info or {}).get('result')}{note}")
        for p in probs:
            print("::error::" + p)
        label = "core_gate" if core_only else "ci_gate"
        print(f"{label}:", "RED" if probs else "GREEN")
        return 1 if probs else 0
    print("usage: gate_plan.py [--root DIR] select|plan|judge", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

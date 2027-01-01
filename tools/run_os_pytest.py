"""Shared OS-specific pytest selector and runner for si4ai/.github/pytest_os.yml.

two modes, both driven from the single shared script checked out by pytest_os.yml:

  --select           fast Linux pre-check job. Calls `rco tests --os <os>`
                     (intersected with BASE..HEAD on PR / merge_group / push,
                     or at HEAD on manual dispatch / tag / force_full) for each
                     enabled target (windows, macos, linux_arm64), writes
                     run_<target>, mode_<target>, and tests_<target> to
                     GITHUB_OUTPUT, and writes a markdown table to
                     GITHUB_STEP_SUMMARY. An empty selection sets run_<target>
                     to false so that OS runner never spins up. Any rco error
                     fails closed (mode=all, run=true).

  --run --os <os>    runs inside each OS runner job using the mode and selected
                     test list from the select job, passing optional pytest
                     args and setting PYTHONUTF8=0 on the pytest subprocess
                     when requested (to surface cp1252 issues on Windows).
"""
from __future__ import annotations

import argparse
import json
import re
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Callable

ZERO_SHA = "0" * 40
MAX_TESTS_JSON_BYTES = 65536

TARGETS: tuple[tuple[str, str], ...] = (
    ("windows", "windows"),
    ("macos", "macos"),
    ("linux_arm64", "linux"),
)


def parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def range_from_env(env: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    """Return (base, head) for diff-scoped selection, or (None, None) for HEAD."""
    e = os.environ if env is None else env
    if parse_bool(e.get("FORCE_FULL"), default=False):
        return None, None
    event = (e.get("EVENT_NAME") or "").strip()
    if event in {"pull_request", "pull_request_target"}:
        base, head = (e.get("PR_BASE") or "").strip(), (e.get("PR_HEAD") or "").strip()
    elif event == "merge_group":
        base, head = (e.get("MQ_BASE") or "").strip(), (e.get("MQ_HEAD") or "").strip()
    elif event == "push":
        base, head = (e.get("PUSH_BEFORE") or "").strip(), (e.get("PUSH_AFTER") or "").strip()
    else:
        return None, None
    if not base or not head or base == ZERO_SHA or head == ZERO_SHA:
        return None, None
    return base, head


def _is_pytest_target(entry: str) -> bool:
    return entry.split("::", 1)[0].endswith(".py")


def load_os_report(
    os_name: str,
    repo: Path,
    *,
    rco_python: str = sys.executable,
    base: str | None = None,
    head: str | None = None,
) -> tuple[dict | None, str]:
    """Run `rco tests --os OS` in repo. On error return (None, reason)."""
    cmd = [rco_python, "-m", "rco", "tests", "--os", os_name, "--format", "json", "--repo", str(repo)]
    if base and head:
        cmd.extend([base, head])
    proc = subprocess.run(cmd, cwd=repo, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        last = err.splitlines()[-1]
        return None, f"rco tests --os {os_name} failed ({last}); running every test"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"rco tests --os {os_name} wrote invalid json ({exc}); running every test"
    if not isinstance(data, dict):
        return None, f"rco tests --os {os_name} returned a non-object; running every test"
    return data, ""


def decide_os(report: dict, os_name: str) -> tuple[str, list[str], str]:
    """Return (mode, tests, reason) for an OS selection.

    mode is one of "none", "tests", or "all".
    An empty list under select="tests" or select="none" returns "none" (skip runner).
    unknown select values fail closed to "all".
    """
    select = report.get("select")
    if select == "all":
        return "all", [], f"rco tests --os {os_name} selected every test"
    if select not in {"tests", "none"}:
        return (
            "all",
            [],
            f"rco tests --os {os_name} returned unknown select {select!r}; running every test",
        )
    raw = report.get("nodes") or report.get("tests") or []
    entries = [str(t) for t in raw if t]
    runnable = [t for t in entries if _is_pytest_target(t)]
    if select == "none" or not runnable:
        return "none", [], f"rco tests --os {os_name} selected no tests; skipping runner"
    if len(json.dumps(runnable).encode("utf-8")) > MAX_TESTS_JSON_BYTES:
        return (
            "all",
            [],
            f"rco tests --os {os_name} selected {len(runnable)} entries (output limit); running every test",
        )
    return "tests", runnable, f"rco tests --os {os_name} selected {len(runnable)} test target(s)"


def select_targets(
    repo: Path,
    *,
    env: dict[str, str] | None = None,
    loader: Callable[..., tuple[dict | None, str]] = load_os_report,
) -> dict[str, dict[str, object]]:
    """compute run/mode/tests/reason for every target OS."""
    e = os.environ if env is None else env
    use_rco = parse_bool(e.get("USE_RCO_OS"), default=True)
    rco_python = (e.get("RCO_PYTHON") or "").strip() or sys.executable
    base, head = range_from_env(e)
    scope = f"{base[:12]}..{head[:12]}" if (base and head) else "HEAD"

    results: dict[str, dict[str, object]] = {}
    for target, os_name in TARGETS:
        enabled = parse_bool(e.get(f"RUN_{target.upper()}"), default=True)
        if not enabled:
            results[target] = {
                "run": False,
                "mode": "none",
                "tests": [],
                "reason": f"{target} disabled by workflow input",
                "scope": scope,
            }
            continue
        if not use_rco:
            results[target] = {
                "run": True,
                "mode": "all",
                "tests": [],
                "reason": "use_rco_os=false; running every test",
                "scope": scope,
            }
            continue
        report, error = loader(os_name, repo, rco_python=rco_python, base=base, head=head)
        if report is None:
            mode, tests, reason = "all", [], error
        else:
            mode, tests, reason = decide_os(report, os_name)
        results[target] = {
            "run": mode != "none",
            "mode": mode,
            "tests": tests,
            "reason": reason,
            "scope": scope,
        }
    return results


def write_github_output(results: dict[str, dict[str, object]], output_path: str) -> None:
    if not output_path:
        return
    lines: list[str] = []
    for target, info in results.items():
        run_flag = "true" if info["run"] else "false"
        mode = str(info["mode"])
        tests_json = json.dumps(info["tests"], separators=(",", ":"))
        lines.append(f"run_{target}={run_flag}")
        lines.append(f"mode_{target}={mode}")
        lines.append(f"tests_{target}={tests_json}")
    with open(output_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def write_select_summary(results: dict[str, dict[str, object]], summary_path: str) -> None:
    if not summary_path:
        return
    lines = [
        "### OS pytest selection",
        "",
        "| target | run | mode | count | scope | reason |",
        "| :--- | :--- | :--- | ---: | :--- | :--- |",
    ]
    for target, info in results.items():
        tests = info["tests"]
        count = len(tests) if isinstance(tests, list) else 0
        run_s = "true" if info["run"] else "false"
        lines.append(
            f"| `{target}` | `{run_s}` | `{info['mode']}` "
            f"| {count} | `{info['scope']}` | {info['reason']} |"
        )
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def write_run_summary(
    os_name: str,
    mode: str,
    tests: list[str],
    pytest_args: list[str],
    pythonutf8_zero: bool,
    summary_path: str,
) -> None:
    if not summary_path:
        return
    args_s = " ".join(pytest_args) or "(none)"
    utf8_s = "true" if pythonutf8_zero else "false"
    lines = [
        f"### pytest ({os_name})",
        "",
        f"- mode: `{mode}`",
        f"- selected targets: {len(tests)}",
        f"- pytest args: `{args_s}`",
        f"- PYTHONUTF8=0: `{utf8_s}`",
        "",
    ]
    if tests:
        lines.append("<details><summary>selected targets</summary>")
        lines.append("")
        lines.extend(f"- `{t}`" for t in tests[:200])
        if len(tests) > 200:
            lines.append(f"- ... ({len(tests) - 200} more)")
        lines.append("")
        lines.append("</details>")
        lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def run_pytest(
    os_name: str,
    repo: Path,
    *,
    mode: str,
    tests: list[str],
    pytest_args: list[str],
    pythonutf8_zero: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Invoke pytest for the selected mode and targets."""
    if mode == "none" or (mode == "tests" and not tests):
        print(f"run_os_pytest ({os_name}): no tests selected; skipping pytest")
        return 0
    cmd = [sys.executable, "-m", "pytest", *pytest_args]
    if mode == "tests":
        cmd.extend(tests)
    env = os.environ.copy()
    if pythonutf8_zero:
        env["PYTHONUTF8"] = "0"
    print(f"run_os_pytest ({os_name}): running {' '.join(cmd)}")
    proc = runner(cmd, cwd=repo, env=env, check=False)
    return int(proc.returncode)



OS_JOB_NAMES: tuple[str, ...] = ("pytest_windows", "pytest_macos", "pytest_linux_arm64")


def judge_os_jobs(
    needs: dict[str, dict[str, object]],
    *,
    defer_unavailable: bool = True,
) -> tuple[list[str], list[str], list[tuple[str, str, str]]]:
    """Judge OS runner jobs, distinguishing runner-unavailable from real test failures.

    Returns (errors, notices, rows) where each row is (job, status, detail).
    - If a runner started (outputs.started == 'true') and pytest failed, it is
      ALWAYS an error (never deferred).
    - If a runner never started (queue timeout / runner unavailable before
      mark_started ran) and defer_unavailable is True, emit a notice and defer
      to the off-peak schedule without failing the gate.
    - If defer_unavailable is False (off-peak nightly or strict manual run),
      runner unavailability is an error so it is surfaced loudly.
    """
    errors: list[str] = []
    notices: list[str] = []
    rows: list[tuple[str, str, str]] = []

    sel = needs.get("select") or {}
    sel_res = str(sel.get("result") or "")
    preselected = parse_bool(os.environ.get("PRESELECTED"), default=False)
    if sel_res and sel_res != "success" and not (preselected and sel_res == "skipped"):
        errors.append(f"select job did not succeed: {sel_res}")

    for job in OS_JOB_NAMES:
        if job not in needs:
            continue
        info = needs.get(job) or {}
        res = str(info.get("result") or "")
        outputs = info.get("outputs") if isinstance(info.get("outputs"), dict) else {}
        started = parse_bool(str(outputs.get("started") or ""), default=False)
        test_outcome = str(outputs.get("test_outcome") or "").strip()

        if res == "skipped":
            rows.append((job, "skipped", "0 OS-relevant tests selected or disabled"))
            continue
        if started and test_outcome == "success" and res == "success":
            rows.append((job, "passed", "runner started and pytest passed"))
            continue
        if started and test_outcome and test_outcome != "success":
            msg = f"{job}: runner started and pytest failed (outcome={test_outcome})"
            errors.append(msg)
            rows.append((job, "failed", msg))
            continue
        if not started:
            if defer_unavailable:
                msg = (
                    f"{job}: runner unavailable or timed out before start "
                    f"(result={res or 'unknown'}); deferred to off-peak OS schedule"
                )
                notices.append(msg)
                rows.append((job, "deferred", "runner unavailable -> deferred to off-peak"))
            else:
                msg = (
                    f"{job}: runner unavailable or did not start "
                    f"(result={res or 'unknown'}) and defer_unavailable=false"
                )
                errors.append(msg)
                rows.append((job, "failed", msg))
            continue
        if res != "success":
            msg = f"{job}: job finished with result={res}"
            errors.append(msg)
            rows.append((job, "failed", msg))
        else:
            rows.append((job, "passed", "runner started and succeeded"))

    return errors, notices, rows


OS_LEG_PREFIX: dict[str, str] = {
    "pytest_windows": "windows",
    "pytest_macos": "macos",
    "pytest_linux_arm64": "linux_arm64",
}


def expected_python_versions(raw: str | None) -> list[str]:
    """matrix Python versions from the python_versions input (JSON array)."""
    try:
        data = json.loads(raw or "")
    except ValueError:
        data = None
    if isinstance(data, list):
        out = [str(v).strip() for v in data if str(v).strip()]
        if out:
            return out
    return ["3.10", "3.13"]


LEG_RECORD_RE = re.compile(r"^(?P<leg>.+?)(?:\.a(?P<attempt>[0-9]+))?\.(?P<kind>started|outcome)$")


def load_leg_records(legs_dir: str | Path) -> dict[str, dict[str, str]]:
    """leg key (`<os>-<python-version>`) -> {started, outcome} from per-leg artifacts.

    Each matrix leg uploads `os-leg-<leg>-started` when its runner starts and
    `os-leg-<leg>-outcome` with the pytest step outcome when it finishes. Job
    outputs of a matrix job only keep the last leg that finished, so they can
    hide a failed leg behind a later passing one; these files cannot.

    Artifact and file names carry the run attempt (`-a<N>` / `.a<N>.`), because
    a failed-only rerun keeps the earlier attempt's artifacts in the same run
    and download-artifact fetches every match. For each leg only the records
    from its newest attempt count, so a stale attempt-1 `outcome=cancelled`
    never overrides the rerun's result, while legs that passed on an earlier
    attempt and were not rerun keep their own newest record. Files without an
    attempt marker (older runs) count as attempt 1.
    """
    found: dict[str, dict[int, dict[str, str]]] = {}
    root = Path(legs_dir)
    if not root.is_dir():
        return {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        m = LEG_RECORD_RE.match(p.name)
        if not m:
            continue
        leg = m.group("leg")
        attempt = int(m.group("attempt") or "1")
        rec = found.setdefault(leg, {}).setdefault(attempt, {"started": "", "outcome": ""})
        if m.group("kind") == "started":
            rec["started"] = "true"
        else:
            outcome = ""
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("outcome="):
                    outcome = line.split("=", 1)[1].strip()
            rec["outcome"] = outcome or "unknown"
    records: dict[str, dict[str, str]] = {}
    for leg, by_attempt in found.items():
        records[leg] = by_attempt[max(by_attempt)]
    return records


def dl_failed_or_missing_on_success(dl: str, res: str) -> bool:
    return bool(dl and dl not in ("success", "skipped"))


def judge_os_legs(
    needs: dict[str, dict[str, object]],
    legs: dict[str, dict[str, str]],
    python_versions: list[str],
    *,
    defer_unavailable: bool = True,
    download_outcome: str = "",
) -> tuple[list[str], list[str], list[tuple[str, str, str]]]:
    """Judge each matrix leg on its own record.

    - A leg that started and whose pytest outcome is not success is an error.
    - A leg that started but recorded no outcome is an error (it died mid-run).
    - A leg that never started is deferred only when defer_unavailable is true.
    - A job that is not success while every expected leg passed is an error.
    """
    errors: list[str] = []
    notices: list[str] = []
    rows: list[tuple[str, str, str]] = []

    sel = needs.get("select") or {}
    sel_res = str(sel.get("result") or "")
    preselected = parse_bool(os.environ.get("PRESELECTED"), default=False)
    if sel_res and sel_res != "success" and not (preselected and sel_res == "skipped"):
        errors.append(f"select job did not succeed: {sel_res}")

    dl = (download_outcome or "").strip().lower()
    if dl and dl not in ("success", "skipped"):
        msg = f"download per-leg OS status did not succeed (outcome={dl}); refusing to trust missing leg records"
        errors.append(msg)
        rows.append(("download_legs", "failed", msg))

    for job in OS_JOB_NAMES:
        if job not in needs:
            continue
        info = needs.get(job) or {}
        res = str(info.get("result") or "")
        if res == "skipped":
            rows.append((job, "skipped", "0 OS-relevant tests selected or disabled"))
            continue
        prefix = OS_LEG_PREFIX[job]
        expected = [f"{prefix}-{v}" for v in python_versions]
        # legs recorded under this OS that were not expected still count.
        extra = sorted(k for k in legs if k.startswith(prefix + "-") and k not in expected)
        failed = False
        unstarted: list[str] = []
        for leg in expected + extra:
            rec = legs.get(leg)
            started = bool(rec) and parse_bool(rec.get("started") or "", default=False)
            outcome = (rec or {}).get("outcome", "")
            if started and outcome == "success":
                rows.append((leg, "passed", "leg started and pytest passed"))
            elif started:
                failed = True
                msg = f"{leg}: leg started and pytest did not pass (outcome={outcome or 'none recorded'})"
                errors.append(msg)
                rows.append((leg, "failed", msg))
            elif outcome:
                failed = True
                msg = f"{leg}: leg recorded outcome={outcome} without a start marker"
                errors.append(msg)
                rows.append((leg, "failed", msg))
            else:
                unstarted.append(leg)
        if failed:
            continue
        if unstarted:
            names = ", ".join(unstarted)
            outputs = info.get("outputs") if isinstance(info.get("outputs"), dict) else {}
            job_started = parse_bool(str(outputs.get("started") or ""), default=False)
            # A job that failed, or whose runner started, but left no record for a
            # leg is not "runner unavailable": fail closed even when the download
            # succeeded and defer_unavailable is true. Only a leg that never
            # started (cancelled / queued out before start) may defer.
            lost_records = res == "failure" or job_started
            if defer_unavailable and not lost_records and not dl_failed_or_missing_on_success(dl, res):
                msg = f"{job}: leg(s) never started ({names}; result={res or 'unknown'}); deferred to off-peak OS schedule"
                notices.append(msg)
                rows.append((job, "deferred", f"never started: {names}"))
            else:
                why = f"download_outcome={dl}" if (dl and dl not in ("success", "skipped")) else (
                    f"result={res or 'unknown'}, started={str(job_started).lower()}, missing leg records"
                    if (defer_unavailable and lost_records) else "defer_unavailable=false"
                )
                msg = f"{job}: leg(s) missing records ({names}; {why})"
                errors.append(msg)
                rows.append((job, "failed", msg))
            continue
        if res != "success":
            msg = f"{job}: every leg passed but the job finished with result={res}"
            errors.append(msg)
            rows.append((job, "failed", msg))
        else:
            rows.append((job, "passed", "every matrix leg started and passed"))
    return errors, notices, rows


def write_judge_summary(rows: list[tuple[str, str, str]], summary_path: str) -> None:
    if not summary_path:
        return
    lines = [
        "### OS pytest gate",
        "",
        "| job | status | detail |",
        "| :--- | :--- | :--- |",
    ]
    for job, status, detail in rows:
        lines.append(f"| `{job}` | `{status}` | {detail} |")
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="shared os pytest selector and runner")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--select", action="store_true", help="select tests per target os")
    group.add_argument("--run", action="store_true", help="run pytest for one target os")
    group.add_argument("--judge", action="store_true", help="judge os pytest legs and gate status")
    parser.add_argument("--os", dest="os_name", choices=("windows", "macos", "linux"))
    parser.add_argument("--repo", default=".", help="repository root (default: .)")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()

    if args.judge:
        raw_needs = os.environ.get("NEEDS_JSON") or "{}"
        try:
            needs = json.loads(raw_needs)
            if not isinstance(needs, dict):
                raise ValueError("NEEDS_JSON must be a JSON object")
        except ValueError as exc:
            print(f"::error::invalid NEEDS_JSON: {exc}")
            return 1
        defer = parse_bool(os.environ.get("DEFER_UNAVAILABLE"), default=True)
        legs_dir = (os.environ.get("LEGS_DIR") or "").strip()
        if legs_dir:
            errors, notices, rows = judge_os_legs(
                needs,
                load_leg_records(legs_dir),
                expected_python_versions(os.environ.get("PYTHON_VERSIONS")),
                defer_unavailable=defer,
                download_outcome=os.environ.get("DOWNLOAD_LEGS_OUTCOME", ""),
            )
        else:
            errors, notices, rows = judge_os_jobs(needs, defer_unavailable=defer)
        write_judge_summary(rows, os.environ.get("GITHUB_STEP_SUMMARY", ""))
        for n in notices:
            print(f"::notice::{n}")
        for e in errors:
            print(f"::error::{e}")
        print("os_gate:", "RED" if errors else "GREEN")
        return 1 if errors else 0
    if args.select:
        results = select_targets(repo)
        for target, info in results.items():
            print(f"select[{target}]: run={info['run']} mode={info['mode']} ({info['reason']})")
        write_github_output(results, os.environ.get("GITHUB_OUTPUT", ""))
        write_select_summary(results, os.environ.get("GITHUB_STEP_SUMMARY", ""))
        return 0

    if not args.os_name:
        parser.error("--run requires --os")
    mode = (os.environ.get("MODE") or "all").strip()
    raw_tests = (os.environ.get("SELECTED_TESTS_JSON") or "[]").strip()
    try:
        parsed = json.loads(raw_tests)
        tests = [str(t) for t in parsed if t] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        mode, tests = "all", []
    pytest_args = shlex.split(os.environ.get("PYTEST_ARGS") or "")
    pythonutf8_zero = parse_bool(os.environ.get("PYTHONUTF8_ZERO"), default=False)
    write_run_summary(
        args.os_name,
        mode,
        tests,
        pytest_args,
        pythonutf8_zero,
        os.environ.get("GITHUB_STEP_SUMMARY", ""),
    )
    return run_pytest(
        args.os_name,
        repo,
        mode=mode,
        tests=tests,
        pytest_args=pytest_args,
        pythonutf8_zero=pythonutf8_zero,
    )


if __name__ == "__main__":
    raise SystemExit(main())

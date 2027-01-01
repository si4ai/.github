#!/usr/bin/env python3
"""check_drift: deterministic CI workflow drift check against si4ai/.github ci-core.yml.

Verifies that a product repository's .github/workflows/ci.yml stays aligned
with the shared ci-core.yml contract:
  1. .github/workflows/ci.yml calls si4ai/.github/.github/workflows/ci-core.yml@<40-char-sha>.
  2. All si4ai/.github pins across .github/workflows/*.yml match one single 40-char SHA.
  3. No copy-pasted common jobs (select, reuse, pytest*, codeql_*, pack, hygiene,
     hidden_code, actionlint, validator) and no banned legacy jobs (local package,
     blocking macOS job, or edited trigger when pr_text.yml is present).
  4. Every custom repo-specific job in ci.yml matches ci/gate.toml and is wired
     into ci_gate.needs.
  5. A separate pr_text.yml calls the shared PR text workflow.
  6. A separate daily off-peak pytest-os.yml (or migrated macos-check.yml) runs
     both macOS and Linux ARM64 and supports manual workflow_dispatch.

Standard library only. Defaults to compact Markdown; pass --json or --format json
for machine-readable output.

Exit codes:
  0  clean (no drift findings)
  1  drift findings detected
  2  invalid arguments or missing root directory
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import sys as _sys
from pathlib import Path as _Path
_tools_dir = str(_Path(__file__).resolve().parent)
if _tools_dir not in _sys.path:
    _sys.path.insert(0, _tools_dir)
import _toml_compat as tomllib  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_class as cc  # noqa: E402
import check_pins  # noqa: E402

CORE_USES_RE = re.compile(
    r"^si4ai/\.github/\.github/workflows/ci-core\.yml@([0-9a-f]{40})$"
)
CORE_USES_ANY_RE = re.compile(
    r"^si4ai/\.github/\.github/workflows/ci-core\.yml(?:@(\S+))?$"
)
TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):(?:\s*(.*))?$")
JOB_KEY_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
JOB_PROP_RE = re.compile(r"^    ([A-Za-z0-9_-]+):(?:\s*(.*))?$")
LIST_ITEM_RE = re.compile(r"^\s+-\s+(.+?)\s*$")
BANNED_LOCAL_JOBS = frozenset({"package"})
GATE_TOML_IGNORED = cc.CORE_JOBS | frozenset({"pr_text"})


def _strip_comment(raw: str) -> str:
    s = raw.strip()
    if " #" in s:
        s = s.split(" #", 1)[0].strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    return s.strip()


def _parse_inline_list(raw: str) -> list[str]:
    s = _strip_comment(raw)
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_strip_comment(part) for part in inner.split(",") if _strip_comment(part)]
    return [s] if s else []


def parse_ci_workflow(text: str) -> dict[str, Any]:
    """Minimal indentation-aware parser for .github/workflows/ci.yml."""
    lines = text.splitlines()
    jobs: dict[str, dict[str, Any]] = {}
    pr_types: list[str] = []

    section = ""
    in_pr = False
    in_pr_types = False
    current_job = ""
    in_needs = False
    in_with = False

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if not line.startswith(" "):
            m = TOP_KEY_RE.match(line)
            section = m.group(1) if m else ""
            in_pr = False
            in_pr_types = False
            current_job = ""
            in_needs = False
            in_with = False
            continue

        if section == "on":
            if re.match(r"^  pull_request:\s*(?:#.*)?$", line):
                in_pr = True
                in_pr_types = False
                continue
            if re.match(r"^  [A-Za-z0-9_-]+:", line):
                in_pr = False
                in_pr_types = False
                continue
            if in_pr:
                m_types = re.match(r"^    types:\s*(.*)$", line)
                if m_types:
                    val = m_types.group(1).strip()
                    if val:
                        pr_types.extend(_parse_inline_list(val))
                        in_pr_types = False
                    else:
                        in_pr_types = True
                    continue
                if in_pr_types:
                    m_item = LIST_ITEM_RE.match(line)
                    if m_item and line.startswith("      -"):
                        pr_types.append(_strip_comment(m_item.group(1)))
                    else:
                        in_pr_types = False
            continue

        if section == "jobs":
            m_job = JOB_KEY_RE.match(line)
            if m_job:
                current_job = m_job.group(1)
                jobs[current_job] = {"uses": "", "runs_on": "", "needs": [], "with": {}}
                in_needs = False
                in_with = False
                continue
            if not current_job:
                continue
            m_prop = JOB_PROP_RE.match(line)
            if m_prop:
                key, val = m_prop.group(1), (m_prop.group(2) or "").strip()
                in_needs = False
                in_with = False
                if key == "uses":
                    jobs[current_job]["uses"] = _strip_comment(val)
                elif key == "runs-on":
                    jobs[current_job]["runs_on"] = _strip_comment(val)
                elif key == "needs":
                    if val:
                        jobs[current_job]["needs"].extend(_parse_inline_list(val))
                    else:
                        in_needs = True
                elif key == "with":
                    in_with = True
                continue
            if in_needs and line.startswith("      -"):
                m_item = LIST_ITEM_RE.match(line)
                if m_item:
                    jobs[current_job]["needs"].append(_strip_comment(m_item.group(1)))
            elif in_with and line.startswith("      "):
                m_kv = re.match(r"^      ([A-Za-z0-9_-]+):(?:s*(.*))?$", line)
                if m_kv:
                    jobs[current_job]["with"][m_kv.group(1)] = _strip_comment(m_kv.group(2) or "")
            elif not line.startswith("      "):
                in_needs = False
                in_with = False

    return {"jobs": jobs, "pr_types": pr_types}


def declared_gate_jobs(root: Path) -> tuple[set[str], list[str]]:
    """Return (all job names declared in ci/gate.toml, problems)."""
    gate_path = root / "ci" / "gate.toml"
    if not gate_path.is_file():
        return set(), ["ci/gate.toml is missing"]
    try:
        cfg = tomllib.loads(gate_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return set(), [f"ci/gate.toml could not be parsed: {exc}"]
    names: set[str] = set()
    for key in ("always", "flagged", "into_main", "into_release", "tag", "python_matrix"):
        names.update(str(j) for j in (cfg.get(key) or ()))
    for key in ("flag_events",):
        names.update(str(j) for j in (cfg.get(key) or {}).keys())
    for ev_jobs in (cfg.get("event_jobs") or {}).values():
        names.update(str(j) for j in (ev_jobs or ()))
    fold = cfg.get("fold") or {}
    if isinstance(fold, dict):
        if fold.get("job"):
            names.add(str(fold["job"]))
        names.update(str(j) for j in (fold.get("jobs") or ()))
    return names, []


DAILY_OS_WORKFLOWS = ("pytest-os.yml", "macos-check.yml")
_MAP_KEY_RE = re.compile(
    r"""^\s*(['"]?)([A-Za-z0-9_-]+)\1\s*:(?:[ \t]+(.*)|[ \t]*)$"""
)
_CRON_RE = re.compile(r"^\s*(?:-\s*)?cron:\s*(.*?)\s*$")


def _mapping(lines: list[str]) -> dict[str, tuple[str, list[str]]]:
    """Read one indentation level of a block mapping, including same-indent lists."""
    clean = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    result: dict[str, tuple[str, list[str]]] = {}
    if not clean:
        return result

    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    base = indent(clean[0])
    current = ""
    for line in clean:
        if indent(line) == base and not line.lstrip().startswith("-"):
            m = _MAP_KEY_RE.match(line)
            if m:
                current = m.group(2)
                result[current] = (_strip_comment(m.group(3) or ""), [])
            else:
                current = ""
        elif current:
            result[current][1].append(line)
    return result


def _shared_job(uses: str, workflow: str) -> bool:
    return bool(
        re.fullmatch(
            r"si4ai/\.github/\.github/workflows/" + re.escape(workflow) + r"(?:@\S+)?",
            uses,
        )
    )


def _triggers(top: dict[str, tuple[str, list[str]]]) -> dict[str, tuple[str, list[str]]]:
    value, children = top.get("on", ("", []))
    if value:
        return {name: ("", []) for name in _parse_inline_list(value)}
    return _mapping(children)


def _daily_problems(filename: str, text: str) -> list[str]:
    problems: list[str] = []
    top = _mapping(text.splitlines())
    triggers = _triggers(top)
    if set(triggers) != {"schedule", "workflow_dispatch"}:
        problems.append(
            f"{filename} must trigger only on schedule and workflow_dispatch, outside the blocking pipeline"
        )

    schedule_value, schedule_lines = triggers.get("schedule", ("", []))
    crons = [
        _strip_comment(m.group(1))
        for line in schedule_lines
        if (m := _CRON_RE.match(line))
    ]
    valid_crons = bool(crons) and not schedule_value
    for cron in crons:
        fields = cron.split()
        if not (
            len(fields) == 5
            and fields[0].isascii() and fields[0].isdigit()
            and fields[1].isascii() and fields[1].isdigit()
            and 0 <= int(fields[0]) <= 59
            and 8 <= int(fields[1]) <= 12
            and fields[2:] == ["*", "*", "*"]
        ):
            valid_crons = False
    if any(re.match(r"^\s*(?:-\s*)?timezone\s*:", line) for line in schedule_lines):
        valid_crons = False
    if not valid_crons:
        problems.append(
            f"{filename} must run daily off-peak between 08:00 and 12:59 UTC "
            '(for example cron: "0 10 * * *")'
        )

    jobs = _mapping(top.get("jobs", ("", []))[1])
    callers = []
    for name, (_, lines) in jobs.items():
        props = _mapping(lines)
        if _shared_job(props.get("uses", ("", []))[0], "pytest_os.yml"):
            callers.append((name, props))
    if not callers:
        problems.append(
            f"{filename} does not call si4ai/.github/.github/workflows/pytest_os.yml@<40-char-sha>"
        )
        return problems

    dispatch = _mapping(triggers.get("workflow_dispatch", ("", []))[1])
    dispatch_inputs = _mapping(dispatch.get("inputs", ("", []))[1])
    for name, props in callers:
        uses = props["uses"][0]
        if not re.search(r"@[0-9a-f]{40}$", uses):
            problems.append(f"{filename} job {name!r} calls pytest_os.yml without a full 40-char SHA")
        if "if" in props or "needs" in props:
            problems.append(
                f"{filename} job {name!r} is conditional; remove if/needs so macOS and Linux ARM64 run directly"
            )
        args = {
            key: " ".join(value.split())
            for key, (value, _) in _mapping(props.get("with", ("", []))[1]).items()
        }
        for target in ("macos", "linux_arm64"):
            value = args.get(f"run_{target}", "true")
            standard = (
                "${{ github.event_name == 'schedule' || inputs.os == 'all' || "
                f"inputs.os == '{target}' }}}}"
            )
            if value not in ("true", standard):
                problems.append(
                    f"{filename} job {name!r} must run {target} on the daily schedule and on default manual dispatch; "
                    "copy workflow-templates/pytest-os.yml"
                )
        if args.get("preselected", "false") != "false":
            problems.append(
                f"{filename} job {name!r} must not use preselected tests; daily checks select tests at HEAD"
            )
        if args.get("force_full", "false") not in (
            "true",
            "${{ github.event_name == 'schedule' || inputs.scope == 'full' }}",
        ):
            problems.append(f"{filename} job {name!r} must use full test selection on the daily schedule")
        if "os" in dispatch_inputs:
            default = _mapping(dispatch_inputs["os"][1]).get("default", ("", []))[0]
            if default != "all":
                problems.append(f"{filename} manual os input must default to all")
    return problems


def _shared_stack_problems(root: Path, ci_jobs: dict[str, dict[str, Any]]) -> list[str]:
    """Require the decoupled PR text workflow and the daily non-blocking OS check."""
    findings: list[str] = []
    wf = root / ".github" / "workflows"

    for name, info in ci_jobs.items():
        uses = info.get("uses", "")
        if _shared_job(uses, "pytest_os.yml"):
            findings.append(
                f"ci.yml job {name!r} calls pytest_os.yml; move macOS and Linux ARM64 checks "
                "to a separate off-peak workflow outside ci_gate"
            )
        if _shared_job(uses, "pr_text.yml"):
            findings.append(
                f"ci.yml job {name!r} calls pr_text.yml; use the separate .github/workflows/pr_text.yml"
            )

    pr_message = (
        ".github/workflows/pr_text.yml must be a separate caller of "
        "si4ai/.github/.github/workflows/pr_text.yml@<40-char-sha>; copy workflow-templates/pr_text.yml"
    )
    pr_path = wf / "pr_text.yml"
    if not pr_path.is_file():
        findings.append(pr_message)
    else:
        top = _mapping(pr_path.read_text(encoding="utf-8", errors="replace").splitlines())
        jobs = _mapping(top.get("jobs", ("", []))[1])
        found = False
        for _, (_, lines) in jobs.items():
            props = _mapping(lines)
            uses = props.get("uses", ("", []))[0]
            if re.fullmatch(r"si4ai/\.github/\.github/workflows/pr_text\.yml@[0-9a-f]{40}", uses):
                if "if" not in props and "needs" not in props:
                    found = True
        if not found:
            findings.append(pr_message)

        triggers = _triggers(top)
        pr_value, pr_lines = triggers.get("pull_request", ("", []))
        types_value, types_lines = _mapping(pr_lines).get("types", ("", []))
        if types_value:
            pr_types = _parse_inline_list(types_value)
        else:
            pr_types = [
                _strip_comment(m.group(1))
                for line in types_lines
                if (m := LIST_ITEM_RE.match(line))
            ]
        required = {"opened", "synchronize", "reopened", "edited"}
        if (
            "pull_request" not in triggers or pr_value
            or not required.issubset(pr_types)
            or "merge_group" not in triggers
        ):
            findings.append(
                "pr_text.yml must listen for pull_request opened, synchronize, reopened and edited, "
                "and for merge_group"
            )

    daily_details: list[str] = []
    valid_daily = False
    for filename in DAILY_OS_WORKFLOWS:
        path = wf / filename
        if not path.is_file():
            continue
        problems = _daily_problems(filename, path.read_text(encoding="utf-8", errors="replace"))
        if not problems:
            valid_daily = True
        daily_details.extend(problems)
    if not valid_daily:
        findings.append(
            "missing daily off-peak non-blocking macOS and Linux ARM64 check; "
            "copy workflow-templates/pytest-os.yml to .github/workflows/pytest-os.yml"
        )
        findings.extend(daily_details)
    return findings


def check(root: Path) -> dict[str, Any]:
    """Run all deterministic CI drift checks on root and return a structured report."""
    findings: list[str] = []
    ci_path = root / ".github" / "workflows" / "ci.yml"
    if not ci_path.is_file():
        return {
            "ok": False,
            "root": str(root),
            "pin": "",
            "core_job": "",
            "custom_jobs": [],
            "findings": [".github/workflows/ci.yml is missing"],
        }

    # 1. Pin consistency across all workflows.
    pin_problems, pin = check_pins.check(root)
    findings.extend(pin_problems)

    # 2. Parse ci.yml.
    parsed = parse_ci_workflow(ci_path.read_text(encoding="utf-8", errors="replace"))
    jobs: dict[str, dict[str, Any]] = parsed["jobs"]
    pr_types: list[str] = parsed["pr_types"]

    # 3. Verify ci-core.yml caller job.
    core_callers: list[str] = []
    for name, info in jobs.items():
        uses = info.get("uses", "")
        if CORE_USES_ANY_RE.match(uses):
            core_callers.append(name)
            if not CORE_USES_RE.match(uses):
                findings.append(
                    f"ci.yml job {name!r} calls ci-core.yml without a full 40-char SHA: {uses}"
                )
    if not core_callers:
        findings.append(
            "ci.yml does not call si4ai/.github/.github/workflows/ci-core.yml@<40-char-sha>"
        )
    elif len(core_callers) > 1:
        findings.append(f"ci.yml calls ci-core.yml more than once: {', '.join(core_callers)}")
    core_job = core_callers[0] if len(core_callers) == 1 else ""

    # 4. PR text trigger isolation.
    pr_text_path = root / ".github" / "workflows" / "pr_text.yml"
    if pr_text_path.is_file() and "edited" in pr_types:
        findings.append(
            "ci.yml pull_request.types includes 'edited' while pr_text.yml is present; "
            "remove 'edited' so PR text edits do not cancel code CI"
        )

    # 5. Disallow copy-pasted common jobs, local package, and blocking macOS.
    custom_in_ci: set[str] = set()
    for name, info in jobs.items():
        if name in (core_job, "ci_gate"):
            continue
        runs_on = (info.get("runs_on") or "").lower()
        if name in BANNED_LOCAL_JOBS:
            findings.append(
                f"ci.yml defines banned duplicate job {name!r} (covered by shared pack in ci-core.yml)"
            )
            continue
        if (
            "arm64" in name.lower() or "aarch64" in name.lower()
            or "arm64" in runs_on or "aarch64" in runs_on or runs_on.endswith("-arm")
        ):
            findings.append(
                f"ci.yml defines blocking Linux ARM64 job {name!r}; move ARM64 checks to off-peak workflow outside ci_gate"
            )
            continue
        if "macos" in name.lower() or runs_on.startswith("macos"):
            findings.append(
                f"ci.yml defines blocking macOS job {name!r}; move macOS checks to off-peak workflow outside ci_gate"
            )
            continue
        if name in cc.CORE_JOBS:
            findings.append(
                f"ci.yml copy-pastes core job {name!r}; remove it so ci-core.yml owns all common jobs"
            )
            continue
        custom_in_ci.add(name)

    # 5b. Opting out of shared Linux pytest requires at least one custom test job.
    if core_job:
        core_with = jobs.get(core_job, {}).get("with") or {}
        if str(core_with.get("run_pytest", "")).strip().lower() == "false":
            has_custom_tests = any(
                "pytest" in j.lower() or "test" in j.lower() for j in custom_in_ci
            )
            if not has_custom_tests:
                findings.append(
                    "ci.yml sets run_pytest: false on ci-core.yml but defines no custom test job"
                )

    # 6. ci_gate wiring.
    gate_job = jobs.get("ci_gate")
    gate_needs: set[str] = set()
    if gate_job is None:
        findings.append("ci.yml is missing required ci_gate job")
    else:
        gate_needs = set(gate_job.get("needs") or ())
        if core_job and core_job not in gate_needs:
            findings.append(f"ci_gate.needs is missing the ci-core caller job {core_job!r}")
        for custom in sorted(custom_in_ci):
            if custom not in gate_needs:
                findings.append(f"custom job {custom!r} in ci.yml is not wired into ci_gate.needs")

    # 7. Custom jobs match ci/gate.toml.
    gate_jobs, gate_probs = declared_gate_jobs(root)
    findings.extend(gate_probs)
    if not gate_probs:
        for unimpl in sorted((gate_jobs & cc.CORE_JOBS) - cc.CORE_IMPLEMENTED_JOBS):
            findings.append(
                f"core job {unimpl!r} is declared in ci/gate.toml but not implemented by ci-core.yml"
            )
        custom_in_toml = gate_jobs - GATE_TOML_IGNORED
        for extra in sorted(custom_in_ci - custom_in_toml):
            findings.append(
                f"custom job {extra!r} is defined in ci.yml but not declared in ci/gate.toml"
            )
        for missing in sorted(custom_in_toml - custom_in_ci):
            findings.append(
                f"custom job {missing!r} is declared in ci/gate.toml but missing from ci.yml"
            )
            if gate_job is not None and missing not in gate_needs:
                findings.append(
                    f"custom job {missing!r} from ci/gate.toml is not in ci_gate.needs"
                )

    # 8. Every product repo inherits the full shared stack.
    findings.extend(_shared_stack_problems(root, jobs))

    return {
        "ok": not findings,
        "root": str(root),
        "pin": pin,
        "core_job": core_job,
        "custom_jobs": sorted(custom_in_ci),
        "findings": findings,
    }


def format_markdown(report: dict[str, Any]) -> str:
    status = "GREEN" if report["ok"] else "RED"
    pin = report["pin"][:12] if report["pin"] else "(none)"
    custom = ", ".join(report["custom_jobs"]) if report["custom_jobs"] else "none"
    lines = [
        f"## CI drift check: {status}",
        f"- **Pin:** `{pin}`",
        f"- **Core caller job:** `{report['core_job'] or 'missing'}`",
        f"- **custom repo jobs:** {custom}",
        f"- **Findings:** {len(report['findings'])}",
    ]
    for f in report["findings"]:
        lines.append(f"  - {f}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="si4ai ci check-drift",
        description="Deterministic CI drift check against si4ai/.github ci-core.yml.",
        epilog=(
            "examples:\n"
            "  si4ai ci check-drift\n"
            "  si4ai ci check-drift --root /path/to/repo --json\n"
            "Exit codes: 0 = GREEN, 1 = RED (drift findings), 2 = usage error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--root", default=".", help="repository root to check (default: .)")
    p.add_argument(
        "--format",
        choices=("md", "json"),
        default="md",
        help="output format: compact Markdown (default) or json",
    )
    p.add_argument("--json", action="store_true", help="shorthand for --format json")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"check_drift: root {args.root!r} is not a directory", file=sys.stderr)
        return 2
    report = check(root)
    fmt = "json" if args.json else args.format
    if fmt == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_markdown(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

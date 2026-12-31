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
                jobs[current_job] = {"uses": "", "runs_on": "", "needs": []}
                in_needs = False
                continue
            if not current_job:
                continue
            m_prop = JOB_PROP_RE.match(line)
            if m_prop:
                key, val = m_prop.group(1), (m_prop.group(2) or "").strip()
                in_needs = False
                if key == "uses":
                    jobs[current_job]["uses"] = _strip_comment(val)
                elif key == "runs-on":
                    jobs[current_job]["runs_on"] = _strip_comment(val)
                elif key == "needs":
                    if val:
                        jobs[current_job]["needs"].extend(_parse_inline_list(val))
                    else:
                        in_needs = True
                continue
            if in_needs and line.startswith("      -"):
                m_item = LIST_ITEM_RE.match(line)
                if m_item:
                    jobs[current_job]["needs"].append(_strip_comment(m_item.group(1)))
            elif not line.startswith("      "):
                in_needs = False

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
